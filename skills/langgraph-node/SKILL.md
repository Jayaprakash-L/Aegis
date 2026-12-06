---
name: langgraph-node
description: Add or change a node in eka_core/graph.py without breaking trust boundaries
---
1. Node signature `def f(state, config)`; get collaborators via `config["configurable"]["deps"]`; never import network clients inside nodes.
2. Return only changed keys; append to `trace` with `_t(node, kind, detail)` so the UI shows it.
3. Anything that writes outside the process goes only in `open_pr`. LLM-facing tools are read-only and allow-listed.
4. Add route function + edge map; add a pytest in tests/test_core.py using the stub deps in mk(). Run `pytest -q`.
