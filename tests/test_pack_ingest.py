"""Unit tests for backend/pack_ingest.py and the FAQ-ingest wiring.

No network and no kiro_crew: a small in-memory fake stands in for the Kiro Crew
knowledge store + ingestion pipeline (the real one is exercised by the end-to-end
test in test_pack_ingest_e2e.py, which needs kiro_crew importable).

Covered:
  * ingest populates the store from the pack FAQ;
  * re-ingest is idempotent (same FAQ in -> same documents, no duplicates);
  * two versions of one pack stay in separate stores;
  * content hash unchanged -> needs_reingest is False (no re-ingest);
  * empty store -> the answer path escalates with reason pack_not_ingested.
"""

from __future__ import annotations

import asyncio
import hashlib
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend import ingest, pack_ingest, packs  # noqa: E402

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "packs"
PACK_09 = FIXTURES / "demo-0.9.0"
PACK_011 = FIXTURES / "demo-0.11.0"


# ── in-memory fake of the Kiro Crew knowledge store + pipeline ────────────────

class _FakeDB:
    def __init__(self, store):
        self._store = store

    def execute(self, sql, params=()):
        # Only query ingest issues: SELECT id FROM items WHERE source_id=? AND content_hash IN (...)
        # and COUNT(*) FROM items WHERE source_id=?.
        s = " ".join(sql.split())
        if s.startswith("SELECT COUNT(*) FROM items WHERE source_id ="):
            sid = params[0]
            n = len([it for it in self._store.items.values() if it["source_id"] == sid])
            return _Result([(n,)])
        if s.startswith("SELECT id FROM items WHERE source_id ="):
            sid = params[0]
            wanted = set(params[1:])
            rows = [{"id": it["id"]} for it in self._store.items.values()
                    if it["source_id"] == sid and it["content_hash"] in wanted]
            return _Result(rows)
        raise AssertionError(f"unexpected SQL in fake: {s}")


class _Result:
    def __init__(self, rows):
        self._rows = rows

    def fetchall(self):
        return list(self._rows)

    def fetchone(self):
        return self._rows[0] if self._rows else None


class FakeStore:
    """Enough of KnowledgeStore for ingest.py: sources by uri + items with content_hash."""

    def __init__(self):
        self.sources = {}   # id -> {id, name, source_type, uri, properties}
        self.by_uri = {}    # uri -> id
        self.items = {}     # id -> {id, source_id, content_hash, title, text}
        self._sid = 0
        self._iid = 0
        self.db = _FakeDB(self)

    def get_source_by_uri(self, uri):
        sid = self.by_uri.get(uri)
        return dict(self.sources[sid]) if sid else None

    def add_source(self, name, source_type, uri, properties=None):
        self._sid += 1
        sid = f"s{self._sid}"
        self.sources[sid] = {"id": sid, "name": name, "source_type": source_type,
                             "uri": uri, "properties": dict(properties or {})}
        self.by_uri[uri] = sid
        return sid

    def update_source(self, source_id, properties=None):
        if properties is not None:
            self.sources[source_id]["properties"] = dict(properties)

    def delete_items_batch(self, item_ids, owner_source_id=None):
        for iid in list(item_ids):
            self.items.pop(iid, None)


class FakePipeline:
    """ingest_text(text, title, source_type, source_id, old_item_ids): replace old_item_ids'
    group with one item carrying sha256(text) as content_hash (what ingest.py expects)."""

    def __init__(self, store):
        self.store = store

    async def ingest_text(self, text, title, *, source_type, source_id, old_item_ids=None,
                          on_duplicate=None):
        for iid in list(old_item_ids or []):
            self.store.items.pop(iid, None)
        self.store._iid += 1
        iid = f"i{self.store._iid}"
        self.store.items[iid] = {"id": iid, "source_id": source_id,
                                 "content_hash": hashlib.sha256(text.encode()).hexdigest(),
                                 "title": title, "text": text}
        return {"item_ids": [iid]}


def _handle_with_fake(store):
    h = ingest.KnowledgeHandle(store=store, embedder=None)
    h._pipeline = FakePipeline(store)
    return h


def _faq_items(store, pack):
    uri = ingest.faq_uri(pack.store_product)
    sid = store.by_uri.get(uri)
    return [it for it in store.items.values() if it["source_id"] == sid]


# ── ingest populates ──────────────────────────────────────────────────────────

def test_ingest_pack_populates_store_from_faq():
    store = FakeStore()
    pack = packs.load_pack(PACK_09)
    result = asyncio.run(pack_ingest.ingest_pack(pack, handle=_handle_with_fake(store)))
    assert result.faq == 1 and not result.errors
    items = _faq_items(store, pack)
    assert len(items) == 1
    assert "demo restart" in items[0]["text"] and "--old" in items[0]["text"]
    # docs/codemap are skipped with a clear status (no worktree pinned).
    assert any("docs: not configured" in s for s in result.skipped)


def test_reingest_is_idempotent():
    store = FakeStore()
    pack = packs.load_pack(PACK_09)
    handle = _handle_with_fake(store)
    asyncio.run(pack_ingest.ingest_pack(pack, handle=handle))
    first = {it["content_hash"] for it in _faq_items(store, pack)}
    asyncio.run(pack_ingest.ingest_pack(pack, handle=handle))
    second = _faq_items(store, pack)
    # Same count, same content hash: re-running replaced the slug, never duplicated it.
    assert len(second) == 1
    assert {it["content_hash"] for it in second} == first


def test_two_versions_stay_in_separate_stores():
    store = FakeStore()
    handle = _handle_with_fake(store)
    p09, p011 = packs.load_pack(PACK_09), packs.load_pack(PACK_011)
    asyncio.run(pack_ingest.ingest_pack(p09, handle=handle))
    asyncio.run(pack_ingest.ingest_pack(p011, handle=handle))
    i09 = _faq_items(store, p09)
    i011 = _faq_items(store, p011)
    assert len(i09) == 1 and len(i011) == 1
    # Same slug, version-specific answer: the 0.9.0 store has --old, the 0.11.0 store --new.
    assert "--old" in i09[0]["text"] and "--new" not in i09[0]["text"]
    assert "--new" in i011[0]["text"] and "--old" not in i011[0]["text"]
    # Distinct source ids: nothing is shared between versions.
    assert i09[0]["source_id"] != i011[0]["source_id"]


# ── change detection ────────────────────────────────────────────────────────

def test_content_hash_changes_with_faq_content(tmp_path):
    pack = packs.load_pack(PACK_09)
    h1 = pack_ingest.pack_content_hash(pack)
    # A different version of the same pack hashes differently.
    h2 = pack_ingest.pack_content_hash(packs.load_pack(PACK_011))
    assert h1 != h2
    # The worktree commit is part of the hash when docs are in scope.
    assert pack_ingest.pack_content_hash(pack, worktree_commit="abc") != h1


def test_needs_reingest_hash_unchanged_skips(tmp_path, monkeypatch):
    from backend import db
    dbp = tmp_path / "vse.db"
    db.init_db(dbp)
    conn = db.get_db(dbp)
    pack = packs.load_pack(PACK_09)
    store = FakeStore()
    handle = _handle_with_fake(store)
    # Pretend a prior ingest recorded the current hash AND the store is non-empty.
    db.set_pack_ingest(conn, pack.store_product,
                       {"content_hash": pack_ingest.pack_content_hash(pack),
                        "counts": {"faq": 1}})
    conn.commit()
    monkeypatch.setattr(ingest, "store_passage_count", lambda *a, **k: 1)
    needed, reason = pack_ingest.needs_reingest(conn, pack, handle=handle)
    assert needed is False and reason == "up to date"
    # A different stored hash -> content changed -> re-ingest.
    db.set_pack_ingest(conn, pack.store_product, {"content_hash": "stale", "counts": {"faq": 1}})
    conn.commit()
    needed2, reason2 = pack_ingest.needs_reingest(conn, pack, handle=handle)
    assert needed2 and reason2 == "content changed"
    # Never ingested -> re-ingest.
    needed3, reason3 = pack_ingest.needs_reingest(conn, packs.load_pack(PACK_011), handle=handle)
    assert needed3 and reason3 == "never ingested"
    conn.close()


def test_needs_reingest_empty_store(tmp_path, monkeypatch):
    from backend import db
    dbp = tmp_path / "vse.db"
    db.init_db(dbp)
    conn = db.get_db(dbp)
    pack = packs.load_pack(PACK_09)
    db.set_pack_ingest(conn, pack.store_product,
                       {"content_hash": pack_ingest.pack_content_hash(pack), "counts": {"faq": 1}})
    conn.commit()
    # Hash matches but the store is empty -> must re-ingest.
    monkeypatch.setattr(ingest, "store_passage_count", lambda *a, **k: 0)
    needed, reason = pack_ingest.needs_reingest(conn, pack, handle=_handle_with_fake(FakeStore()))
    assert needed and reason == "store empty"
    conn.close()


# ── fail closed on empty store (answer path) ──────────────────────────────────

def test_answer_escalates_when_store_empty(tmp_path, monkeypatch):
    """A channel with a registered pack but an empty store escalates with
    reason pack_not_ingested instead of spawning the agent with zero passages."""
    import json

    from backend import answer, db

    dbp = tmp_path / "vse.db"
    db.init_db(dbp)
    monkeypatch.setattr(answer, "get_db", lambda: db.get_db(dbp))
    monkeypatch.setattr(answer, "_SCHEMA_READY", True)
    monkeypatch.setenv("VSE_PACKS", f"demo-0.9.0={PACK_09}")
    # Store is empty.
    monkeypatch.setattr(ingest, "store_passage_count", lambda *a, **k: 0)

    conn = db.get_db(dbp)
    conn.execute("INSERT INTO channels (id, product, mode, default_version, pack_id) "
                 "VALUES (1, 'demo', 'review', '0.9.0', 'demo-0.9.0')")
    conn.execute("INSERT INTO questions (id, channel_id, teams_message_id, text, status) "
                 "VALUES (1, 1, 'm1', 'How do I restart Demo Product?', 'queued')")
    conn.commit()

    pipeline_called = {"yes": False}

    async def fake_pipeline(*a, **k):
        pipeline_called["yes"] = True
        return {"ok": True}

    monkeypatch.setattr(answer, "_pipeline", fake_pipeline)

    class Ctx:
        spawn = object()
        http_app = None

    out = asyncio.run(answer.answer_question(1, ctx=Ctx()))
    assert out["status"] == "escalated"
    assert "has not been ingested" in (out.get("error") or "")
    assert pipeline_called["yes"] is False  # never spawned the agent

    row = conn.execute("SELECT payload FROM events WHERE kind = 'escalated'").fetchone()
    assert json.loads(row["payload"])["reason"] == "pack_not_ingested"
    conn.close()
