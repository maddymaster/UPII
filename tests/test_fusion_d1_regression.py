"""Regression tests for D-1 fusion: timestamp normalisation and fusion scoring.

Storage is real SQLite and LanceDB under tmp_path with a deterministic hash
embedder, so no model is loaded.
"""
import hashlib
import math
import os
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import numpy as np
import pytest

from upii.analysis.embeddings import Embedder
from upii.core import timeutil
from upii.core.timeutil import (
    document_datetime_to_naive_utc,
    stored_timestamp_to_naive_utc,
)
from upii.ingestion.chunker import RecursiveChunker
from upii.ingestion.loader import LocalLoader
from upii.ingestion.pipeline import ingest_document
from upii.storage.db import DB
from upii.storage.vector import LocalVectorStore


class FakeModel:
    """8-d unit vectors from a hash of the text: identical text, identical vector."""

    def _vec(self, text):
        d = hashlib.sha256(text.encode("utf-8")).digest()
        v = np.array([b / 255.0 for b in d[:8]])
        return v / np.linalg.norm(v)

    def encode(self, texts, **_):
        if isinstance(texts, str):
            return self._vec(texts)
        return np.array([self._vec(t) for t in texts])


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(Embedder, "_instance", FakeModel())
    with patch("upii.core.config.config.db_path", str(tmp_path / "upii.db")), \
         patch("upii.core.config.config.vector_store_path", str(tmp_path / "vectors")):
        db = DB()
        db.init_db()
        yield db, LocalVectorStore(), tmp_path


def _write(folder, name, text):
    p = folder / name
    p.write_text(text)
    return str(p)


def _ingest(path, db, vs):
    docs = list(LocalLoader().load(path))
    assert len(docs) == 1
    for d in docs:
        ingest_document(d, db, vs, Embedder(), RecursiveChunker())
    return docs[0]


def _vector_rows(vs):
    return vs._get_table().to_arrow().to_pylist()


def _local_offset():
    return datetime(2026, 6, 1).astimezone().utcoffset()


# -- timestamp normalisation ---------------------------------------------------

def test_document_datetime_normalises_to_naive_utc():
    z = document_datetime_to_naive_utc(datetime(2026, 12, 20, 10, 0, tzinfo=timezone.utc))
    ist = document_datetime_to_naive_utc(
        datetime(2026, 12, 20, 15, 30, tzinfo=timezone(timedelta(hours=5, minutes=30)))
    )
    assert z == ist == datetime(2026, 12, 20, 10, 0)
    assert z.tzinfo is None
    assert document_datetime_to_naive_utc("2026-12-20T10:00:00Z") == datetime(2026, 12, 20, 10, 0)
    local_midnight = datetime(2026, 12, 20)
    assert document_datetime_to_naive_utc(local_midnight) == local_midnight - _local_offset()
    assert document_datetime_to_naive_utc("not a date") is None


def test_stored_timestamp_parsing():
    assert stored_timestamp_to_naive_utc("2026-12-21T10:00:00+05:30") == datetime(2026, 12, 21, 4, 30)
    assert stored_timestamp_to_naive_utc("2026-12-20T10:00:00+00:00") == datetime(2026, 12, 20, 10, 0)
    # Naive vector timestamps written by this version are already UTC.
    assert stored_timestamp_to_naive_utc("2026-12-20T10:00:00") == datetime(2026, 12, 20, 10, 0)
    assert stored_timestamp_to_naive_utc(None) is None
    assert stored_timestamp_to_naive_utc("garbage") is None


def test_rehydrate_handles_timezone_aware_frontmatter_dates(env):
    """Frontmatter dates with Z or +05:30 offsets must not crash retrieval.

    Same instant written two ways gets the same stored timestamp, and recency
    orders a newer document above an older one.
    """
    db, vs, tmp = env
    from upii.analysis.rehydration import ContextRehydrator

    _ingest(_write(tmp, "z.md", "---\ndate: 2026-12-20T10:00:00Z\n---\nProject Omega chose MiniLM embeddings.\n"), db, vs)
    _ingest(_write(tmp, "ist_same.md", "---\ndate: 2026-12-20T15:30:00+05:30\n---\nProject Omega chose MiniLM embeddings for retrieval.\n"), db, vs)
    _ingest(_write(tmp, "old.md", "---\ndate: 2026-01-05T09:00:00+05:30\n---\nProject Omega embedding choice was revisited.\n"), db, vs)
    _ingest(_write(tmp, "new.md", "---\ndate: 2026-12-28T23:00:00Z\n---\nProject Omega embeddings benchmark rerun.\n"), db, vs)

    rows = _vector_rows(vs)
    stamps = {r["text"].strip(): r["timestamp"] for r in rows}
    for ts in stamps.values():
        assert "+" not in ts and not ts.endswith("Z"), ts
        assert datetime.fromisoformat(ts).tzinfo is None
    assert stamps["Project Omega chose MiniLM embeddings."] == "2026-12-20T10:00:00"
    assert stamps["Project Omega chose MiniLM embeddings for retrieval."] == "2026-12-20T10:00:00"
    assert stamps["Project Omega embedding choice was revisited."] == "2026-01-05T03:30:00"

    timeutil.set_now_override(datetime(2026, 12, 30))
    try:
        ranked = ContextRehydrator().rehydrate(
            "Project Omega embeddings", limit=10,
            weights={"semantic": 0.0, "temporal": 1.0, "relational": 0.0},
        )
    finally:
        timeutil.set_now_override(None)
    assert len(ranked) == 4
    order = [r.text.strip() for r in ranked]
    assert order[0] == "Project Omega embeddings benchmark rerun."
    assert order[-1] == "Project Omega embedding choice was revisited."
    temporal = {r.text.strip(): r.signals["temporal"] for r in ranked}
    assert temporal["Project Omega chose MiniLM embeddings."] == pytest.approx(
        temporal["Project Omega chose MiniLM embeddings for retrieval."]
    )


def test_rehydrate_survives_aware_timestamps_in_older_index(env):
    """Rows written before normalisation may still carry an offset; scoring converts them."""
    db, vs, tmp = env
    from upii.analysis.rehydration import ContextRehydrator

    _ingest(_write(tmp, "a.md", "---\ndate: 2026-12-20\n---\nProject Omega chose MiniLM embeddings.\n"), db, vs)
    table = vs._get_table()
    table.update(where="true", values={"timestamp": "2026-12-20T10:00:00+00:00"})
    ranked = ContextRehydrator().rehydrate("Project Omega embeddings", limit=5)
    assert ranked and ranked[0].signals["temporal"] > 0


def test_loader_uses_frontmatter_date_over_mtime(env):
    db, vs, tmp = env
    p = _write(tmp, "dated.md", "---\ndate: 2026-03-04\n---\nA dated note.\n")
    old = datetime(2026, 11, 1).timestamp()
    os.utime(p, (old, old))
    doc = list(LocalLoader().load(p))[0]
    assert doc.created_at == datetime(2026, 3, 4)

    p2 = _write(tmp, "undated.md", "An undated note.\n")
    os.utime(p2, (old, old))
    doc2 = list(LocalLoader().load(p2))[0]
    assert doc2.created_at == datetime.fromtimestamp(old)


def test_vector_timestamp_is_document_date_not_ingest_time(env):
    db, vs, tmp = env
    _ingest(_write(tmp, "dated.md", "---\ndate: 2026-03-04T12:00:00Z\n---\nA dated note.\n"), db, vs)
    rows = _vector_rows(vs)
    assert [r["timestamp"] for r in rows] == ["2026-03-04T12:00:00"]


def test_pipeline_passes_document_timestamp_to_every_chunk(env):
    db, vs, tmp = env
    body = " ".join(f"Sentence number {i} about the quarterly plan and its owners." for i in range(120))
    _ingest(_write(tmp, "long.md", f"---\ndate: 2026-02-03T08:00:00Z\n---\n{body}\n"), db, vs)
    rows = _vector_rows(vs)
    assert len(rows) >= 2
    assert {r["timestamp"] for r in rows} == {"2026-02-03T08:00:00"}
    stored = db.get_connection().execute("SELECT created_at FROM documents").fetchall()
    assert str(stored[0][0]).startswith("2026-02-03 08:00:00")


def test_yaml_frontmatter_date_does_not_break_document_upsert(env):
    """A YAML `date:` is a datetime.date in metadata; it must serialise, not crash."""
    db, vs, tmp = env
    _ingest(_write(tmp, "dated.md", "---\ndate: 2026-03-04\nauthor: someone\n---\nA dated note.\n"), db, vs)
    meta = db.get_connection().execute("SELECT metadata FROM documents").fetchone()[0]
    assert "2026-03-04" in meta


# -- relational scoring ----------------------------------------------------------

def _mock_relational(monkeypatch, edges_by_entity, total_chunks, hits):
    from upii.core.types import Chunk

    class MockEmbedder:
        def encode(self, *args):
            return np.zeros(384)
    monkeypatch.setattr("upii.analysis.rehydration.Embedder.get_instance", lambda: MockEmbedder())

    class MockVectorStore:
        def __init__(self, *a, **k):
            pass
        def search_scored(self, vec, limit=5, where_clause=None):
            return [
                {"chunk": Chunk(f"d_{h}", h, h, 0, 0), "distance": 0.3, "timestamp": "2026-12-30T00:00:00"}
                for h in hits
            ]
    monkeypatch.setattr("upii.analysis.rehydration.LocalVectorStore", MockVectorStore)

    class MockDB:
        def init_db(self):
            pass
        def get_chunk_count(self):
            return total_chunks
        def get_calendar_events(self, *a, **k):
            return []
        def chunk_owners(self, ids):
            return {}
        def get_entity_edges(self, name):
            for key, edges in edges_by_entity.items():
                if key.lower() in name.lower():
                    return edges
            return []
    monkeypatch.setattr("upii.analysis.rehydration.DB", lambda: MockDB())


def _edges(prefix, chunks, conf, extra=0):
    out = [{"chunk_hash": c, "text": c, "doc_id": "d", "confidence": conf} for c in chunks]
    out += [{"chunk_hash": f"{prefix}_{i}", "text": "x", "doc_id": "d", "confidence": conf} for i in range(extra)]
    return out


def _idf(n, df):
    return math.log(1.0 + n / df) / math.log(1.0 + n)


def test_multi_entity_relational_scores_are_summed(monkeypatch):
    """Two matched query entities contribute their sum, not the larger of the two."""
    from upii.analysis.rehydration import ContextRehydrator

    # Omega: 2 chunks, Sivan: 2 chunks, corpus of 40 -> neither is a stop-entity.
    _mock_relational(
        monkeypatch,
        {
            "Omega": _edges("o", ["c_one", "c_both"], 0.8),
            "Sivan": _edges("s", ["c_both", "c_sivan"], 0.8),
        },
        total_chunks=40,
        hits=["c_one", "c_both", "c_sivan"],
    )
    ranked = ContextRehydrator().rehydrate(
        "What did Dr. Sivan decide for Project Omega?", limit=5,
        weights={"semantic": 0.0, "temporal": 0.0, "relational": 1.0},
    )
    rel = {r.chunk_hash: r.signals["relational"] for r in ranked}
    # c_both = 2 * 0.8 * idf; c_one = c_sivan = 0.8 * idf; floor = 0.8 < 1.6.
    assert rel["c_both"] == pytest.approx(1.0)
    assert rel["c_one"] == pytest.approx(0.5)
    assert rel["c_sivan"] == pytest.approx(0.5)
    assert ranked[0].chunk_hash == "c_both"


def test_relational_normalisation_floor_keeps_low_idf_entity_below_one(monkeypatch):
    """A single fairly common entity must not be inflated to 1.0 by max-normalisation."""
    from upii.analysis.rehydration import ContextRehydrator

    # 5 of 40 chunks = 12.5%, below the 15% stop-entity guard, but IDF < 1.
    _mock_relational(
        monkeypatch,
        {"Omega": _edges("o", ["c_omega"], 0.9, extra=4)},
        total_chunks=40,
        hits=["c_omega", "c_other"],
    )
    ranked = ContextRehydrator().rehydrate(
        "What is the status of Project Omega?", limit=5,
        weights={"semantic": 0.0, "temporal": 0.0, "relational": 1.0},
    )
    rel = {r.chunk_hash: r.signals["relational"] for r in ranked}
    expected = 0.9 * _idf(40, 5) / 0.9
    assert expected < 1.0
    assert rel["c_omega"] == pytest.approx(expected)


def test_relational_idf_downweights_common_entities(monkeypatch):
    """With equal confidence, a chunk linked to a rarer entity scores higher."""
    from upii.analysis.rehydration import ContextRehydrator

    _mock_relational(
        monkeypatch,
        {
            "Omega": _edges("o", ["c_rare"], 0.9),            # df 1
            "Sivan": _edges("s", ["c_common"], 0.9, extra=4),  # df 5
        },
        total_chunks=40,
        hits=["c_rare", "c_common"],
    )
    ranked = ContextRehydrator().rehydrate(
        "What did Dr. Sivan decide for Project Omega?", limit=5,
        weights={"semantic": 0.0, "temporal": 0.0, "relational": 1.0},
    )
    rel = {r.chunk_hash: r.signals["relational"] for r in ranked}
    # Denominator is floored at 0.9, so the normalised scores are the IDF values.
    assert rel["c_rare"] == pytest.approx(_idf(40, 1))
    assert rel["c_common"] == pytest.approx(_idf(40, 5))
    assert rel["c_rare"] > rel["c_common"]
    assert ranked[0].chunk_hash == "c_rare"
