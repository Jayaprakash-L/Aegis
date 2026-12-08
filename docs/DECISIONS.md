# Architectural Decisions

- httpx for LLM calls: already installed, avoids an SDK
- Structured edits limitation: creating new files is out of scope for now; edits whose path is not in `real_files` fail closed (`PatchBuildError`).
- Policy safe defaults: `AEGIS_AUTO_ALLOW` defaults to off (`!= "1"`), `T_MATCH` defaults to `1.01`, and `T_PARTIAL` defaults to `0.0` so verified/grounded runs always require human approval by default; score thresholds `T_MATCH` and `T_PARTIAL` will be calibrated from the eval set.
- Separate SQLite databases & connections: `store.py` and `audit.py` use separate connections to `AEGIS_DB_PATH` (`aegis.db`), and LangGraph `SqliteSaver` uses its own file `AEGIS_CHECKPOINT_DB` (`aegis_checkpoints.db`) and connection with WAL + `busy_timeout`.
