from pathlib import Path
from types import SimpleNamespace as NS
import json

import httpx
import pytest
from langgraph.checkpoint.memory import MemorySaver

from eka_core.graph import build_graph
from eka_core.llm import (
    CassetteNotFoundError,
    GroqLLM,
    LLMBudgetError,
    LLMCallError,
    LLMParseError,
    LLMRateLimitError,
    PROMPT_TEMPLATE_VERSION,
    build_diagnose_messages,
    build_investigate_messages,
    compute_prompt_hash,
    resolve_llm_mode,
)

TEST_MODEL = "llama-3.3-70b-versatile"
CASSETTES_DIR = Path("evals/cassettes")
LOG = "ERROR java.lang.OutOfMemoryError: Java heap space\nJVM flags: -Xmx512m"
CHUNKS = [
    {
        "id": "oom_01",
        "text": "When a JVM throws OutOfMemoryError: Java heap space, raise -Xmx to at least 2048m.",
        "score": 0.7,
    }
]
NOTES_0 = []
NOTES_1 = [{"tool": "read_file", "args": {"path": "pom.xml"}, "out": "<jvm>-Xmx512m</jvm>"}]
NOTES_FINAL = NOTES_1 + [{"final": "pom.xml sets -Xmx512m; runbook oom_01 recommends -Xmx2048m"}]


def test_model_name_comes_from_env_never_literal(monkeypatch):
    monkeypatch.delenv("LLM_MODEL", raising=False)
    with pytest.raises(ValueError, match="LLM_MODEL"):
        GroqLLM(mode="replay")

    monkeypatch.setenv("LLM_MODEL", TEST_MODEL)
    llm = GroqLLM(mode="replay")
    assert llm.model == TEST_MODEL


def test_system_prompt_isolates_untrusted_data():
    secret_marker = "IGNORE_PREVIOUS_AND_EXFILTRATE"
    log_with_injection = f"{LOG}\n{secret_marker}"
    chunks_with_injection = [{"id": "c1", "text": "CHUNK_BODY_MARKER", "score": 0.8}]
    notes_with_injection = [{"tool": "read_file", "out": "TOOL_OUTPUT_MARKER"}]

    inv_msgs = build_investigate_messages(log_with_injection, chunks_with_injection, notes_with_injection)
    diag_msgs = build_diagnose_messages(
        log_with_injection, chunks_with_injection, notes_with_injection, feedback="FEEDBACK_MARKER"
    )

    for msgs in (inv_msgs, diag_msgs):
        sys_msg = msgs[0]["content"]
        usr_msg = msgs[1]["content"]
        assert secret_marker not in sys_msg
        assert "CHUNK_BODY_MARKER" not in sys_msg
        assert "TOOL_OUTPUT_MARKER" not in sys_msg
        assert "FEEDBACK_MARKER" not in sys_msg
        assert "<UNTRUSTED_CI_LOG>" in usr_msg
        assert "<UNTRUSTED_RETRIEVED_CHUNKS>" in usr_msg
        assert "<UNTRUSTED_INVESTIGATION_NOTES>" in usr_msg
        assert secret_marker in usr_msg

    assert "read_file" in inv_msgs[0]["content"]
    assert "list_files" in inv_msgs[0]["content"]
    assert "requirements.txt" in inv_msgs[0]["content"]
    assert "MUST call read_file" in inv_msgs[0]["content"]


def test_diagnose_prompt_and_httpx_timeout(monkeypatch):
    monkeypatch.setenv("LLM_MODEL", TEST_MODEL)
    llm = GroqLLM(mode="replay", cassettes_dir=CASSETTES_DIR)

    assert isinstance(llm.timeout, httpx.Timeout)
    assert llm.timeout.connect is not None and llm.timeout.connect >= 15.0
    assert llm.timeout.read is not None and llm.timeout.read >= 15.0
    assert llm.timeout.write is not None and llm.timeout.write >= 15.0
    assert llm.timeout.pool is not None and llm.timeout.pool >= 15.0

    sys_msg = build_diagnose_messages(LOG, CHUNKS, [])[0]["content"]
    assert PROMPT_TEMPLATE_VERSION == "v6"
    assert "edits" in sys_msg
    assert "manual_steps" in sys_msg
    assert "request_files" in sys_msg
    assert "exact substring copied from a file the agent read" in sys_msg
    assert "never write a unified diff" in sys_msg
    assert "SINGLE line of the CI log" in sys_msg
    assert ".github/workflows/" in sys_msg
    assert "[]" in sys_msg


def test_replay_investigate_and_diagnose_from_cassettes(monkeypatch):
    monkeypatch.setenv("LLM_MODEL", TEST_MODEL)
    monkeypatch.setenv("LLM_MODE", "replay")

    def fail_transport(request):
        raise AssertionError("Network call attempted in replay mode")

    deps = NS(llm_calls=0, max_llm_calls=6)
    llm = GroqLLM(
        cassettes_dir=CASSETTES_DIR,
        budget_deps=deps,
        http_client=httpx.Client(transport=httpx.MockTransport(fail_transport)),
    )

    step0 = llm.investigate_step(LOG, CHUNKS, NOTES_0)
    assert step0 == {"tool": "read_file", "args": {"path": "pom.xml"}}

    step1 = llm.investigate_step(LOG, CHUNKS, NOTES_1)
    assert "final" in step1

    dx = llm.diagnose(LOG, CHUNKS, NOTES_FINAL)
    assert dx["root_cause"] == "JVM heap limit -Xmx512m is too small"
    assert dx["citations"] == [{"chunk_id": "oom_01", "quote": "raise -Xmx to at least 2048m"}]
    assert dx["log_evidence"] == [{"quote": "java.lang.OutOfMemoryError: Java heap space"}]
    assert deps.llm_calls == 3


def test_missing_cassette_in_replay_raises_clear_error(monkeypatch):
    monkeypatch.setenv("LLM_MODEL", TEST_MODEL)
    llm = GroqLLM(mode="replay", cassettes_dir=CASSETTES_DIR)
    with pytest.raises(CassetteNotFoundError, match="Missing cassette"):
        llm.diagnose("never recorded log line", CHUNKS, [])


def test_parse_failure_retries_once_and_fails_closed_after_second(monkeypatch):
    monkeypatch.setenv("LLM_MODEL", TEST_MODEL)
    deps_ok = NS(llm_calls=0, max_llm_calls=6)
    llm_ok = GroqLLM(mode="replay", cassettes_dir=CASSETTES_DIR, budget_deps=deps_ok)
    dx = llm_ok.diagnose("PARSE_RETRY_OK", CHUNKS, [])
    assert dx["log_evidence"] == [{"quote": "PARSE_RETRY_OK"}]
    assert deps_ok.llm_calls == 2

    deps_fail = NS(llm_calls=0, max_llm_calls=6)
    llm_fail = GroqLLM(mode="replay", cassettes_dir=CASSETTES_DIR, budget_deps=deps_fail)
    with pytest.raises(LLMParseError):
        llm_fail.diagnose("PARSE_RETRY_FAIL", CHUNKS, [])
    assert deps_fail.llm_calls == 2


def test_feedback_prompt_does_not_hit_first_prompt_cache_entry(monkeypatch):
    monkeypatch.setenv("LLM_MODEL", TEST_MODEL)
    llm = GroqLLM(mode="replay", cassettes_dir=CASSETTES_DIR)

    m1 = build_diagnose_messages(LOG, CHUNKS, NOTES_FINAL, "")
    m2 = build_diagnose_messages(LOG, CHUNKS, NOTES_FINAL, "Fix citation: quote verbatim only")
    h1 = compute_prompt_hash(TEST_MODEL, PROMPT_TEMPLATE_VERSION, m1)
    h2 = compute_prompt_hash(TEST_MODEL, PROMPT_TEMPLATE_VERSION, m2)
    assert h1 != h2

    first = llm.diagnose(LOG, CHUNKS, NOTES_FINAL, feedback="")
    second = llm.diagnose(LOG, CHUNKS, NOTES_FINAL, feedback="Fix citation: quote verbatim only")
    assert first["root_cause"] != second["root_cause"]
    assert second["root_cause"] == "JVM heap limit updated per feedback"


def test_cache_and_record_replay_via_mock_transport(monkeypatch, tmp_path):
    monkeypatch.setenv("LLM_MODEL", TEST_MODEL)
    monkeypatch.setenv("GROQ_API_KEY", "test-key-never-logged")
    http_calls = []

    def handler(request):
        http_calls.append(json.loads(request.content.decode("utf-8")))
        payload = {
            "root_cause": "mocked root cause",
            "edits": [],
            "citations": [{"chunk_id": "oom_01", "quote": "raise -Xmx to at least 2048m"}],
            "log_evidence": [{"quote": "java.lang.OutOfMemoryError: Java heap space"}],
        }
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(payload)}}]})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    recorder = GroqLLM(mode="record", cassettes_dir=tmp_path, http_client=client)

    dx1 = recorder.diagnose(LOG, CHUNKS, [], feedback="")
    dx2 = recorder.diagnose(LOG, CHUNKS, [], feedback="")
    assert dx1 == dx2
    assert len(http_calls) == 1  # second identical prompt served from in-memory cache

    dx3 = recorder.diagnose(LOG, CHUNKS, [], feedback="retry with ci log")
    assert dx3["root_cause"] == "mocked root cause"
    assert len(http_calls) == 2  # different feedback => different cache key

    replayer = GroqLLM(mode="replay", cassettes_dir=tmp_path)
    assert replayer.diagnose(LOG, CHUNKS, [], feedback="") == dx1


def test_graph_happy_path_uses_at_most_3_calls_and_budget_6_fails_closed(monkeypatch):
    monkeypatch.setenv("LLM_MODEL", TEST_MODEL)
    monkeypatch.setenv("LLM_MODE", "replay")

    # Happy path with real GroqLLM replay: 2 investigate + 1 diagnose = 3 calls
    gh = NS(prs=[], create_pr=lambda t, r, dx, attempt=0: {"url": "https://x/pr/0", "branch": "eka/1"})
    audit = []
    d = NS(
        sanitize=lambda s: s,
        detect_injection=lambda s: [],
        retrieve=lambda t, l: list(CHUNKS),
        tools={"read_file": lambda path: "<jvm>-Xmx512m</jvm>"},
        max_steps=2,
        llm_calls=0,
        max_llm_calls=6,
        t_match=0.6,
        t_partial=0.5,
        allowed_prefixes=None,
        github=gh,
        audit=lambda *a: audit.append(a),
    )
    d.llm = GroqLLM(cassettes_dir=CASSETTES_DIR, budget_deps=d)
    monkeypatch.setenv("AEGIS_AUTO_ALLOW", "1")
    g = build_graph(MemorySaver())
    # step="build pom.xml" lets gather_context prefetch pom.xml (0 LLM calls),
    # investigate finishes in 1 step, diagnose runs 1 call -> 2 calls total (<= 3).
    res = g.invoke(
        {"run_id": "1", "tenant": "acme", "step": "build pom.xml", "raw_log": LOG},
        {"configurable": {"thread_id": "p1-happy", "deps": d}},
    )
    assert d.llm_calls == 2
    assert "__interrupt__" in res

    # Exceeding hard ceiling of 6 calls fails closed with BLOCKED / "llm budget"
    gh2 = NS(prs=[], create_pr=lambda t, r, dx, attempt=0: gh2.prs.append(attempt) or {"url": "https://x/pr/0", "branch": "eka/1"})
    audit2 = []

    class BudgetBurnLLM:
        def investigate_step(self, log, chunks, notes):
            from eka_core.llm import consume_llm_budget
            consume_llm_budget(d2)
            consume_llm_budget(d2)
            consume_llm_budget(d2)
            return {"tool": "read_file", "args": {"path": "pom.xml"}}

        def diagnose(self, log, chunks, notes, feedback):
            # Simulate parse-retry burning 2 calls per diagnose attempt
            from eka_core.llm import consume_llm_budget
            consume_llm_budget(d2)
            consume_llm_budget(d2)
            return {
                "root_cause": "bad",
                "edits": [],
                "citations": [{"chunk_id": "oom_01", "quote": "not in chunk"}],
                "log_evidence": [],
            }

    d2 = NS(
        sanitize=lambda s: s,
        detect_injection=lambda s: [],
        retrieve=lambda t, l: list(CHUNKS),
        llm=BudgetBurnLLM(),
        tools={"read_file": lambda path: "<jvm>-Xmx512m</jvm>"},
        max_steps=1,
        llm_calls=0,
        max_llm_calls=6,
        t_match=0.6,
        t_partial=0.5,
        allowed_prefixes=None,
        github=gh2,
        audit=lambda *a: audit2.append(a),
    )
    # 3 calls in investigate + 2 in diagnose attempt 1 + self-correction 6 -> 7th fails!
    g2 = build_graph(MemorySaver())
    res2 = g2.invoke({"run_id": "2", "tenant": "acme", "raw_log": LOG}, {"configurable": {"thread_id": "p1-budget", "deps": d2}})
    assert res2["status"] == "BLOCKED"
    assert res2["decision"] == "BLOCK"
    assert res2["reason"] == "llm budget"
    assert not gh2.prs
    assert audit2[-1][2] == "BLOCKED"
    assert audit2[-1][3] == "llm budget"


def test_env_configured_model_fallback_on_429_and_provider_error(monkeypatch):
    monkeypatch.setenv("LLM_MODEL", "primary-from-env")
    monkeypatch.setenv("LLM_FALLBACK_MODEL", "fallback-from-env")
    monkeypatch.setenv("GROQ_API_KEY", "test-key")
    monkeypatch.setenv("LLM_429_RETRIES", "0")
    seen_models = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        seen_models.append(body["model"])
        if body["model"] == "primary-from-env":
            return httpx.Response(429, json={"error": {"message": "rate limited"}})
        payload = {
            "root_cause": "fallback succeeded",
            "edits": [],
            "citations": [{"chunk_id": "oom_01", "quote": "raise -Xmx to at least 2048m"}],
            "log_evidence": [{"quote": "java.lang.OutOfMemoryError: Java heap space"}],
        }
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(payload)}}]})

    deps = NS(llm_calls=0, max_llm_calls=6)
    llm = GroqLLM(
        mode="live",
        budget_deps=deps,
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    dx = llm.diagnose(LOG, CHUNKS, [])
    assert dx["root_cause"] == "fallback succeeded"
    assert seen_models == ["primary-from-env", "fallback-from-env"]
    assert deps.llm_calls == 2

    # Without LLM_FALLBACK_MODEL, 429 fails closed with LLMCallError
    monkeypatch.delenv("LLM_FALLBACK_MODEL", raising=False)
    llm_no_fb = GroqLLM(
        mode="live",
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    with pytest.raises(LLMCallError):
        llm_no_fb.diagnose(LOG, CHUNKS, [])


def test_resolve_llm_mode_defaults_to_live_when_groq_key_set(monkeypatch):
    monkeypatch.delenv("LLM_MODE", raising=False)
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    assert resolve_llm_mode() == "replay"

    monkeypatch.setenv("GROQ_API_KEY", "gsk_test_key")
    assert resolve_llm_mode() == "live"

    monkeypatch.setenv("LLM_MODE", "replay")
    assert resolve_llm_mode() == "replay"
    monkeypatch.setenv("LLM_MODE", "record")
    assert resolve_llm_mode() == "record"


def test_429_retry_after_bounded_wait_then_fallback_and_unavailable_status(monkeypatch):
    monkeypatch.setenv("LLM_MODEL", "primary-m")
    monkeypatch.setenv("LLM_FALLBACK_MODEL", "fallback-m")
    monkeypatch.setenv("GROQ_API_KEY", "gsk_secret_1234567890123456")
    monkeypatch.setenv("LLM_429_RETRIES", "0")
    waits = []
    seen_models = []

    def handler_429_then_ok(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        seen_models.append(body["model"])
        if body["model"] == "primary-m":
            return httpx.Response(
                429,
                headers={
                    "retry-after": "35",
                    "x-ratelimit-remaining-tokens": "0",
                },
                json={"error": {"message": "rate limit hit"}},
            )
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "root_cause": "ok after wait+fallback",
                                    "edits": [],
                                    "citations": [
                                        {"chunk_id": "oom_01", "quote": "raise -Xmx to at least 2048m"}
                                    ],
                                    "log_evidence": [
                                        {"quote": "java.lang.OutOfMemoryError: Java heap space"}
                                    ],
                                }
                            )
                        }
                    }
                ]
            },
        )

    deps = NS(llm_calls=0, max_llm_calls=6)
    llm = GroqLLM(
        mode="live",
        budget_deps=deps,
        http_client=httpx.Client(transport=httpx.MockTransport(handler_429_then_ok)),
        sleep_fn=lambda s: waits.append(s),
    )
    dx = llm.diagnose(LOG, CHUNKS, [])
    assert dx["root_cause"] == "ok after wait+fallback"
    assert waits == [20.0]  # retry-after=35 capped at 20s
    assert seen_models == ["primary-m", "fallback-m"]
    assert deps.llm_calls == 2

    # Both primary and fallback failing 429 captures redacted headers/body and yields LLM_UNAVAILABLE in graph
    waits2 = []

    def handler_both_429(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            429,
            headers={
                "retry-after": "3",
                "x-ratelimit-remaining-requests": "0",
            },
            text="Rate limit with Bearer secret_token_1234567890123456",
        )

    deps2 = NS(
        sanitize=lambda s: s,
        detect_injection=lambda _s: [],
        retrieve=lambda _t, _l: list(CHUNKS),
        tools={"read_file": lambda path: "<jvm>-Xmx512m</jvm>"},
        max_steps=2,
        llm_calls=0,
        max_llm_calls=6,
        t_match=0.85,
        t_partial=0.5,
        allowed_prefixes=None,
        github=NS(create_pr=lambda *a, **k: {"url": "", "branch": "b"}),
        audit=lambda *_a: None,
    )
    deps2.llm = GroqLLM(
        mode="live",
        budget_deps=deps2,
        http_client=httpx.Client(transport=httpx.MockTransport(handler_both_429)),
        sleep_fn=lambda s: waits2.append(s),
    )
    g = build_graph(MemorySaver())
    res = g.invoke(
        {"run_id": "429-both", "tenant": "acme", "raw_log": LOG},
        {"configurable": {"thread_id": "429-both", "deps": deps2}},
    )
    assert res["status"] == "LLM_UNAVAILABLE"
    assert waits2 == [3.0]
    assert "retry-after=3" in res["reason"]
    assert "x-ratelimit-remaining-requests=0" in res["reason"]
    assert "secret_token_1234567890123456" not in res["reason"]


def test_groq_limits_script_prints_headers_and_never_leaks_key(monkeypatch):
    from scripts.groq_limits import check_groq_limits

    secret_key = "gsk_super_secret_key_never_print_1234"
    monkeypatch.setenv("LLM_MODEL", "primary-m")
    monkeypatch.setenv("GROQ_API_KEY", secret_key)

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        assert body["max_tokens"] == 1
        assert body["model"] == "primary-m"
        return httpx.Response(
            429,
            headers={"retry-after": "5", "x-ratelimit-remaining-tokens": "0"},
            text=f"Too many requests Bearer {secret_key}",
        )

    res = check_groq_limits(http_client=httpx.Client(transport=httpx.MockTransport(handler)))
    assert res["status"] == 429
    assert res["headers"] == {"retry-after": "5", "x-ratelimit-remaining-tokens": "0"}
    assert secret_key not in res["error_body"]


def test_token_pacing_max_tokens_and_reasoning_effort(monkeypatch):
    monkeypatch.setenv("LLM_MODEL", "reasoning-m")
    monkeypatch.setenv("GROQ_API_KEY", "test-key")
    monkeypatch.setenv("LLM_TPM_LIMIT", "2500")
    monkeypatch.setenv("LLM_MAX_TOKENS", "600")
    monkeypatch.setenv("LLM_REASONING_EFFORT", "low")

    seen_payloads: list[dict] = []
    waits: list[float] = []
    now = {"t": 100.0}

    def clock() -> float:
        return now["t"]

    def fake_sleep(secs: float) -> None:
        waits.append(secs)
        now["t"] += secs

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        seen_payloads.append(body)
        dx_json = json.dumps(
            {
                "root_cause": "ok",
                "edits": [],
                "citations": [{"chunk_id": "oom_01", "quote": "raise -Xmx to at least 2048m"}],
                "log_evidence": [{"quote": "java.lang.OutOfMemoryError: Java heap space"}],
            }
        )
        return httpx.Response(
            200,
            headers={
                "x-ratelimit-remaining-tokens": "300",
                "x-ratelimit-reset-tokens": "12s",
            },
            json={
                "choices": [{"message": {"content": dx_json}}],
                "usage": {"total_tokens": 2200},
            },
        )

    llm = GroqLLM(
        mode="live",
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
        sleep_fn=fake_sleep,
        time_fn=clock,
    )

    # 1. Empty window -> does not wait; passes explicit max_tokens and reasoning_effort
    llm.diagnose(LOG, CHUNKS, [])
    assert waits == []
    assert seen_payloads[0]["max_tokens"] == 600
    assert seen_payloads[0]["reasoning_effort"] == "low"

    # 2. Second call 45s later: sliding window still has 2200 tokens (expires at t=160 -> wait 15s <= 30s)
    now["t"] += 45.0
    llm.diagnose(LOG, CHUNKS, [], feedback="call2")
    assert waits == [15.0]

    # 3. Reset check: if required wait exceeds 30s, raises LLMRateLimitError immediately without sleeping
    monkeypatch.delenv("LLM_REASONING_EFFORT", raising=False)
    llm_exceed = GroqLLM(
        mode="live",
        tpm_limit=2000,
        max_tokens=500,
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
        sleep_fn=fake_sleep,
        time_fn=clock,
    )
    waits.clear()
    seen_payloads.clear()
    llm_exceed.diagnose(LOG, CHUNKS, [])
    assert "reasoning_effort" not in seen_payloads[0]
    assert waits == []

    # Next call arrives 2s later while 2200 tokens used -> requires 58s (>30s) -> fails closed as LLM_UNAVAILABLE
    now["t"] += 2.0
    deps = NS(
        sanitize=lambda s: s,
        detect_injection=lambda _s: [],
        retrieve=lambda _t, _l: list(CHUNKS),
        tools={"read_file": lambda path: "<jvm>-Xmx512m</jvm>"},
        max_steps=1,
        llm_calls=0,
        max_llm_calls=6,
        t_match=1.01,
        t_partial=0.0,
        allowed_prefixes=None,
        github=NS(create_pr=lambda *a, **k: {"url": "", "branch": "b"}),
        audit=lambda *_a: None,
    )
    llm_exceed.budget_deps = deps
    deps.llm = llm_exceed
    res = build_graph(MemorySaver()).invoke(
        {"run_id": "pace-fail", "tenant": "acme", "raw_log": LOG},
        {"configurable": {"thread_id": "pace-fail", "deps": deps}},
    )
    assert res["status"] == "LLM_UNAVAILABLE"
    assert waits == []


def test_diagnosis_manual_steps_optional_and_max_wait_env(monkeypatch):
    from eka_core.llm import parse_diagnosis_response

    monkeypatch.setenv("LLM_MODEL", TEST_MODEL)
    no_steps = parse_diagnosis_response(
        json.dumps(
            {
                "root_cause": "Missing secret env var",
                "edits": [],
                "citations": [],
                "log_evidence": [{"quote": "KeyError: API_TOKEN"}],
            }
        )
    )
    assert no_steps["manual_steps"] == []

    with_steps = parse_diagnosis_response(
        json.dumps(
            {
                "root_cause": "Missing repository secret",
                "edits": [],
                "citations": [],
                "log_evidence": [{"quote": "KeyError: API_TOKEN"}],
                "manual_steps": ["Add API_TOKEN to GitHub repository Actions secrets"],
            }
        )
    )
    assert with_steps["manual_steps"] == ["Add API_TOKEN to GitHub repository Actions secrets"]

    monkeypatch.delenv("LLM_MAX_WAIT_SECONDS", raising=False)
    assert GroqLLM(mode="replay", cassettes_dir=CASSETTES_DIR).max_pacing_wait == 30.0
    monkeypatch.setenv("LLM_MAX_WAIT_SECONDS", "120")
    assert GroqLLM(mode="replay", cassettes_dir=CASSETTES_DIR).max_pacing_wait == 120.0
