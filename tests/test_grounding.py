from eka_core.grounding import verify_grounding

LOG = "ERROR java.lang.OutOfMemoryError: Java heap space"
CHUNK = {
    "id": "runbook:jvm.md#1",
    "text": (
        "# Java Heap OutOfMemoryError Fix Guide\n"
        "When a JVM throws OutOfMemoryError: Java heap space, raise -Xmx to at least 2048m."
    ),
    "score": 0.9,
}


def test_heading_only_quote_fails():
    dx_with_hash = {
        "citations": [{"chunk_id": "runbook:jvm.md#1", "quote": "# Java Heap OutOfMemoryError Fix Guide"}],
        "log_evidence": [{"quote": "java.lang.OutOfMemoryError: Java heap space"}],
    }
    res1 = verify_grounding(dx_with_hash, [CHUNK], LOG)
    assert not res1.ok
    assert res1.failed

    dx_heading_text = {
        "citations": [{"chunk_id": "runbook:jvm.md#1", "quote": "Java Heap OutOfMemoryError Fix Guide"}],
        "log_evidence": [{"quote": "java.lang.OutOfMemoryError: Java heap space"}],
    }
    res2 = verify_grounding(dx_heading_text, [CHUNK], LOG)
    assert not res2.ok
    assert res2.failed


def test_short_quote_under_six_words_fails():
    dx = {
        "citations": [{"chunk_id": "runbook:jvm.md#1", "quote": "at least 2048m."}],
        "log_evidence": [{"quote": "java.lang.OutOfMemoryError: Java heap space"}],
    }
    res = verify_grounding(dx, [CHUNK], LOG)
    assert not res.ok
    assert res.failed


def test_body_sentence_with_at_least_six_words_passes():
    dx = {
        "citations": [{"chunk_id": "runbook:jvm.md#1", "quote": "raise -Xmx to at least 2048m."}],
        "log_evidence": [{"quote": "java.lang.OutOfMemoryError: Java heap space"}],
    }
    res = verify_grounding(dx, [CHUNK], LOG)
    assert res.ok
    assert not res.failed
