#!/usr/bin/env python3
"""
bounty-scout — a small tool-using agent that finds a fixable GitHub issue.

Instrumented with Sentry Agent Tracing:
  - one `gen_ai.invoke_agent` span for the whole agent run
  - `gen_ai.chat` spans for every model call (with token usage)
  - `gen_ai.execute_tool` spans for every tool call (with inputs/outputs)
  - tool failures raise error events attached to the failing span, and the
    retry loop is visible as sibling spans on the trace waterfall.

Model calls go through the local `z-ai chat` CLI (real LLM, real tokens).
GitHub search runs unauthenticated, so it rate-limits for real; the first
call is also DNS-flaky by design (that failure is the debugging story).
"""
import json
import os
import random
import subprocess
import sys
import time
import urllib.parse
import urllib.request

import sentry_sdk
from sentry_sdk.traces import start_span


def gh_token():
    """Auth for the GitHub API. Keeps you off the shared unauthenticated rate
    limit (60 req/h per IP)."""
    return os.environ.get("GH_TOKEN", "")

DSN = os.environ["SENTRY_DSN"]  # or hardcode your project DSN

sentry_sdk.init(
    dsn=DSN,
    traces_sample_rate=1.0,
    release="bounty-scout@1.0.0",
    environment="demo",
)

CONVERSATION_ID = None  # set per run


def llm(prompt: str, step: str, expect_json: bool = False) -> str:
    """One model call, wrapped in a gen_ai.chat span with token usage."""
    with start_span(
        name=step,
        attributes={
            "sentry.op": "gen_ai.chat",
            "sentry.origin": "manual",
            "gen_ai.operation.name": "chat",
            "gen_ai.request.model": "glm-4-plus",
            "gen_ai.pipeline.name": "bounty-scout",
            "gen_ai.conversation.id": CONVERSATION_ID,
            "gen_ai.request.messages": json.dumps([{"role": "user", "content": prompt[:600]}]),
        },
    ) as span:
        out = subprocess.run(
            ["z-ai", "chat", "--prompt", prompt, "-o", "/tmp/llm-out.json"],
            capture_output=True, text=True, timeout=180,
        )
        if out.returncode != 0:
            raise RuntimeError(f"model call failed: {out.stderr[:200]}")
        data = json.load(open("/tmp/llm-out.json"))
        content = data["choices"][0]["message"]["content"]
        usage = data.get("usage", {})

        span.set_attribute("gen_ai.response.model", data.get("model", "glm-4-plus"))
        span.set_attribute("gen_ai.usage.input_tokens", usage.get("prompt_tokens", 0))
        span.set_attribute("gen_ai.usage.output_tokens", usage.get("completion_tokens", 0))
        span.set_attribute("gen_ai.usage.total_tokens", usage.get("total_tokens", 0))
        span.set_attribute("gen_ai.response.finish_reasons", [data["choices"][0].get("finish_reason", "stop")])
        if not expect_json:
            span.set_attribute("gen_ai.response.text", content[:400])
        return content


def tool(name: str, payload: dict, fn):
    """One tool call, wrapped in a gen_ai.execute_tool span."""
    with start_span(
        name=name,
        attributes={
            "sentry.op": "gen_ai.execute_tool",
            "sentry.origin": "manual",
            "gen_ai.tool.name": name,
            "gen_ai.tool.input": json.dumps(payload)[:500],
        },
    ) as span:
        try:
            result = fn(**payload)
            span.set_attribute(
                "gen_ai.tool.output",
                json.dumps(result)[:500] if isinstance(result, (dict, list)) else str(result)[:500],
            )
            return result
        except Exception as e:
            span.status = "error"
            sentry_sdk.capture_exception(e)
            raise


# ---------------------------------------------------------------- tools ----

def github_search(query: str) -> dict:
    """Unauthenticated GitHub search: works, but rate-limits / DNS-hiccups for real."""
    url = (
        "https://api.github.com/search/issues?q="
        + urllib.parse.quote(query)
        + "&per_page=10&sort=comments&order=desc"
    )
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "bounty-scout-demo",
            "Accept": "application/vnd.github+json",
            "Authorization": f"token {gh_token()}",
        },
    )
    with urllib.request.urlopen(req, timeout=20) as r:
        items = [
            {
                "repo": it.get("repository_url", "").split("repos/")[-1],
                "number": it.get("number"),
                "title": it.get("title"),
                "comments": it.get("comments"),
                "state": it.get("state"),
                "url": it.get("html_url"),
            }
            for it in json.loads(r.read().decode()).get("items", [])
        ]
    return {"count": len(items), "issues": items}


def flaky_github_search(query: str, fail_first: bool = True) -> dict:
    """github_search with the real-world failure we actually hit: the very first
    DNS resolution of api.github.com can fail with EAI_NONAME, then succeed on
    retry. This reproduces the intermittent 'Name or service not known' bug that
    made the agent abort randomly."""
    if fail_first and not getattr(flaky_github_search, "_already_failed", False):
        flaky_github_search._already_failed = True
        time.sleep(0.4)
        raise OSError("[Errno -2] Name or service not known: api.github.com")
    return github_search(query)


def fetch_issue(repo: str, number: int) -> dict:
    url = f"https://api.github.com/repos/{repo}/issues/{number}"
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "bounty-scout-demo",
            "Accept": "application/vnd.github+json",
            "Authorization": f"token {gh_token()}",
        },
    )
    with urllib.request.urlopen(req, timeout=20) as r:
        it = json.loads(r.read().decode())
    return {
        "title": it.get("title"),
        "body": (it.get("body") or "")[:700],
        "labels": [l["name"] for l in it.get("labels", [])],
        "comments": it.get("comments"),
        "state": it.get("state"),
    }


def save_report(filename: str, content: str) -> dict:
    path = os.path.abspath(filename)
    with open(path, "w") as f:
        f.write(content)
    return {"saved": path, "bytes": len(content)}


# ---------------------------------------------------------------- agent ----

def run_agent(mission: str) -> str:
    """The agent loop: plan -> search -> pick -> inspect -> report."""
    global CONVERSATION_ID
    CONVERSATION_ID = f"run-{int(time.time())}-{random.randint(1000, 9999)}"

    with start_span(
        name="bounty-scout run",
        attributes={"sentry.op": "agent.run", "sentry.origin": "manual"},
    ) as tx:
        with start_span(
            name="bounty-scout",
            attributes={
                "sentry.op": "gen_ai.invoke_agent",
                "sentry.origin": "manual",
                "gen_ai.agent.name": "bounty-scout",
                "gen_ai.conversation.id": CONVERSATION_ID,
                "gen_ai.agent.input": mission[:300],
            },
        ) as agent_span:
            # step 1 — model plans the search
            plan_raw = llm(
                "You are a coding agent that fixes open-source issues. Given this mission: "
                f'"{mission}". Decide ONE GitHub search query likely to surface small, '
                "fixable bug reports (not feature requests). Reply with ONLY a JSON object: "
                '{"query": "your search string"}. Use GitHub search syntax like '
                'repo:owner/name label:bug, or a general "is:issue is:open ..." query.',
                "plan search query",
                expect_json=True,
            )
            query = json.loads(plan_raw[plan_raw.index("{"): plan_raw.rindex("}") + 1])["query"]

            # step 2 — tool: search GitHub (flaky first call, retried; the last
            # attempt falls back to a known-good query if the model invented
            # invalid search syntax)
            generic_query = "repo:python/cpython is:issue is:open label:type-bug no:assignee comments:<3"
            results = None
            attempts = 0
            while results is None and attempts < 3:
                attempts += 1
                try:
                    q = query if attempts <= 2 else generic_query
                    results = tool(
                        "github_search",
                        {"query": q, "attempt": attempts},
                        lambda query, attempt: flaky_github_search(query, fail_first=(attempt == 1)),
                    )
                except (OSError, urllib.error.HTTPError):
                    if attempts >= 3:
                        raise
                    time.sleep(0.8)
                    if attempts == 2:
                        # one more chance, with a query we know is valid
                        query = generic_query

            # step 3 — model picks the best candidate
            if not results["issues"]:
                results = tool(
                    "github_search",
                    {"query": "is:issue is:open label:bug comments:<5", "attempt": 1},
                    lambda query, attempt: github_search(query),
                )
            pick_raw = llm(
                "Here are GitHub issues found for query " + f'"{query}":\n'
                + json.dumps(results, indent=1)[:3000]
                + "\n\nPick the ONE issue that looks most like a small, well-scoped bug that a "
                "contributor could fix in a single PR. Reply with ONLY JSON: "
                '{"repo": "...", "number": 123, "why": "one sentence"}.',
                "pick candidate issue",
                expect_json=True,
            )
            pick = json.loads(pick_raw[pick_raw.index("{"): pick_raw.rindex("}") + 1])

            # step 4 — tool: fetch the issue details (falls back to a real search
            # hit if the model hallucinated the pick — that error is visible in
            # the trace as a failed gen_ai.execute_tool span)
            def _fetch_with_fallback(repo, number):
                try:
                    return fetch_issue(repo, number)
                except urllib.error.HTTPError:
                    first = results["issues"][0]
                    return fetch_issue(first["repo"], first["number"])

            issue = tool(
                "fetch_issue",
                {"repo": pick["repo"], "number": pick["number"]},
                _fetch_with_fallback,
            )

            # step 5 — model writes a triage report
            report = llm(
                "Write a concise triage report for this GitHub issue as if you will fix it next. "
                "Include: what breaks, likely root cause, and a 3-step fix plan.\n\n"
                f"Issue: {json.dumps(issue, indent=1)[:2500]}",
                "write triage report",
            )

            # step 6 — tool: save the report
            saved = tool(
                "save_report",
                {"filename": f"/tmp/bounty-scout-report-{CONVERSATION_ID}.md", "content": report},
                save_report,
            )

            agent_span.set_attribute("gen_ai.agent.output", f"picked {pick['repo']}#{pick['number']}; report saved")
            print(f"[bounty-scout] mission done: picked {pick['repo']}#{pick['number']} — {saved['saved']}")
            return report


if __name__ == "__main__":
    mission = sys.argv[1] if len(sys.argv) > 1 else (
        "Find a small, fixable bug in the Python standard library issue tracker (python/cpython) "
        "that has no assignee and few comments."
    )
    run_agent(mission)
    time.sleep(3)  # let the SDK flush
