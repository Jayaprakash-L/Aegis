# Audit of RIO - Copy (blunt)

| # | Finding | Evidence | Consequence |
|---|---|---|---|
| 1 | No LangGraph, no state, no ReAct | graph.py is 58 lines: five function calls in a row | You cannot truthfully say "stateful agent". Examiners ask for the graph. |
| 2 | LLM is never in the decision path | reasoning_agent -> llm.analyze() -> self._offline.analyze() (groq.py:167, ollama.py:145); async diagnose() exists, unused | "Groq integration" is a claim, not behaviour. |
| 3 | Diagnoses are keyword tables | providers/offline.py _FAILURE_PATTERNS, confidence = hits/total | Works only on 5 scripted scenarios. |
| 4 | Citation check is tautological | citations are built by the code as "pdf (Page n)", then security_agent checks "Page" in string | Hallucinated fixes pass 100%. The guardrail guards nothing. |
| 5 | Policy engine is dead code | policy.py imported, check_policy never called | Thresholds duplicated inline. |
| 6 | Context builder reads 3 fixed files | files_to_read = package.json, .env.example, src/app.js | Fails on any non-Node repo. |
| 7 | Eval is inflated | RESULTS.md / test_cases.json: author-written cases, same keywords as patterns | Numbers are circular. Replace with mined real failures. |
| 8 | UI numbers hard-coded | MetricsPage:106 "38.5%", ApprovalsPage:239 confidence=0.826, CodeGuardPage:608 | Demo lies; one question exposes it. |
| 9 | Secrets in zip | .env and ai-service/.env contain a GitHub token | Rotate today. |
| 10 | Surface area | 893-line api.py, 1093-line github client, Spring gateway, 12 pages | Unreviewable in 23 days; most of it is not on the critical path. |

Keep: FastAPI skeleton, hash-chained audit, webhook HMAC verification, GitHub REST client (trim), Chroma+BM25 hybrid retrieval, JWT (optional).
Delete/freeze: Spring gateway, CodeGuard page, 5 scripted scenarios as "truth", offline keyword provider as primary (keep only as test stub).
