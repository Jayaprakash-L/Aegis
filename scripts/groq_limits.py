"""Check Groq rate-limit headers with a 1-token chat completion request."""
from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any

import httpx

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from eka_core.llm import DEFAULT_GROQ_BASE_URL, DEFAULT_TIMEOUT
from eka_core.triage import redact_secrets


def _load_env_local(path: Path = Path(".env.local")) -> None:
    if not path.is_file():
        return
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def check_groq_limits(http_client: httpx.Client | None = None) -> dict[str, Any]:
    """Send one max_tokens=1 request with LLM_MODEL and return status, headers, and error body."""
    model = os.environ.get("LLM_MODEL", "").strip()
    if not model:
        raise ValueError("LLM_MODEL environment variable is required")
    api_key = os.environ.get("GROQ_API_KEY", "").strip()
    if not api_key:
        raise ValueError("GROQ_API_KEY environment variable is required")

    base_url = (os.environ.get("LLM_BASE_URL") or DEFAULT_GROQ_BASE_URL).rstrip("/")
    url = f"{base_url}/chat/completions"
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": "hi"}],
        "max_tokens": 1,
    }
    if http_client is not None:
        resp = http_client.post(url, headers=headers, json=payload, timeout=DEFAULT_TIMEOUT)
    else:
        with httpx.Client(timeout=DEFAULT_TIMEOUT) as client:
            resp = client.post(url, headers=headers, json=payload)

    rate_headers = {
        k.lower(): redact_secrets(v)
        for k, v in resp.headers.items()
        if k.lower() == "retry-after" or k.lower().startswith("x-ratelimit-")
    }
    error_body = redact_secrets(resp.text) if resp.status_code >= 400 else ""
    return {
        "status": resp.status_code,
        "headers": dict(sorted(rate_headers.items())),
        "error_body": error_body,
    }


def main() -> int:
    _load_env_local()
    res = check_groq_limits()
    print(f"status: {res['status']}")
    for k, v in res["headers"].items():
        print(f"{k}: {v}")
    if res["error_body"]:
        print(f"error_body: {res['error_body']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
