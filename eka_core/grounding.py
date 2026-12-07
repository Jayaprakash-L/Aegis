"""Real grounding: a citation only counts if its quote appears VERBATIM in the source it names.
Replaces the old check that looked for the substring "Page" in a string the code itself had built."""
import re
from dataclasses import dataclass, field

def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", s or "").strip().lower()


def _body_text(text: str) -> str:
    return "\n".join(
        line for line in (text or "").splitlines()
        if not line.lstrip().startswith("#")
    )

@dataclass
class Grounding:
    ok: bool
    verified: list = field(default_factory=list)
    failed: list = field(default_factory=list)   # fed back to the LLM for one self-correction round

def verify_grounding(diagnosis: dict, chunks: list, log_text: str, min_quote: int = 12) -> Grounding:
    """diagnosis['citations'] = [{chunk_id, quote}]  (runbook / past-incident evidence)
       diagnosis['log_evidence'] = [{quote}]          (lines of the real failing log)"""
    by_id = {c["id"]: _norm(_body_text(c["text"])) for c in chunks}
    log_n, verified, failed = _norm(log_text), [], []
    for c in diagnosis.get("citations", []):
        raw_q = c.get("quote", "")
        q = _norm(raw_q)
        src = by_id.get(c.get("chunk_id"))
        if src is None:
            failed.append(f"chunk {c.get('chunk_id')!r} was not retrieved")
        elif raw_q.lstrip().startswith("#") or len(q.split()) < 6 or len(q) < min_quote or q not in src:
            failed.append(f"quote not found verbatim in chunk {c.get('chunk_id')!r}: {raw_q[:60]!r}")
        else:
            verified.append(("runbook", c["chunk_id"], raw_q))
    for e in diagnosis.get("log_evidence", []):
        q = _norm(e.get("quote", ""))
        if len(q) < min_quote or q not in log_n:
            failed.append(f"log quote not found in the real log: {e.get('quote','')[:60]!r}")
        else:
            verified.append(("log", None, e["quote"]))
    # at least one verified claim AND no fabricated one: "no citation, no action", enforced
    return Grounding(ok=bool(verified) and not failed, verified=verified, failed=failed)
