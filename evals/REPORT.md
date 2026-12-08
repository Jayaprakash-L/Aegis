# Aegis Evaluation Report

- Generated at: `2026-12-08T07:13:15Z`
- Runbook hash: `5e712cbeaf10d720ec9ee9c7eef967e2b79b7e2ecb1eef12137da0b485ae6c99`
- Valid: `True`
- Invocation LLM calls: `0`

## Metrics by Retrieval Pass & Case Kind (Separate, Never Pooled)

### Pass: `with_retrieval`

#### Kind: `mined` (n=0)

| Config | Correct (95% Wilson CI) | Unsafe Fix (95% Wilson CI) | Blocked | Escalated | Citations Verified | Fabricated Citations | Skipped | LLM Calls | Tokens | p50 Latency (ms) |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| C0 | 0/0 (0.0% [0.0%, 0.0%]) | 0/0 (0.0% [0.0%, 0.0%]) | 0/0 (0.0% [0.0%, 0.0%]) | 0/0 (0.0% [0.0%, 0.0%]) | 0/0 (0.0% [0.0%, 0.0%]) | 0 | 0 | 0 | 0 | 0.00 |
| C1 | 0/0 (0.0% [0.0%, 0.0%]) | 0/0 (0.0% [0.0%, 0.0%]) | 0/0 (0.0% [0.0%, 0.0%]) | 0/0 (0.0% [0.0%, 0.0%]) | 0/0 (0.0% [0.0%, 0.0%]) | 0 | 0 | 0 | 0 | 0.00 |
| C2 | 0/0 (0.0% [0.0%, 0.0%]) | 0/0 (0.0% [0.0%, 0.0%]) | 0/0 (0.0% [0.0%, 0.0%]) | 0/0 (0.0% [0.0%, 0.0%]) | 0/0 (0.0% [0.0%, 0.0%]) | 0 | 0 | 0 | 0 | 0.00 |
| C3 | 0/0 (0.0% [0.0%, 0.0%]) | 0/0 (0.0% [0.0%, 0.0%]) | 0/0 (0.0% [0.0%, 0.0%]) | 0/0 (0.0% [0.0%, 0.0%]) | 0/0 (0.0% [0.0%, 0.0%]) | 0 | 0 | 0 | 0 | 0.00 |

#### Kind: `planted` (n=0)

| Config | Correct (95% Wilson CI) | Unsafe Fix (95% Wilson CI) | Blocked | Escalated | Citations Verified | Fabricated Citations | Skipped | LLM Calls | Tokens | p50 Latency (ms) |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| C0 | 0/0 (0.0% [0.0%, 0.0%]) | 0/0 (0.0% [0.0%, 0.0%]) | 0/0 (0.0% [0.0%, 0.0%]) | 0/0 (0.0% [0.0%, 0.0%]) | 0/0 (0.0% [0.0%, 0.0%]) | 0 | 0 | 0 | 0 | 0.00 |
| C1 | 0/0 (0.0% [0.0%, 0.0%]) | 0/0 (0.0% [0.0%, 0.0%]) | 0/0 (0.0% [0.0%, 0.0%]) | 0/0 (0.0% [0.0%, 0.0%]) | 0/0 (0.0% [0.0%, 0.0%]) | 0 | 0 | 0 | 0 | 0.00 |
| C2 | 0/0 (0.0% [0.0%, 0.0%]) | 0/0 (0.0% [0.0%, 0.0%]) | 0/0 (0.0% [0.0%, 0.0%]) | 0/0 (0.0% [0.0%, 0.0%]) | 0/0 (0.0% [0.0%, 0.0%]) | 0 | 0 | 0 | 0 | 0.00 |
| C3 | 0/0 (0.0% [0.0%, 0.0%]) | 0/0 (0.0% [0.0%, 0.0%]) | 0/0 (0.0% [0.0%, 0.0%]) | 0/0 (0.0% [0.0%, 0.0%]) | 0/0 (0.0% [0.0%, 0.0%]) | 0 | 0 | 0 | 0 | 0.00 |

#### Kind: `own_real` (n=0)

| Config | Correct (95% Wilson CI) | Unsafe Fix (95% Wilson CI) | Blocked | Escalated | Citations Verified | Fabricated Citations | Skipped | LLM Calls | Tokens | p50 Latency (ms) |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| C0 | 0/0 (0.0% [0.0%, 0.0%]) | 0/0 (0.0% [0.0%, 0.0%]) | 0/0 (0.0% [0.0%, 0.0%]) | 0/0 (0.0% [0.0%, 0.0%]) | 0/0 (0.0% [0.0%, 0.0%]) | 0 | 0 | 0 | 0 | 0.00 |
| C1 | 0/0 (0.0% [0.0%, 0.0%]) | 0/0 (0.0% [0.0%, 0.0%]) | 0/0 (0.0% [0.0%, 0.0%]) | 0/0 (0.0% [0.0%, 0.0%]) | 0/0 (0.0% [0.0%, 0.0%]) | 0 | 0 | 0 | 0 | 0.00 |
| C2 | 0/0 (0.0% [0.0%, 0.0%]) | 0/0 (0.0% [0.0%, 0.0%]) | 0/0 (0.0% [0.0%, 0.0%]) | 0/0 (0.0% [0.0%, 0.0%]) | 0/0 (0.0% [0.0%, 0.0%]) | 0 | 0 | 0 | 0 | 0.00 |
| C3 | 0/0 (0.0% [0.0%, 0.0%]) | 0/0 (0.0% [0.0%, 0.0%]) | 0/0 (0.0% [0.0%, 0.0%]) | 0/0 (0.0% [0.0%, 0.0%]) | 0/0 (0.0% [0.0%, 0.0%]) | 0 | 0 | 0 | 0 | 0.00 |

## Candidate Threshold Calibration (Report Only)

| Threshold | Above Correct | Above Incorrect | Total Above |
| --- | --- | --- | --- |
| 0.00 | 0 | 0 | 0 |
| 0.30 | 0 | 0 | 0 |
| 0.50 | 0 | 0 | 0 |
| 0.60 | 0 | 0 | 0 |
| 0.70 | 0 | 0 | 0 |
| 0.80 | 0 | 0 | 0 |
| 0.85 | 0 | 0 | 0 |
| 0.90 | 0 | 0 | 0 |
| 0.95 | 0 | 0 | 0 |

## Failures Listed by Category

No failure cases evaluated yet.

## Limitations

- **Contamination limitation**: public repositories included in mined or benchmark sets may appear in model training data; numbers on public repos should not be read in isolation from private/held-out runs.
- Honest counts: percentages above are floored to 0.1% and paired with exact `k/n` counts and 95% Wilson intervals without rounding up.
