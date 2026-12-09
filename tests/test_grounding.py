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


def test_heading_only_quote_dropped_when_log_verifies_but_blocks_alone():
    dx_with_hash = {
        "citations": [{"chunk_id": "runbook:jvm.md#1", "quote": "# Java Heap OutOfMemoryError Fix Guide"}],
        "log_evidence": [{"quote": "java.lang.OutOfMemoryError: Java heap space"}],
    }
    res1 = verify_grounding(dx_with_hash, [CHUNK], LOG)
    assert res1.ok is True
    assert res1.fabricated == []
    assert any("heading-only quote" in d for d in res1.dropped)

    dx_heading_text = {
        "citations": [{"chunk_id": "runbook:jvm.md#1", "quote": "Java Heap OutOfMemoryError Fix Guide"}],
        "log_evidence": [{"quote": "java.lang.OutOfMemoryError: Java heap space"}],
    }
    res2 = verify_grounding(dx_heading_text, [CHUNK], LOG)
    assert res2.ok is True
    assert any("heading-only quote" in d for d in res2.dropped)

    # Without any verified item, weak/heading-only quotes alone still block!
    res_only_weak = verify_grounding(
        {"citations": [{"chunk_id": "runbook:jvm.md#1", "quote": "# Java Heap OutOfMemoryError Fix Guide"}], "log_evidence": []},
        [CHUNK],
        LOG,
    )
    assert res_only_weak.ok is False
    assert any("heading-only quote" in d for d in res_only_weak.dropped)


def test_fabricated_quote_still_blocks_with_mismatch_pos_and_context():
    dx_fab_cit = {
        "citations": [{"chunk_id": "runbook:jvm.md#1", "quote": "When a JVM throws OutOfMemoryError: Java heap space, raise -Xmx to at least 4096m."}],
        "log_evidence": [{"quote": "java.lang.OutOfMemoryError: Java heap space"}],
    }
    res_cit = verify_grounding(dx_fab_cit, [CHUNK], LOG)
    assert res_cit.ok is False
    assert len(res_cit.fabricated) == 1 and res_cit.failed == res_cit.fabricated
    assert "mismatch at pos " in res_cit.fabricated[0]
    assert "quote=" in res_cit.fabricated[0] and "source=" in res_cit.fabricated[0]

    dx_fab_log = {
        "citations": [{"chunk_id": "runbook:jvm.md#1", "quote": "raise -Xmx to at least 2048m."}],
        "log_evidence": [{"quote": "java.lang.OutOfMemoryError: native heap space"}],
    }
    res_log = verify_grounding(dx_fab_log, [CHUNK], LOG)
    assert res_log.ok is False
    assert len(res_log.fabricated) == 1
    assert "mismatch at pos " in res_log.fabricated[0]


def test_non_verbatim_ellipsis_not_special_cased_and_non_alnum_or_long_classed_weak():
    # Quote containing '...' present verbatim in source verifies cleanly (no ellipsis rejection)
    ellipsis_log = 'E assert "Did you mean ...?" in usage'
    res_literal_ellipsis = verify_grounding(
        {"citations": [], "log_evidence": [{"quote": ellipsis_log}]},
        [CHUNK],
        ellipsis_log,
    )
    assert res_literal_ellipsis.ok is True
    assert res_literal_ellipsis.dropped == []

    # Non-verbatim quote with '...' is judged by containment (FABRICATED plain-text -> blocks)
    res_plain_gap = verify_grounding(
        {
            "citations": [{"chunk_id": "runbook:jvm.md#1", "quote": "When a JVM throws ... at least 2048m."}],
            "log_evidence": [{"quote": "java.lang.OutOfMemoryError: Java heap space"}],
        },
        [CHUNK],
        LOG,
    )
    assert res_plain_gap.ok is False
    assert any("mismatch at pos " in f for f in res_plain_gap.fabricated)

    # Non-verbatim quote with non-alphanumeric ratio > 0.4 is WEAK (dropped, does not block)
    sym_quote = '"\x1b[?25l\x1b[?2004h\x1b[>4;2m====!!??"'
    res_sym = verify_grounding(
        {
            "citations": [{"chunk_id": "runbook:jvm.md#1", "quote": "raise -Xmx to at least 2048m."}],
            "log_evidence": [
                {"quote": "java.lang.OutOfMemoryError: Java heap space"},
                {"quote": sym_quote},
            ],
        },
        [CHUNK],
        LOG,
    )
    assert res_sym.ok is True
    assert res_sym.fabricated == []
    assert any("mostly non-alphanumeric" in d for d in res_sym.dropped)

    # Non-verbatim quote longer than 240 chars is WEAK (dropped, does not block)
    long_missing = ("when gradle build fails with daemon memory error " * 6).strip()
    assert len(long_missing) > 240
    res_long = verify_grounding(
        {
            "citations": [{"chunk_id": "runbook:jvm.md#1", "quote": "raise -Xmx to at least 2048m."}],
            "log_evidence": [
                {"quote": "java.lang.OutOfMemoryError: Java heap space"},
                {"quote": long_missing},
            ],
        },
        [CHUNK],
        LOG,
    )
    assert res_long.ok is True
    assert res_long.fabricated == []
    assert any("longer than 240 chars" in d for d in res_long.dropped)

    # Plain-text short quote still blocks as FABRICATED even with verified citation
    res_short = verify_grounding(
        {
            "citations": [{"chunk_id": "runbook:jvm.md#1", "quote": "at least 2048m."}],
            "log_evidence": [{"quote": "java.lang.OutOfMemoryError: Java heap space"}],
        },
        [CHUNK],
        LOG,
    )
    assert res_short.ok is True
    assert any("quote shorter than minimum" in d for d in res_short.dropped)

    low_chunk = {**CHUNK, "score": 0.05}
    res_low = verify_grounding(
        {
            "citations": [{"chunk_id": "runbook:jvm.md#1", "quote": "raise -Xmx to at least 2048m."}],
            "log_evidence": [{"quote": "java.lang.OutOfMemoryError: Java heap space"}],
        },
        [low_chunk],
        LOG,
    )
    assert res_low.ok is True
    assert any("irrelevant-but-real chunk" in d for d in res_low.dropped)


def test_emoji_and_escape_sequence_normalization_verify():
    emoji_log = "Oh no! \U0001f4a5 \U0001f494 \U0001f4a5\n5 files would be reformatted."
    dx_emoji = {
        "citations": [],
        "log_evidence": [{"quote": "Oh no! U0001f4a5 U0001f494 U0001f4a5"}],
    }
    res_emoji = verify_grounding(dx_emoji, [CHUNK], emoji_log)
    assert res_emoji.ok is True
    assert not res_emoji.failed

    esc_log = r'expected "\x1b[?25l\x1b[?2004hready" to match output'
    dx_esc = {
        "citations": [],
        "log_evidence": [{"quote": "\x1b[?25l\u001b[?2004hready"}],
    }
    res_esc = verify_grounding(dx_esc, [CHUNK], esc_log)
    assert res_esc.ok is True
    assert not res_esc.failed


def test_body_sentence_with_at_least_six_words_passes():
    dx = {
        "citations": [{"chunk_id": "runbook:jvm.md#1", "quote": "raise -Xmx to at least 2048m."}],
        "log_evidence": [{"quote": "java.lang.OutOfMemoryError: Java heap space"}],
    }
    res = verify_grounding(dx, [CHUNK], LOG)
    assert res.ok
    assert not res.failed
