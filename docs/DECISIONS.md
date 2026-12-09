# Architectural Decisions

- httpx for LLM calls: already installed, avoids an SDK
- Structured edits limitation: creating new files is out of scope for now; edits whose path is not in `real_files` fail closed (`PatchBuildError`).
- Policy safe defaults: `AEGIS_AUTO_ALLOW` defaults to off (`!= "1"`), `T_MATCH` defaults to `1.01`, and `T_PARTIAL` defaults to `0.0` so verified/grounded runs always require human approval by default; score thresholds `T_MATCH` and `T_PARTIAL` will be calibrated from the eval set.
- Separate SQLite databases & connections: `store.py` and `audit.py` use separate connections to `AEGIS_DB_PATH` (`aegis.db`), and LangGraph `SqliteSaver` uses its own file `AEGIS_CHECKPOINT_DB` (`aegis_checkpoints.db`) and connection with WAL + `busy_timeout`.
- Local hybrid retrieval embedder (`model2vec`): `eka_core/retrieval.py` uses `model2vec` (`minishlab/potion-retrieval-32M`, 512-dim dense static retrieval embeddings) with query-independent saturating BM25 normalization (`raw / (raw + 5.0)`, removing per-query `max()` division). `fastembed` and Chroma's default ONNX embedder both require `onnxruntime`, which currently lacks Python 3.15 (`cp315`) Windows wheels in this environment; `model2vec` installs natively on Python 3.15, loads locally without PyTorch bloat, and falls back deterministically to hashing vectors only if uncached/offline.
