from eka_core.audit import GENESIS_HASH, append_audit, init_audit_db, verify_audit_chain


def test_audit_chain_append_and_verify():
    conn = init_audit_db()
    valid, broken = verify_audit_chain(conn)
    assert valid is True and broken == []

    e1 = append_audit(conn, "acme", "agent", "VERIFIED", "pr=1")
    e2 = append_audit(conn, "acme", "mgr@acme", "APPROVED", "manual")
    e3 = append_audit(conn, "globex", "agent", "BLOCKED", "citation")

    assert e1["prev_hash"] == GENESIS_HASH
    assert e2["prev_hash"] == e1["hash"]
    assert e3["prev_hash"] == e2["hash"]

    valid, broken = verify_audit_chain(conn)
    assert valid is True and broken == []


def test_audit_chain_detects_tampering_and_deletion():
    conn = init_audit_db()
    e1 = append_audit(conn, "acme", "agent", "ACTION_A", "authentic")
    e2 = append_audit(conn, "acme", "agent", "ACTION_B", "authentic")
    append_audit(conn, "acme", "agent", "ACTION_C", "authentic")

    conn.execute("UPDATE audit_log SET detail = 'TAMPERED' WHERE id = ?", (e2["id"],))
    conn.commit()
    valid, broken = verify_audit_chain(conn)
    assert valid is False and e2["id"] in broken

    conn2 = init_audit_db()
    a1 = append_audit(conn2, "acme", "agent", "A1", "ok")
    a2 = append_audit(conn2, "acme", "agent", "A2", "ok")
    a3 = append_audit(conn2, "acme", "agent", "A3", "ok")
    conn2.execute("DELETE FROM audit_log WHERE id = ?", (a2["id"],))
    conn2.commit()
    valid2, broken2 = verify_audit_chain(conn2)
    assert valid2 is False and broken2 == [a3["id"]]
    assert a1["id"] not in broken2
