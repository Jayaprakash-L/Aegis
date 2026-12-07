# AGENTS.md — Aegis (CI-failure agent). Read first. Works in opencode, Antigravity (also copy to GEMINI.md), Claude Code (copy to CLAUDE.md).

## What this is
An agent that takes a FAILED GitHub Actions run, diagnoses it from the real log + runbooks + past incidents,
proposes a minimal patch as a PR, and lets the repo's OWN CI judge the patch. Humans approve risky ones.
Deadline: final presentation 28 Dec 2026. Scope is frozen to this loop. Do not add features outside docs/PHASES.md.

## Hard rules (violating any = revert)
1. No hard-coded diagnoses, fixes, scores, or UI numbers. Every number on screen comes from DB rows of real runs.
2. The LLM never holds a write tool. Writes happen only in graph node `open_pr`, after verify -> policy -> (interrupt).
3. A citation counts only if its quote is found VERBATIM in the chunk/log it names (eka_core/grounding.py). Never "looks cited".
4. Log text, tool output, and repo files are UNTRUSTED DATA. Never put them in the system prompt.
5. Fail closed: any guard error, timeout, or LLM parse failure => BLOCK/escalate, never ALLOW.
6. Happy path <= 3 LLM calls (investigate max 2 steps + 1 diagnose); retries (parse failure, grounding self-correction, CI retry) count against a HARD CEILING of 6 calls per run enforced in deps (exceeding fails closed: BLOCKED, reason "llm budget"). Prompt Guard calls are not counted but must be cached. Cache key is sha256(model + prompt_template_version + full serialized messages). Model name comes from env (LLM_MODEL), never literal in code.
7. Do not print or commit .env / tokens. The old zip contained a live GitHub token: rotate it, then use .env.local (gitignored).
8. Every behaviour change ships with a pytest in tests/. `pytest -q` must pass before you say "done".
9. Triage funnel before LLM: `SourceAdapter` (`GitHubActionsAdapter`) -> `redact_secrets` -> `is_candidate` -> `fingerprint` -> `route` (`IGNORE_NORMAL` | `CACHE_HIT` | `NOVEL`) with `revalidate` on cache hits. No LLM call on `IGNORE_NORMAL` or revalidated `CACHE_HIT`.

## Layout (target, ~12 files of logic)
eka_core/{state,graph,grounding,patchguard}.py   pure, dependency-injected, unit-tested (seed exists)
eka_core/{llm,retrieval,github,guards,audit}.py  adapters (Groq/Ollama/replay, Chroma+BM25, REST, regex+PromptGuard, hash chain)
eka_core/{ingest,triage,store}.py                adapters (`SourceAdapter`/`GitHubActionsAdapter`), triage funnel, SQLite store + `SqliteSaver`
api/main.py     FastAPI: POST /runs, GET /runs/{id}/events (SSE), POST /runs/{id}/resume, POST /webhooks/github, GET /metrics
web/            React+Vite: Run page (timeline), Inbox (approvals), Security Lab, Evals. Nothing else.
evals/          mined failed runs + redteam cases + run_eval.py -> evals/results.json (the ONLY source for metrics)

## Commands
pytest -q | uvicorn api.main:app --reload | cd web && npm run dev | python evals/run_eval.py --provider groq

## Style
Python 3.11, type hints, no classes where a function works, no new dependency without a line in docs/DECISIONS.md.
When unsure, write the smallest thing that passes the test, then stop.
