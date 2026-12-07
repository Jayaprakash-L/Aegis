# Architectural Decisions

- httpx for LLM calls: already installed, avoids an SDK
- Structured edits limitation: creating new files is out of scope for now; edits whose path is not in `real_files` fail closed (`PatchBuildError`).
