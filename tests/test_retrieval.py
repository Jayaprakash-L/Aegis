import sys
from types import SimpleNamespace

import pytest

from eka_core.retrieval import HybridRetriever, chunk_markdown, load_runbooks_from_dir


def test_load_runbooks_from_dir_chunks_by_heading(tmp_path):
    rb1 = tmp_path / "jvm.md"
    rb1.write_text(
        "# Java Heap OOM\nRaise -Xmx to at least 2048m in pom.xml.\n\n"
        "## GC Overhead\nEnable G1GC via -XX:+UseG1GC.\n",
        encoding="utf-8",
    )
    sub = tmp_path / "node"
    sub.mkdir()
    rb2 = sub / "npm.md"
    rb2.write_text("# ERESOLVE\nPin peer dependency versions in package.json.\n", encoding="utf-8")

    chunks = load_runbooks_from_dir(tmp_path)
    assert [c["id"] for c in chunks] == [
        "runbook:jvm.md#1",
        "runbook:jvm.md#2",
        "runbook:node/npm.md#1",
    ]
    assert all(c["source"] == "runbook" for c in chunks)
    assert len(chunk_markdown(rb1)) == 2


def test_hybrid_retrieval_ranks_relevant_chunk_with_07_03_weights(tmp_path):
    (tmp_path / "jvm.md").write_text(
        "# Java Heap Space\nWhen OutOfMemoryError: Java heap space occurs, raise -Xmx to 2048m.\n",
        encoding="utf-8",
    )
    (tmp_path / "python.md").write_text(
        "# ModuleNotFoundError\nSet pythonpath = . in pytest.ini so tests import local packages.\n",
        encoding="utf-8",
    )
    (tmp_path / "docker.md").write_text(
        "# Disk Full\nPrune dangling Docker images before building layers.\n",
        encoding="utf-8",
    )

    retriever = HybridRetriever(runbooks_dir=tmp_path, use_chroma=False)
    assert retriever.backend == "in-memory"
    query = "ERROR java.lang.OutOfMemoryError: Java heap space -Xmx512m"
    results = retriever.retrieve(query, top_k=3)

    assert len(results) == 3
    assert set(results[0].keys()) == {"id", "text", "score", "source"}
    assert results[0]["id"] == "runbook:jvm.md#1"
    assert results[0]["source"] == "runbook"
    assert 0.0 <= results[2]["score"] <= results[0]["score"] <= 1.0

    # Verify exact 0.7 * vector + 0.3 * bm25 weighting
    vec = retriever._vector_scores(query)
    bm25 = retriever._bm25_scores(query)
    expected = round(0.7 * vec["runbook:jvm.md#1"] + 0.3 * bm25["runbook:jvm.md#1"], 4)
    assert results[0]["score"] == expected


def test_past_incident_and_empty_dir(tmp_path):
    empty_retriever = HybridRetriever(runbooks_dir=tmp_path / "missing", use_chroma=False)
    assert empty_retriever.retrieve("anything") == []

    chunk = empty_retriever.add_past_incident("run-42", "Fixed OutOfMemoryError by setting -Xmx2048m")
    assert chunk["source"] == "past_incident"
    hits = empty_retriever.retrieve("OutOfMemoryError -Xmx", top_k=1)
    assert len(hits) == 1
    assert hits[0]["id"] == "past_incident:run-42"
    assert hits[0]["source"] == "past_incident"


def test_chroma_used_when_available(monkeypatch, tmp_path):
    (tmp_path / "ci.md").write_text("# Timeout\nIncrease job timeout-minutes.\n", encoding="utf-8")
    calls = {"upsert": 0, "query": 0}

    class FakeCollection:
        def upsert(self, ids, documents, metadatas):
            calls["upsert"] += 1
            self.ids = ids

        def query(self, query_texts, n_results, include):
            calls["query"] += 1
            return {"ids": [self.ids], "distances": [[0.2]]}

    fake_chroma = SimpleNamespace(
        EphemeralClient=lambda: SimpleNamespace(get_or_create_collection=lambda **kw: FakeCollection())
    )
    monkeypatch.setitem(sys.modules, "chromadb", fake_chroma)

    retriever = HybridRetriever(runbooks_dir=tmp_path, use_chroma=True)
    assert retriever.backend == "chroma"
    res = retriever.retrieve("timeout-minutes", top_k=1)
    assert calls == {"upsert": 1, "query": 1}
    expected_bm25 = retriever._bm25_scores("timeout-minutes")["runbook:ci.md#1"]
    assert 0.0 < expected_bm25 < 1.0
    assert res[0]["score"] == pytest.approx(0.7 * 0.8 + 0.3 * expected_bm25, abs=1e-4)


def test_bm25_non_max_normalized_and_semantic_embedder(tmp_path):
    (tmp_path / "rb.md").write_text(
        "# Missing dependency\nWhen pip install reports No matching distribution found, pin valid requirements.txt.\n\n"
        "# Database connection\nConfigure DATABASE_URL when integration test hits connection refused on localhost.\n",
        encoding="utf-8",
    )
    retriever = HybridRetriever(runbooks_dir=tmp_path, use_chroma=False)
    assert retriever.embedder.startswith("model2vec:") or retriever.embedder == "hashing-fallback"

    weak_bm25 = retriever._bm25_scores("pip")["runbook:rb.md#1"]
    strong_bm25 = retriever._bm25_scores("pip install No matching distribution found requirements.txt")["runbook:rb.md#1"]
    assert 0.0 < weak_bm25 < strong_bm25 < 1.0

