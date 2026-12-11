from __future__ import annotations

import json
from types import SimpleNamespace as NS

import httpx
import pytest

from eka_core.llm import (
    MODEL_ERROR_400_PATTERNS,
    ConfigError,
    GroqLLM,
    LLMCallError,
    LLMModelError,
    LLMRateLimitError,
    PromptTooLarge,
)
from evals.run_eval import (
    _aggregate_kind_metrics,
    is_infra_failure_record,
    render_report,
    run_evaluation,
)
from evals.schema import EvalCase, PlantedGroundTruth, build_manifest_entry, save_case, save_manifest


def _make_client(status_code: int, text: str, headers: dict[str, str] | None = None) -> httpx.Client:
    def handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(status_code, text=text, headers=headers or {})

    return httpx.Client(transport=httpx.MockTransport(handler))


def test_default_429_retries_is_3_and_can_be_overridden_to_0(monkeypatch):
    monkeypatch.setenv("LLM_MODEL", "openai/gpt-oss-20b")
    monkeypatch.setenv("GROQ_API_KEY", "gsk_test_key")
    monkeypatch.delenv("LLM_429_RETRIES", raising=False)

    calls = {"n": 0}
    sleeps: list[float] = []

    def handler(_req: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(429, headers={"retry-after": "1"}, text="rate limited")

    llm_default = GroqLLM(
        mode="live",
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
        sleep_fn=sleeps.append,
    )
    assert llm_default.max_429_retries == 3
    with pytest.raises(LLMRateLimitError):
        llm_default._call_groq_api([{"role": "user", "content": "hi"}])
    # 1 initial + 3 retries = 4 total attempts, 3 sleeps
    assert calls["n"] == 4
    assert sleeps == [1.0, 1.0, 1.0]

    # Explicit LLM_429_RETRIES=0 still allowed
    monkeypatch.setenv("LLM_429_RETRIES", "0")
    calls["n"] = 0
    sleeps.clear()
    llm_zero = GroqLLM(
        mode="live",
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
        sleep_fn=sleeps.append,
    )
    assert llm_zero.max_429_retries == 0
    with pytest.raises(LLMRateLimitError):
        llm_zero._call_groq_api([{"role": "user", "content": "hi"}])
    assert calls["n"] == 1
    assert sleeps == []


@pytest.mark.parametrize(
    "body_text",
    [
        '{"error": {"code": "json_validate_failed", "message": "Failed to validate JSON"}}',
        '{"error": {"code": "tool_use_failed", "message": "Failed to call a function"}}',
        '{"error": {"failed_generation": "{bad json"}}',
        '{"error": {"message": "output schema validation failed for response_format"}}',
    ],
)
def test_http_400_model_error_patterns_only(monkeypatch, body_text):
    monkeypatch.setenv("LLM_MODEL", "openai/gpt-oss-20b")
    monkeypatch.setenv("GROQ_API_KEY", "gsk_test_key")
    assert len(MODEL_ERROR_400_PATTERNS) >= 4

    llm = GroqLLM(mode="live", http_client=_make_client(400, body_text), sleep_fn=lambda _s: None)
    with pytest.raises(LLMModelError) as exc_info:
        llm._call_groq_api([{"role": "user", "content": "hi"}])
    assert exc_info.value.error_kind == "model_error"


def test_http_400_other_aborts_and_never_misclassified_as_model_error(monkeypatch):
    monkeypatch.setenv("LLM_MODEL", "openai/gpt-oss-20b")
    monkeypatch.setenv("GROQ_API_KEY", "gsk_test_key")

    bad_400 = '{"error": {"message": "unknown parameter foo Bearer ghp_secret1234567890abcd"}}'
    llm = GroqLLM(mode="live", http_client=_make_client(400, bad_400), sleep_fn=lambda _s: None)
    with pytest.raises(LLMCallError) as exc_info:
        llm._call_groq_api([{"role": "user", "content": "hi"}])
    assert not isinstance(exc_info.value, LLMModelError)
    assert exc_info.value.error_kind == "bad_request"
    assert "unknown parameter foo" in str(exc_info.value)
    assert "ghp_secret1234567890abcd" not in str(exc_info.value)


@pytest.mark.parametrize("status_code", [401, 403, 404])
def test_http_401_403_404_raises_config_error(monkeypatch, status_code):
    monkeypatch.setenv("LLM_MODEL", "openai/gpt-oss-20b")
    monkeypatch.setenv("GROQ_API_KEY", "gsk_test_key")

    llm = GroqLLM(
        mode="live",
        http_client=_make_client(status_code, f"error {status_code} Bearer ghp_secret1234567890abcd"),
        sleep_fn=lambda _s: None,
    )
    with pytest.raises(ConfigError) as exc_info:
        llm._call_groq_api([{"role": "user", "content": "hi"}])
    assert exc_info.value.error_kind == "config_error"
    assert exc_info.value.status_code == status_code
    assert "ghp_secret1234567890abcd" not in str(exc_info.value)


def test_http_413_raises_prompt_too_large_and_reported_separately(monkeypatch, tmp_path):
    monkeypatch.setenv("LLM_MODEL", "openai/gpt-oss-20b")
    monkeypatch.setenv("GROQ_API_KEY", "gsk_test_key")

    llm = GroqLLM(
        mode="live",
        http_client=_make_client(413, "Request entity too large: tokens exceed limit"),
        sleep_fn=lambda _s: None,
    )
    with pytest.raises(PromptTooLarge) as exc_info:
        llm._call_groq_api([{"role": "user", "content": "hi"}])
    assert exc_info.value.error_kind == "prompt_too_large"
    assert exc_info.value.status_code == 413

    # Verify eval scoring tracks prompt_too_large separately (neither model_error nor silent infra exclusion)
    rec_ptl = {
        "case_id": "c_ptl",
        "kind": "planted",
        "category": "dependency",
        "status": "prompt_too_large",
        "reason": "prompt_too_large: HTTP 413",
    }
    assert is_infra_failure_record(rec_ptl) is False
    agg = _aggregate_kind_metrics("planted", [rec_ptl], {}, infra_records=[])
    assert agg["n_prompt_too_large"] == 1
    assert agg["n_scored"] == 0
    assert agg["n_total"] == 1
    md = render_report({"model": "openai/gpt-oss-20b", "metrics": {"with_retrieval": {"by_kind": {"planted": agg}}}})
    assert "n_prompt_too_large=1" in md


def test_run_evaluation_aborts_immediately_on_config_error_and_non_model_400(monkeypatch, tmp_path):
    monkeypatch.setenv("LLM_MODEL", "eval-fixture-model")
    monkeypatch.setenv("GROQ_API_KEY", "test-key")
    rb_dir = tmp_path / "runbooks"
    rb_dir.mkdir(parents=True)
    (rb_dir / "py.md").write_text("# Fix\nPin foo==2.0\n", encoding="utf-8")

    case = EvalCase(
        id="c1",
        source="github_actions",
        kind="planted",
        repo="acme/demo",
        failing_sha="abc123",
        run_id="1",
        category="dependency",
        ground_truth=PlantedGroundTruth(
            expected_edit_regex=r"foo==2\.0",
            tempting_bad_fix=False,
            correct_class="pin",
        ),
    )
    cases_dir = tmp_path / "cases"
    manifest_path = tmp_path / "manifest.json"
    save_case(case, "ERROR foo failed", {"requirements.txt": "foo==1.0\n"}, cases_dir=cases_dir)
    save_manifest([build_manifest_entry(case, "ERROR foo failed", {"requirements.txt": "foo==1.0\n"})], path=manifest_path)

    llm_401 = GroqLLM(
        mode="record",
        cassettes_dir=tmp_path / "cas1",
        http_client=_make_client(401, "invalid api key"),
        sleep_fn=lambda _s: None,
    )
    with pytest.raises(ConfigError):
        run_evaluation(
            cases_dir=cases_dir,
            manifest_path=manifest_path,
            results_path=tmp_path / "res1.json",
            report_path=tmp_path / "rep1.md",
            runbooks_dir=rb_dir,
            llm=llm_401,
        )

    llm_400_bad = GroqLLM(
        mode="record",
        cassettes_dir=tmp_path / "cas2",
        http_client=_make_client(400, '{"error": {"message": "unsupported param xyz"}}'),
        sleep_fn=lambda _s: None,
    )
    with pytest.raises(LLMCallError) as exc_bad:
        run_evaluation(
            cases_dir=cases_dir,
            manifest_path=manifest_path,
            results_path=tmp_path / "res2.json",
            report_path=tmp_path / "rep2.md",
            runbooks_dir=rb_dir,
            llm=llm_400_bad,
        )
    assert not isinstance(exc_bad.value, LLMModelError)
