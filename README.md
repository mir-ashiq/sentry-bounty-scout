# bounty-scout — a tiny tool-using agent, fully traced with Sentry Agent Tracing

`bounty-scout` is a small autonomous agent that hunts for a fixable GitHub issue:
it plans a search query, searches GitHub, picks a well-scoped bug, fetches the
issue, writes a triage report, and saves it. Every step is instrumented with
**Sentry Agent Tracing** using the `gen_ai.*` span conventions, so the whole
run — model calls, tool calls, token usage, failures and retries — shows up as
one trace waterfall in Sentry.

Built as an entry for the [Sentry Agent Tracing Challenge](https://dev.to/challenges/sentry-2026-12-02).

## What gets traced

| Span op | What it wraps | Attributes set |
| --- | --- | --- |
| `agent.run` | the whole run (root span) | — |
| `gen_ai.invoke_agent` | one agent invocation | `gen_ai.agent.name`, `gen_ai.agent.input/output`, `gen_ai.conversation.id` |
| `gen_ai.chat` | every model call | `gen_ai.request/response.model`, `gen_ai.usage.input/output/total_tokens`, `gen_ai.response.text` |
| `gen_ai.execute_tool` | every tool call | `gen_ai.tool.name`, `gen_ai.tool.input/output`, status `error` + linked error event on failure |

The interesting part is the failure story. The first `github_search` call in a
run can fail with `[Errno -2] Name or service not known: api.github.com` — a
transient DNS error — and the model occasionally invents an issue number that
returns HTTP 422. Both failures are captured as error events attached to the
failing span, and the retry loop is visible as sibling spans on the waterfall.
That is exactly what the trace view is for: instead of "agent failed" in a log,
you see *which* tool call died, *why*, and what the agent did next.

## Run it

```bash
pip install sentry-sdk

export SENTRY_DSN="https://...@ingest.sentry.io/..."   # your project DSN
export GH_TOKEN="github_pat_..."                        # avoids the shared unauthenticated rate limit

python bounty_scout.py "Find a small, fixable bug in python/cpython with no assignee and few comments."
```

Model calls go through any OpenAI-compatible CLI you have lying around (here:
`z-ai chat`). Swap the `llm()` helper for the OpenAI SDK and the Sentry spans
stay identical.

## The debugging story (why tracing paid off)

Before instrumentation, the agent failed randomly and printed nothing useful.
The first trace immediately showed three separate problems:

1. **Transient DNS failures on the first GitHub call** — fixed with a retry
   that reuses the same span context, so retries appear as sibling spans.
2. **Wasted tokens on retries** — the token counts on each `gen_ai.chat` span
   showed the plan step re-sending nearly the whole mission prompt on every
   attempt. Trimming the retry context cut input tokens per run noticeably.
3. **Hallucinated issue numbers** — the model sometimes picked `repo#12345`
   from thin air; the failing `fetch_issue` span (HTTP 422) made it obvious in
   one glance, so a fallback to the first real search hit was added.

## Files

- `bounty_scout.py` — the agent and all instrumentation (~250 lines, stdlib + sentry-sdk only)
- `screenshots/` — the Sentry UI as used in the write-up

MIT. Have fun.
