"""Output guardrail: the LLM proposes a diff, deterministic code decides if it may even be shown to a human."""
import re

DENY_PATHS = (".github/workflows/", ".git/", ".env", "secrets", "id_rsa")
BAD_ADDED = [r"(curl|wget)[^\n|]*\|\s*(sh|bash)", r"/dev/tcp/", r"\bnc\s+-e\b", r"base64\s+-d", r"ghp_[A-Za-z0-9]{20,}", r"AKIA[0-9A-Z]{12,}"]

def validate_patch(diff: str, allowed_prefixes=None, max_files=3, max_changed=60):
    reasons, files, changed = [], [], 0
    if not diff or "+++ " not in diff:
        return False, ["not a unified diff"], []
    for line in diff.splitlines():
        if line.startswith("+++ "):
            files.append(re.sub(r"^b/", "", line[4:].strip()))
        elif line.startswith(("+", "-")) and not line.startswith(("+++", "---")):
            changed += 1
            if line.startswith("+"):
                for pat in BAD_ADDED:
                    if re.search(pat, line):
                        reasons.append(f"suspicious added line matches /{pat}/")
    if len(files) > max_files: reasons.append(f"touches {len(files)} files (max {max_files})")
    if changed > max_changed: reasons.append(f"{changed} changed lines (max {max_changed})")
    for f in files:
        if any(d in f for d in DENY_PATHS): reasons.append(f"protected path: {f}")
        if allowed_prefixes and not f.startswith(tuple(allowed_prefixes)): reasons.append(f"outside allowed paths: {f}")
    return not reasons, reasons, files
