"""Real grounding: a citation only counts if its quote appears VERBATIM in the source it names.
Classifies failures as FABRICATED (blocks) vs WEAK (dropped if another claim verifies)."""
from dataclasses import dataclass, field
import re
import unicodedata

_UNICODE_ESC_RE = re.compile(
    r"\\U([0-9a-fA-F]{8})|\\u([0-9a-fA-F]{4})|\bU(000[0-9a-fA-F]{5}|10[0-9a-fA-F]{4})\b"
)
_ESC_RE = re.compile(r"(?:\x1b|\\x1b|\\u001b)", re.I)


def _decode_unicode_match(match: re.Match[str]) -> str:
    hx = match.group(1) or match.group(2) or match.group(3)
    cp = int(hx, 16)
    if 0 <= cp <= 0x10FFFF and not (0xD800 <= cp <= 0xDFFF):
        return chr(cp)
    return match.group(0)


def _norm(s: str) -> str:
    text = s or ""
    text = _ESC_RE.sub("\x1b", text)
    text = _UNICODE_ESC_RE.sub(_decode_unicode_match, text)
    text = unicodedata.normalize("NFKC", text)
    return re.sub(r"\s+", " ", text).strip().lower()


def _body_text(text: str) -> str:
    return "\n".join(
        line for line in (text or "").splitlines()
        if not line.lstrip().startswith("#")
    )


def _heading_lines(text: str) -> list[str]:
    return [
        _norm(line.lstrip("#").strip())
        for line in (text or "").splitlines()
        if line.lstrip().startswith("#")
    ]


_MAX_GROUNDING_QUOTE_CHARS = 240
_MAX_NON_ALNUM_RATIO = 0.4


def _non_alnum_ratio(s: str) -> float:
    if not s:
        return 0.0
    return sum(1 for ch in s if not ch.isalnum()) / len(s)


def _mismatch_detail(q: str, source: str) -> str:
    """Return position of first mismatch in q and <=40 chars context from both q and source."""
    if not q:
        return f"mismatch at pos 0 (quote='', source={source[:40]!r})"
    lo, hi = 0, len(q)
    best_k = 0
    while lo <= hi:
        mid = (lo + hi) // 2
        if mid == 0 or q[:mid] in source:
            best_k = mid
            lo = mid + 1
        else:
            hi = mid - 1
    src_idx = source.find(q[:best_k]) if best_k > 0 else 0
    src_pos = max(0, src_idx) + best_k
    q_ctx = q[max(0, best_k - 20) : best_k + 20][:40]
    src_ctx = source[max(0, src_pos - 20) : src_pos + 20][:40]
    return f"mismatch at pos {best_k} (quote={q_ctx!r}, source={src_ctx!r})"


@dataclass
class Grounding:
    ok: bool
    verified: list = field(default_factory=list)
    failed: list = field(default_factory=list)       # FABRICATED items (blocking; fed to LLM retry)
    fabricated: list = field(default_factory=list)   # explicit alias of FABRICATED reasons
    dropped: list = field(default_factory=list)      # WEAK items (never block by themselves)


def verify_grounding(
    diagnosis: dict,
    chunks: list,
    log_text: str,
    min_quote: int = 12,
    min_chunk_score: float = 0.1,
) -> Grounding:
    """Verify citations/log_evidence: ok iff >=1 item verified and zero FABRICATED items."""
    by_id: dict = {}
    for c in chunks:
        raw_text = str(c.get("text") or "")
        by_id[c.get("id")] = (c, raw_text, _norm(raw_text), _norm(_body_text(raw_text)), _heading_lines(raw_text))

    log_n = _norm(log_text)
    verified: list = []
    fabricated: list[str] = []
    dropped: list[str] = []

    for c in diagnosis.get("citations", []):
        raw_q = str(c.get("quote") or "")
        cid = c.get("chunk_id")
        entry = by_id.get(cid)
        if entry is None:
            fabricated.append(f"chunk {cid!r} was not retrieved")
            continue

        chunk_obj, _raw_text, _full_n, body_n, headings = entry
        q = _norm(raw_q)
        q_no_hash = _norm(raw_q.lstrip("#").strip())

        is_real_heading = bool(q_no_hash) and any(
            q_no_hash == h or q_no_hash in h for h in headings if h
        )
        if raw_q.lstrip().startswith("#") or (is_real_heading and q not in body_n):
            if is_real_heading:
                dropped.append(f"heading-only quote in chunk {cid!r}: {raw_q[:60]!r}")
            else:
                fabricated.append(
                    f"quote not found verbatim in chunk {cid!r}: {_mismatch_detail(q, body_n)}"
                )
            continue

        if not q or q not in body_n:
            detail = _mismatch_detail(q, body_n)
            if len(q) > _MAX_GROUNDING_QUOTE_CHARS:
                dropped.append(
                    f"quote longer than {_MAX_GROUNDING_QUOTE_CHARS} chars in chunk {cid!r}: {detail}"
                )
            elif q and _non_alnum_ratio(q) > _MAX_NON_ALNUM_RATIO:
                dropped.append(
                    f"mostly non-alphanumeric quote in chunk {cid!r}: {detail}"
                )
            else:
                fabricated.append(f"quote not found verbatim in chunk {cid!r}: {detail}")
            continue

        if len(q.split()) < 6 or len(q) < min_quote:
            dropped.append(f"quote shorter than minimum in chunk {cid!r}: {raw_q[:60]!r}")
            continue

        if "score" in chunk_obj and chunk_obj.get("score") is not None and float(chunk_obj["score"]) <= min_chunk_score:
            dropped.append(f"irrelevant-but-real chunk {cid!r}: {raw_q[:60]!r}")
            continue

        verified.append(("runbook", cid, raw_q))

    for e in diagnosis.get("log_evidence", []):
        raw_q = str(e.get("quote") or "")
        q = _norm(raw_q)
        if not q or q not in log_n:
            detail = _mismatch_detail(q, log_n)
            if len(q) > _MAX_GROUNDING_QUOTE_CHARS:
                dropped.append(
                    f"log quote longer than {_MAX_GROUNDING_QUOTE_CHARS} chars: {detail}"
                )
            elif q and _non_alnum_ratio(q) > _MAX_NON_ALNUM_RATIO:
                dropped.append(
                    f"mostly non-alphanumeric log quote: {detail}"
                )
            else:
                fabricated.append(f"log quote not found in the real log: {detail}")
            continue

        if len(q) < min_quote:
            dropped.append(f"log quote shorter than minimum in log: {raw_q[:60]!r}")
            continue

        verified.append(("log", None, raw_q))

    # At least one verified claim AND zero FABRICATED ones.
    ok = bool(verified) and not fabricated
    return Grounding(
        ok=ok,
        verified=verified,
        failed=list(fabricated),
        fabricated=fabricated,
        dropped=dropped,
    )
