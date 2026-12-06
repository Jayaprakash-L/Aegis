---
name: eval
description: Mine real CI failures and compute honest metrics
---
Mine with `gh api repos/{o}/{r}/actions/runs?status=failure`, keep runs where a later commit fixed the same job; store log tail + fix diff in evals/cases/. Metrics: root-cause correct (judge against the fix diff), patch applies, CI passes on PR (subset), citations verified rate, blocked rate, tokens, p50 latency. Write only to evals/results.json; the UI reads that file. Report failures in the deck.
