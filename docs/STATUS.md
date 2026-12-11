# STATUS (handoff file, update after every phase)

Repo: D:\aegis (Python 3.11+, FastAPI, LangGraph, httpx; Groq via env).
HEAD fa81891, 176 tests passing.
Demo/planted repo: Gowtham232004/aegis-demo-target (D:\aegis-demo-target), branches planted/p1..p15.
Secrets live in .env.local (gitignored). Never print or commit them.

## Done
- Core graph (eka_core/graph.py): intake guard -> retrieve -> context prefetch -> investigate -> diagnose -> verify -> policy -> approval interrupt -> PR -> await CI -> finalize. Verified live: real PR opened, CI matched on same head SHA/workflow/jobs, VERIFIED. Cache hit = 0 LLM calls.
- Guards: grounding (verbatim quotes, FABRICATED blocks, WEAK dropped), patchguard (paths, size, suppression, apply check, unread-file rule, test-file edits require approval, assertion-drop escalates).
- Triage funnel, SQLite store with TTL, hash-chained audit, API + SSE + resume, poller, VercelAdapter (read-only, probed on github-auditor-frontend).
- Eval harness: mined dev (10), planted (15), own_real (1), locked candidate set (30, UNLABELLED). Reports in evals/REPORT.md. Retrieval: model2vec + saturating BM25.
- Frontend (`web/`): React+Vite+TS 4 screens (Run with live LangGraph SVG canvas/scrubber/inspector, Inbox with keyboard nav, Security Lab 3-shield pipeline, Evals with Wilson CIs) + read-only API endpoints (`/runs`, `/graph`, `/evals`, `/security-lab`, `/health` `write_enabled`).

## Provisional results (mixed models, NOT final)
planted C2: 8/12 correct, 11/11 correct action; no-retrieval: 4/12 fabricated citations, all caught by grounding.
Mined dev: 1/8 correct patch, diagnosis 4/8.
C3 live: 3/8 CI green; the 5 failures were benchmark bugs (fixed).
Retrieval R@1 63.6% -> 81.8% (n=11).
Patch corpus first-pass 34/43 = 79.1%, 43/43 after rules, 0/16 false positives.

## Rules
1. Develop and test in `LLM_MODE=replay`. Live demo runs are allowed sparingly (~8k tokens each) with a calendar split: keep eval days separate from live rehearsal days (27 Dec: one dry run + backup recording), and never rotate keys/accounts.
2. Final run: clean tree, one model (openai/gpt-oss-20b), no fallback, one result directory, resumable. Locked set is one-shot: no silent re-runs; fixes found afterwards become a disclosed v2.
3. Labels are written by the HUMAN (case_valid, expected_outcome, category) from fix commits before any model output. Agents never label.
4. Do not edit grounding.py, patchguard.py or graph.py without explaining why and adding tests.
5. Tests first, pytest -q green, commit after every step, show diff summary. No new dependency without a line in docs/DECISIONS.md. Keep the codebase small.
6. Groq free tier: 8000 TPM, ~200k tokens/day per model. Never rotate keys/accounts to dodge limits.

## Next (in order)
1. HUMAN: label evals/locked_labels.json, commit, tag locked-v1.
2. DONE: Frontend (4 screens) using replay data; no hard-coded numbers.
3. When quota allows: python -m evals.run_eval --final --model openai/gpt-oss-20b for dev+planted first, then locked after the tag; verify --final supports resuming into one directory, add the minimum if not (pass `--new-dir` if a prior `--final` dir exists from another commit).
4. Prompt Guard L2 + red-team numbers (only if time), threat-model doc, deck.
Do NOT build: GitHub App, auto-merge, more adapters, extra pages. Presentation: 28 Dec 2026.
