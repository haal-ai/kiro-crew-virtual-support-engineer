"""End-to-end FAQ ingest + retrieval against the REAL knowledge store.

Uses a temp Kiro Crew KnowledgeStore (no embedder, so keyword/FTS search — the same
degraded path the app uses when Ollama is down; no model download), ingests the REAL
knowledge pack's FAQ, then asks three FAQ questions and confirms retrieval returns the
matching FAQ passage for each. This is the evidence that a registered pack can actually
answer from its FAQ once loaded.

Skips cleanly when kiro_crew is not importable (plain system Python / CI without it),
so the suite stays green everywhere; the unit coverage in test_pack_ingest.py does not
need it.
"""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

pytest.importorskip("kiro_crew", reason="end-to-end retrieval needs kiro_crew importable")

from backend import ingest, pack_ingest, packs, retrieval  # noqa: E402

# The real pack checkout. Skip if it is not present (another machine / fresh clone).
REAL_PACK = Path(os.environ.get("VSE_KNOWLEDGE_PACK", "~/projects/vse-knowledge/kirocrew")).expanduser()

# (question, keywords that must appear in the top FAQ passage for a correct hit)
E2E_QUESTIONS = [
    ("What is a conductor and how does the work ledger work?",
     ["work ledger", "conductor", "worker"]),
    ("What is Artifact Deploy and is a deployed page public?",
     ["Artifact Deploy", "public", "AWS"]),
    ("How do I stop the gateway from updating itself?",
     ["auto_update false", "notifies"]),
]


def _real_store(tmp_path):
    """A real KnowledgeStore on a temp DB, with a no-embedder handle (keyword search)."""
    from kiro_crew.knowledge.store import KnowledgeStore

    db = tmp_path / "knowledge.db"
    store = KnowledgeStore(str(db))
    return ingest.KnowledgeHandle(store=store, embedder=None)


@pytest.mark.skipif(not REAL_PACK.is_dir(), reason="real pack checkout not present")
def test_e2e_ingest_then_retrieve_faq(tmp_path):
    handle = _real_store(tmp_path)
    pack = packs.load_pack(REAL_PACK)
    assert pack.pack_id == "kirocrew"

    # 1. Ingest the pack FAQ into its versioned store.
    result = asyncio.run(pack_ingest.ingest_pack(pack, handle=handle))
    assert result.faq > 0, f"no FAQ ingested: {result.errors}"
    assert not result.errors, result.errors

    # 2. The store is no longer empty for this product/version.
    count = ingest.store_passage_count(pack.store_product, pack.product_version, handle=handle)
    assert count == result.faq > 0

    # 3. Ask each FAQ question; the matching FAQ passage must come back.
    evidence = []
    for question, keywords in E2E_QUESTIONS:
        hits = retrieval.search_product_knowledge(
            pack.store_product, pack.product_version, question, top_k=8, handle=handle)
        faq_hits = [h for h in hits if h["source"] == "faq"]
        assert faq_hits, f"no FAQ passage retrieved for: {question!r} (hits={len(hits)})"
        top_text = " ".join(h["text"] for h in faq_hits[:3]).lower()
        missing = [k for k in keywords if k.lower() not in top_text]
        assert not missing, f"{question!r}: missing {missing} in retrieved FAQ passages"
        evidence.append((question, faq_hits[0]["title"], round(faq_hits[0]["score"], 5)))

    # Print the evidence so a run log records what matched.
    print("\nE2E FAQ retrieval evidence (pack %s @ %s, %d FAQ passages):"
          % (pack.pack_id, pack.product_version, count))
    for q, title, score in evidence:
        print(f"  Q: {q}\n     -> {title}  (score {score})")


@pytest.mark.skipif(not REAL_PACK.is_dir(), reason="real pack checkout not present")
def test_e2e_reingest_does_not_duplicate(tmp_path):
    handle = _real_store(tmp_path)
    pack = packs.load_pack(REAL_PACK)
    first = asyncio.run(pack_ingest.ingest_pack(pack, handle=handle))
    c1 = ingest.store_passage_count(pack.store_product, pack.product_version, handle=handle)
    second = asyncio.run(pack_ingest.ingest_pack(pack, handle=handle))
    c2 = ingest.store_passage_count(pack.store_product, pack.product_version, handle=handle)
    assert first.faq == second.faq == c1 == c2  # idempotent on the real store too
