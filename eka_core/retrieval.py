"""Hybrid runbook and past-incident retrieval (Chroma/in-memory embeddings + BM25, 0.7/0.3)."""
from __future__ import annotations

import hashlib
import importlib
import logging
import math
import os
import re
from collections import Counter
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable

logger = logging.getLogger(__name__)

_HEADING_RE = re.compile(r"(?m)^(?=#{1,6}\s+)")
_TOKEN_RE = re.compile(r"[a-z0-9_.\-]+")
_SPLIT_SUBTOKEN_RE = re.compile(r"[._\-]+")
_EMBED_DIM = 256
DEFAULT_EMBED_MODEL = "minishlab/potion-retrieval-32M"
_BM25_SATURATION_K = 5.0


def _tokenize(text: str) -> list[str]:
    raw_tokens = _TOKEN_RE.findall((text or "").lower())
    tokens: list[str] = []
    for tok in raw_tokens:
        tokens.append(tok)
        parts = [p for p in _SPLIT_SUBTOKEN_RE.split(tok) if p and p != tok]
        tokens.extend(parts)
    return tokens


def _char_trigrams(text: str) -> list[str]:
    norm = re.sub(r"\s+", " ", (text or "").lower()).strip()
    if len(norm) < 3:
        return [norm] if norm else []
    return [norm[i : i + 3] for i in range(len(norm) - 2)]


@lru_cache(maxsize=4)
def _load_local_embedder(model_id: str) -> Any | None:
    """Load local Model2Vec static embedding model once per process (offline-first)."""
    if not model_id or model_id.lower() in {"hashing", "none", "disabled"}:
        return None
    try:
        m2v = importlib.import_module("model2vec")
        static_cls = getattr(m2v, "StaticModel")
    except Exception:
        return None
    try:
        return static_cls.from_pretrained(model_id, local_files_only=True)
    except Exception:
        try:
            return static_cls.from_pretrained(model_id)
        except Exception as exc:
            logger.warning("Falling back to hashing vectors (failed loading %s: %s)", model_id, exc)
            return None


def _hash_embed_text(text: str, dim: int = _EMBED_DIM) -> list[float]:
    """Deterministic L2-normalized feature-hashing fallback when no dense model is available."""
    vec = [0.0] * dim
    for tok in _tokenize(text):
        digest = hashlib.blake2b(f"w:{tok}".encode("utf-8"), digest_size=8).digest()
        idx = int.from_bytes(digest[:4], "little") % dim
        sign = 1.0 if (digest[4] & 1) == 0 else -1.0
        vec[idx] += sign * 2.0
    for tri in _char_trigrams(text):
        digest = hashlib.blake2b(f"c:{tri}".encode("utf-8"), digest_size=8).digest()
        idx = int.from_bytes(digest[:4], "little") % dim
        sign = 1.0 if (digest[4] & 1) == 0 else -1.0
        vec[idx] += sign * 0.5
    norm = math.sqrt(sum(v * v for v in vec))
    if norm == 0.0:
        return vec
    return [v / norm for v in vec]


def _embed_text(text: str, *, embedder: Any | None = None, dim: int = _EMBED_DIM) -> list[float]:
    """Compute an L2-normalized semantic embedding via local Model2Vec (with hashing fallback)."""
    if embedder is not None:
        raw = embedder.encode(text or "")
        vec = [float(x) for x in raw]
        norm = math.sqrt(sum(v * v for v in vec))
        return [v / norm for v in vec] if norm > 0.0 else vec
    return _hash_embed_text(text, dim=dim)


def _cosine(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    return max(0.0, min(1.0, dot))


def chunk_markdown(path: Path, root_dir: Path | None = None, source: str = "runbook") -> list[dict[str, Any]]:
    """Split a markdown file on headings into chunk records {id, text, source}."""
    text = path.read_text(encoding="utf-8")
    sections = [part.strip() for part in _HEADING_RE.split(text) if part.strip()]
    label = path.relative_to(root_dir).as_posix() if root_dir is not None else path.name
    return [
        {
            "id": f"{source}:{label}#{idx}",
            "text": section,
            "source": source,
        }
        for idx, section in enumerate(sections, start=1)
    ]


def load_runbooks_from_dir(runbooks_dir: str | Path) -> list[dict[str, Any]]:
    """Load and heading-chunk all .md files under runbooks_dir."""
    root = Path(runbooks_dir)
    if not root.is_dir():
        return []
    chunks: list[dict[str, Any]] = []
    for md_path in sorted(root.rglob("*.md")):
        chunks.extend(chunk_markdown(md_path, root_dir=root, source="runbook"))
    return chunks


def _try_init_chroma_collection(name: str) -> Any | None:
    """Return an ephemeral Chroma collection if chromadb is installed, else None."""
    try:
        chromadb = importlib.import_module("chromadb")
    except ImportError:
        return None
    try:
        client = chromadb.EphemeralClient()
        return client.get_or_create_collection(name=name, metadata={"hnsw:space": "cosine"})
    except Exception:
        return None


class HybridRetriever:
    """Hybrid retriever combining vector similarity (0.7) and BM25 (0.3)."""

    def __init__(
        self,
        runbooks_dir: str | Path | None = None,
        chunks: list[dict[str, Any]] | None = None,
        use_chroma: bool = True,
        vec_weight: float = 0.7,
        bm25_weight: float = 0.3,
        embed_model: str | None = None,
    ) -> None:
        self.vec_weight = vec_weight
        self.bm25_weight = bm25_weight
        self.chunks: list[dict[str, Any]] = []
        self._vectors: list[list[float]] = []
        self._tf: list[Counter[str]] = []
        self._doc_lens: list[int] = []
        self._df: Counter[str] = Counter()
        self._avgdl: float = 0.0
        self._chroma = _try_init_chroma_collection("eka_runbooks") if use_chroma else None
        self.backend: str = "chroma" if self._chroma is not None else "in-memory"
        model_id = (
            embed_model
            if embed_model is not None
            else os.environ.get("AEGIS_EMBED_MODEL", DEFAULT_EMBED_MODEL)
        )
        self._embedder = None if self._chroma is not None else _load_local_embedder(model_id)
        if self._chroma is not None:
            self.embedder: str = "chroma-default"
        elif self._embedder is not None:
            self.embedder = f"model2vec:{model_id}"
        else:
            self.embedder = "hashing-fallback"
        logger.info("HybridRetriever active backend=%s embedder=%s", self.backend, self.embedder)

        initial: list[dict[str, Any]] = []
        if runbooks_dir is not None:
            initial.extend(load_runbooks_from_dir(runbooks_dir))
        if chunks:
            initial.extend(chunks)
        if initial:
            self.add_chunks(initial)

    def add_chunks(self, chunks: list[dict[str, Any]]) -> None:
        """Index new chunks into both BM25 and vector storage."""
        if not chunks:
            return
        for chunk in chunks:
            record = {
                "id": str(chunk["id"]),
                "text": str(chunk["text"]),
                "source": str(chunk.get("source", "runbook")),
            }
            self.chunks.append(record)
            tokens = _tokenize(record["text"])
            tf = Counter(tokens)
            self._tf.append(tf)
            self._doc_lens.append(len(tokens))
            for term in tf.keys():
                self._df[term] += 1
            if self._chroma is None:
                self._vectors.append(_embed_text(record["text"], embedder=self._embedder))

        total_len = sum(self._doc_lens)
        self._avgdl = total_len / len(self._doc_lens) if self._doc_lens else 0.0

        if self._chroma is not None:
            self._chroma.upsert(
                ids=[str(c["id"]) for c in chunks],
                documents=[str(c["text"]) for c in chunks],
                metadatas=[{"source": str(c.get("source", "runbook"))} for c in chunks],
            )

    def add_past_incident(self, run_id: str, text: str) -> dict[str, Any]:
        """Add a verified past incident chunk to the retrieval index."""
        chunk = {"id": f"past_incident:{run_id}", "text": text, "source": "past_incident"}
        self.add_chunks([chunk])
        return chunk

    def _vector_scores(self, query: str) -> dict[str, float]:
        if not self.chunks:
            return {}
        if self._chroma is not None:
            res = self._chroma.query(
                query_texts=[query],
                n_results=len(self.chunks),
                include=["distances"],
            )
            ids = (res.get("ids") or [[]])[0]
            dists = (res.get("distances") or [[]])[0]
            return {
                cid: max(0.0, min(1.0, 1.0 - float(dist)))
                for cid, dist in zip(ids, dists)
            }
        q_vec = _embed_text(query, embedder=self._embedder)
        return {
            chunk["id"]: _cosine(q_vec, doc_vec)
            for chunk, doc_vec in zip(self.chunks, self._vectors)
        }

    def _bm25_scores(
        self,
        query: str,
        k1: float = 1.5,
        b: float = 0.75,
        sat_k: float = _BM25_SATURATION_K,
    ) -> dict[str, float]:
        n_docs = len(self.chunks)
        if n_docs == 0 or self._avgdl == 0.0:
            return {}
        q_terms = _tokenize(query)
        if not q_terms:
            return {c["id"]: 0.0 for c in self.chunks}

        raw_scores: dict[str, float] = {}
        for chunk, tf, dl in zip(self.chunks, self._tf, self._doc_lens):
            score = 0.0
            for term in q_terms:
                freq = tf.get(term, 0)
                if freq == 0:
                    continue
                df = self._df.get(term, 0)
                idf = math.log((n_docs - df + 0.5) / (df + 0.5) + 1.0)
                denom = freq + k1 * (1.0 - b + b * (dl / self._avgdl))
                score += idf * (freq * (k1 + 1.0)) / denom
            raw_scores[chunk["id"]] = score

        # Query-independent saturating normalization keeps weak 1-token matches below 1.0
        return {
            cid: (val / (val + sat_k)) if val > 0.0 else 0.0
            for cid, val in raw_scores.items()
        }

    def retrieve(self, query: str, top_k: int = 5) -> list[dict[str, Any]]:
        """Return top_k chunks sorted by 0.7*vector + 0.3*bm25."""
        if not self.chunks or top_k <= 0:
            return []
        vec_scores = self._vector_scores(query)
        bm25_scores = self._bm25_scores(query)

        scored: list[dict[str, Any]] = []
        for chunk in self.chunks:
            cid = chunk["id"]
            combined = (
                self.vec_weight * vec_scores.get(cid, 0.0)
                + self.bm25_weight * bm25_scores.get(cid, 0.0)
            )
            scored.append(
                {
                    "id": cid,
                    "text": chunk["text"],
                    "score": round(float(combined), 4),
                    "source": chunk["source"],
                }
            )
        scored.sort(key=lambda item: item["score"], reverse=True)
        return scored[:top_k]

    def as_retriever(self, top_k: int = 5) -> Callable[[str, str], list[dict[str, Any]]]:
        """Return a (tenant, log) callable compatible with graph.py deps.retrieve."""
        def _retrieve(_tenant: str, log: str) -> list[dict[str, Any]]:
            return self.retrieve(log, top_k=top_k)

        return _retrieve
