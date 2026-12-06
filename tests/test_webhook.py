import hashlib
import hmac
from eka_core.github import verify_github_signature


def _sign(payload: bytes, secret: str) -> str:
    digest = hmac.new(secret.encode("utf-8"), payload, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def test_verify_github_signature_valid():
    payload = b'{"action":"completed"}'
    secret = "whsec_test_secret"
    assert verify_github_signature(payload, _sign(payload, secret), secret) is True


def test_verify_github_signature_invalid_and_tampered():
    payload = b'{"action":"completed"}'
    secret = "whsec_test_secret"
    sig = _sign(payload, secret)
    assert verify_github_signature(payload, "sha256=deadbeef", secret) is False
    assert verify_github_signature(b'{"action":"hacked"}', sig, secret) is False


def test_verify_github_signature_missing_or_malformed_fails_closed(monkeypatch):
    payload = b'{"action":"completed"}'
    monkeypatch.delenv("GITHUB_WEBHOOK_SECRET", raising=False)
    assert verify_github_signature(payload, None, "secret") is False
    assert verify_github_signature(payload, "sha1=abc", "secret") is False
    assert verify_github_signature(payload, "badheader", "secret") is False
    assert verify_github_signature(payload, _sign(payload, "secret"), "") is False
    assert verify_github_signature(payload, _sign(payload, "secret"), None) is False
