---
name: grounding
description: Rules for citations and patch validation; use when touching diagnose/verify prompts or guards
---
Model output must be JSON with citations [{chunk_id, quote}] and log_evidence [{quote}]. Verify with eka_core.grounding.verify_grounding (normalised verbatim containment, min 12 chars, chunk must be one that was retrieved). On failure feed `failed` back once; second failure = BLOCKED. Patch must pass validate_patch (protected paths, <=3 files, <=60 changed lines, no exfil patterns). Never weaken these to make a demo pass; add a test for any new rule.
