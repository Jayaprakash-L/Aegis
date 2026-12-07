import json
from pathlib import Path

import httpx

from eka_core.llm import GroqLLM
from scripts.smoke_llm import build_runbook_chunks, run_smoke


def test_build_runbook_chunks_splits_on_headings(tmp_path):
    rb = tmp_path / "jvm.md"
    rb.write_text(
        "# OOM Errors\nRaise -Xmx to at least 2048m.\n\n## GC Overhead\nEnable G1GC.\n",
        encoding="utf-8",
    )
    chunks = build_runbook_chunks(rb)
    assert len(chunks) == 2
    assert chunks[0]["id"] == "runbook:jvm.md#1"
    assert "Raise -Xmx to at least 2048m." in chunks[0]["text"]
    assert chunks[1]["id"] == "runbook:jvm.md#2"
    assert "Enable G1GC." in chunks[1]["text"]


def test_run_smoke_records_and_evaluates_guards(monkeypatch, tmp_path):
    monkeypatch.setenv("LLM_MODEL", "llama-3.3-70b-versatile")
    monkeypatch.setenv("GROQ_API_KEY", "test-key")

    log_file = tmp_path / "ci.log"
    log_file.write_text("ERROR java.lang.OutOfMemoryError: Java heap space", encoding="utf-8")
    rb_file = tmp_path / "jvm.md"
    rb_file.write_text("# Heap\nRaise -Xmx to at least 2048m.\n", encoding="utf-8")

    pom_file = tmp_path / "pom.xml"
    pom_file.write_text("<jvm>-Xmx512m</jvm>\n", encoding="utf-8")

    payload = {
        "root_cause": "heap too small",
        "edits": [{"path": "pom.xml", "old": "<jvm>-Xmx512m</jvm>", "new": "<jvm>-Xmx2048m</jvm>"}],
        "citations": [{"chunk_id": "runbook:jvm.md#1", "quote": "Raise -Xmx to at least 2048m."}],
        "log_evidence": [{"quote": "java.lang.OutOfMemoryError: Java heap space"}],
    }
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(payload)}}]})

    llm = GroqLLM(
        mode="record",
        cassettes_dir=tmp_path / "cassettes",
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    res = run_smoke(log_file, rb_file, llm=llm, file_mappings=[f"pom.xml={pom_file}"])
    assert len(calls) == 1
    assert res["grounding"].ok is True
    assert len(res["grounding"].verified) == 2
    assert res["grounding"].failed == []
    assert res["patch"] == {"ok": True, "reasons": [], "files": ["pom.xml"]}
    assert res["verify_patch_applies"] == {"ok": True, "reasons": []}
    assert res["unread_file_rule"] == {"ok": True, "unread_files": [], "reason": ""}
    assert len(list((tmp_path / "cassettes").glob("*.json"))) == 1
