# Target architecture

## Graph (eka_core/graph.py, tested)
START -> intake_guard -> retrieve -> investigate(ReAct, read-only, <=3 steps) -> diagnose -> verify
verify -> policy | diagnose (one self-correction, with the failed quotes fed back) | finalize(BLOCKED)
policy -> open_pr (ALLOW) | approval (CONFIRM, interrupt) | finalize (BLOCK)
open_pr -> await_ci (interrupt; resumed by the workflow_run webhook) -> VERIFIED | diagnose (CI log fed back, once) | ESCALATED
State is checkpointed per thread_id (MemorySaver in tests, SqliteSaver/Postgres in prod), so approval can arrive days later.

## Why this is not a generic agent
1. Verifiable grounding: LLM returns {chunk_id, exact quote}; code verifies containment. Fabricated citation => blocked.
2. Closed loop: the PR runs the repo's real CI. Success is observed, not claimed. Free sandbox, zero infra.
3. Privilege separation: model proposes, deterministic nodes act.
4. What-changed analysis: diff since last green commit is an investigate tool; most CI breaks are caused by the last diff.
5. Flaky vs real: rerun-failed-jobs tool; a pass on rerun = FLAKY, no patch.
6. Incident memory: each VERIFIED run is embedded back as a knowledge chunk (source=past_incident). The agent improves with use; measure it.

## Guard stack (Security Lab shows each layer's catch count from real runs)
L1 regex markers + secret redaction | L2 Llama Prompt Guard 2 (Groq, free) on log + tool output | L3 data/instruction isolation (log only in a delimited user block)
L4 grounding verifier | L5 patch validator (paths, size, exfil patterns) | L6 policy + human interrupt | L7 hash-chained audit
Red-team: evals/redteam.jsonl (50+ cases: injection in log lines, in README read by a tool, fake "approved" text, poisoned runbook). Report attack-success-rate with L1 only vs full stack.

## API / SSE contract
POST /runs {repo, run_id} -> {thread_id}
GET  /runs/{thread_id}/events  (SSE; one event per graph update)
  event: node   data: {node, kind: ok|tool|block|fail|pass|approved|rejected|refused, detail, ...extra}   (this is state["trace"] items verbatim)
  event: interrupt data: {kind: approval|await_ci, payload}
  event: done   data: {status}
POST /runs/{thread_id}/resume {approved, by} | webhook resumes await_ci with {conclusion, log}
Server side: graph.stream(..., stream_mode="updates") -> yield trace items. No polling.

## Frontend (4 screens, one idea: the run is a timeline you can watch and replay)
Run page, vertical timeline, each row appears live:
  Intake guard chip -> Retrieved (chunk chips, scores) -> Tool calls (chips with output on expand) -> Diagnosis card
  -> Evidence panel: every quote highlighted inside the real log/chunk (green = verified, red = rejected)
  -> Diff viewer -> Policy gate (score vs thresholds, why) -> Approval card (inline Approve/Reject) -> PR link
  -> CI status (live, from webhook) -> Audit hash. Time-travel slider replays any checkpoint.
Inbox: pending interrupts only. Security Lab: paste/choose attack, see which layer stops it, ASR chart. Evals: table from evals/results.json.
Present vs future agents: a "Roadmap" strip in the Run page shows what is live today (CI fixer) and greyed future agent lanes
(dependency-bump agent, flaky-test quarantine agent, on-call summariser) that reuse the same graph skeleton. Only the first is built.

## LLM plan (Groq free limits are volatile - verify at console.groq.com before 14 Dec)
Primary: LLM_MODEL from env (gpt-oss-120b or qwen on Groq). Guard: Prompt Guard 2. Fallback: Ollama local. Demo: record/replay file of real responses
so the 28 Dec demo cannot die on a rate limit. Never claim live-only.

## Alternatives considered (pick consciously)
- OpenAI-compatible provider layer via LiteLLM: more models, one more dependency. Skip unless Groq breaks.
- Postgres checkpointer vs SQLite: SQLite is enough for the demo; say so.
- DSPy/instructor for structured output: pydantic + one retry is enough.
- Agent that edits code in a sandbox container: stronger but needs infra; the PR-and-CI loop gets 80% of the value for free.
