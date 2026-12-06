"""GitHub webhook HMAC-SHA256 verification."""
from __future__ import annotations

import hashlib
import hmac
import os


def verify_github_signature(
    payload_bytes: bytes,
    signature_header: str | None,
    secret: str | None = None,
) -> bool:
    """Validate GitHub X-Hub-Signature-256 header using constant-time comparison."""
    if not signature_header or not signature_header.startswith("sha256="):
        return False

    secret_key = os.environ.get("GITHUB_WEBHOOK_SECRET", "") if secret is None else secret
    if not secret_key:
        return False

    expected_hash = hmac.new(
        secret_key.encode("utf-8"),
        payload_bytes,
        hashlib.sha256,
    ).hexdigest()
    return hmac.compare_digest(signature_header, f"sha256={expected_hash}")
