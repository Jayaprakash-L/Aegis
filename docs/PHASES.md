# Phases to 28 Dec 2026 (paste each prompt into opencode or Antigravity; run `pytest -q` at the end of each)

Tool split: Antigravity (agent manager, bigger context, weekly quota) = phases 1, 3, 5. opencode = small edits, tests, evals. Do not burn Antigravity quota on UI polish.

## P0  5-6 Dec  Safety + baseline
Rotate the GitHub token. Create new repo from this pack (seed/ -> root). `pytest -q` green.
Prompt: "Read AGENTS.md. Copy the old project's github webhook HMAC verify and hash-chained audit into eka_core/ as small modules with tests. Do not copy anything else."

## P1  7-10 Dec  Real LLM adapter
Prompt: "Implement eka_core/llm.py: Groq via OpenAI-compatible client, model from LLM_MODEL, JSON output validated with pydantic ({root_cause, diff, citations[{chunk_id,quote}], log_evidence[{quote}]}), one retry on parse failure, cache by sha256(log), record/replay mode (LLM_MODE=record|replay writes evals/cassettes/). Add investigate_step with a tool-allowlist prompt. Tests use replay only. System prompt contains instructions only; log goes in a delimited user block."

## P2  11-13 Dec  Retrieval + tools
Prompt: "Implement retrieval.py (Chroma + BM25, 0.7/0.3, chunks carry id/text/score/source) ingesting docs/runbooks/*.md and past incidents. Implement read-only tools: read_file(repo,path), list_files, git_diff_since_last_green, rerun_failed_jobs. Real GitHub REST, no fixed file list."

## P3  14-17 Dec  API + SSE + PR/CI loop (Groq limits may change on 14 Dec: re-check and set model)
Prompt: "Implement api/main.py per docs/TARGET_ARCHITECTURE.md: POST /runs, SSE events from graph.stream(stream_mode='updates'), /resume, /webhooks/github (workflow_run completed) which resumes await_ci. SqliteSaver checkpointer. github.create_pr creates branch+commit+PR with the diff applied."

## P4  18-21 Dec  Frontend
Prompt: "Build web/ with 4 screens only (Run timeline, Inbox, Security Lab, Evals) consuming the SSE contract. Evidence panel highlights verified quotes in the log. No numbers hard-coded; metrics from GET /metrics. Use skills/sse-ui."

## P5  22-25 Dec  Evals + red-team (this is what the examiners will remember)
Prompt: "Mine 40+ failed workflow runs from public repos (gh api), store log + ground-truth fix commit. Implement evals/run_eval.py: per-run correct-root-cause (LLM-as-judge with exact fix commit), patch-applies, CI-passes-on-PR for a 10-run subset, tokens, latency. Implement evals/redteam.jsonl runner with ASR for L1-only vs full stack. Output evals/results.json. Report honest numbers even if bad."

## P6  26-27 Dec  Freeze + rehearse
Record/replay demo of 3 runs (happy, injection blocked, fabricated citation blocked). 8-slide deck. Backup: screen recording. No new features.

## 28 Dec  Present. Story: "CI fixer you can trust: it cannot cite what is not there, cannot write without a gate, and is judged by your own CI."
