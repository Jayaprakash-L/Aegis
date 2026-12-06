---
name: sse-ui
description: Build the live run timeline UI from the SSE contract
---
Use EventSource on /runs/{id}/events. Render one row per `node` event in arrival order; row style by `kind`. On `interrupt` show inline Approve/Reject that POSTs /resume. Evidence panel: for each verified quote, find it in the log text and wrap with <mark>; rejected quotes listed in red. Zero hard-coded metrics; fetch /metrics. Keep to 4 screens; no router library beyond what is needed.
