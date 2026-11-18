"""Product-scoped knowledge retrieval for the Kiro Crew 'virtual-support-engineer' app.

Authoritative spec: artifact ``vse-as-a-kiro-crew-app-design`` section 4. A search
for one product reads ONLY that product's four sources, resolved by URI to a
``source_id``, and merges them in priority order answers > faq > docs > codemap:

    vse://{product}/answers   vse://{product}/faq
    vse://{product}/docs@{version}   vse://{product}/codemap@{version}

It never searches by bare namespace: a namespace is only a label, and searching
it would let one product's documents answer another product's question.

Real Kiro Crew search path (0.9.0 @296969bb0), the one ``local_knowledge_search`` uses:

    kiro_crew/mcp_tools/knowledge.py:198   def local_knowledge_search(name, args)
    kiro_crew/mcp_tools/knowledge.py:252   HybridRetriever(store, embedder=embed_fn, embed_sig=embed_sig)
    kiro_crew/mcp_tools/knowledge.py:254   retriever.search(query, limit=, source_id=, namespace=)
    kiro_crew/mcp_tools/knowledge.py:257   min_score = 0.012 (post-search floor)
    kiro_crew/knowledge/retrieval.py:98    def vector_leg(embedder) -> (embed_fn, embed_sig)
    kiro_crew/knowledge/retrieval.py:114   class HybridRetriever(store, embedder=None, *, embed_sig=None)
    kiro_crew/knowledge/retrieval.py:145   def search(query, limit=10, source_id=None, namespace=None)
                                           -> [{id, title, summary, content, score, source, match_type, ...}]
    kiro_crew/mcp_core.py:546              _get_knowledge_search (cached store + embedder)

OPEN INTEGRATION QUESTION. ``HybridRetriever`` is importable and is what this module
calls, but it is INTERNAL API, not an app SDK: ``AppContext`` (apps/context.py:55)
has no knowledge service, so there is no supported, versioned way for an app to
search the library. In-gateway we reach the live store through
``ctx.http_app["state"].knowledge_store`` (only granted to apps declaring a routes
hook); a script cron opens its own ``KnowledgeStore`` on the same file. Before
production, ask upstream for a ``ctx.knowledge`` SDK (search over an explicit list
of source ids; upsert by URI) or pin the Kiro Crew version and keep a contract test
on ``HybridRetriever.search``. When ``kiro_crew`` cannot be imported (plain system
Python, tests) or the library does not exist yet, search is a best-effort stub that
logs a warning and returns ``[]``.

Behaviour of the real API this module has to compensate for:

- ``source_id`` scopes the SEED legs only (FTS5 keyword + vector). The graph leg is
  deliberately unfiltered (retrieval.py:156), so rows from OTHER sources can come
  back. Every row is therefore post-filtered on ``row["source"] == source_id``. Our
  items are ingested without entity extraction, so the graph leg contributes nothing
  for them anyway.
- ``search`` may return ``limit + 1`` rows (the keyword leg's protected top hit).
- The fused RRF scores are small (the MCP floor is 0.012). The "good enough"
  threshold the design asks for must be calibrated on the golden set; the default
  here is the MCP tool's floor.
- ``search`` is synchronous and blocking (SQLite + embedding). Call it from a worker
  thread, or use ``asearch_product_knowledge``.
- The answers source is product-wide, not per version: each answer carries an
  ``Applies to: <product> <version>`` line, surfaced as ``version`` in the result, and
  the answer job must re-validate answers whose version differs from the question's.
"""

from __future__ import annotations

import asyncio
import logging
import re
from typing import Any

try:  # imported as backend.retrieval by the app loader
    from .ingest import SOURCE_TYPE, KnowledgeHandle, product_source_uris, resolve_handle
except ImportError:  # run directly: python3 backend/retrieval.py
    from ingest import SOURCE_TYPE, KnowledgeHandle, product_source_uris, resolve_handle  # type: ignore

logger = logging.getLogger("kirocrew.app.virtual-support-engineer.retrieval")

PRIORITY = ("answers", "faq", "docs", "codemap")
DEFAULT_MIN_SCORE = 0.012  # mcp_tools/knowledge.py:257; recalibrate on the golden set
MAX_TOP_K = 50

_FRAME_RE = re.compile(r"^Source: vse://\S+ \| [^\n]*\n")
_APPLIES_RE = re.compile(r"^Applies to: \S+ (\S+)\s*$", re.MULTILINE)


def _build_retriever(handle: KnowledgeHandle) -> Any:
    from kiro_crew.knowledge.retrieval import HybridRetriever, vector_leg

    emb = handle.embedder
    try:
        available = bool(emb) and bool(emb.is_available())
    except Exception:  # an embedder probe failure must degrade to keyword search
        available = False
    embed_fn, embed_sig = vector_leg(emb if available else None)
    return HybridRetriever(handle.store, embedder=embed_fn, embed_sig=embed_sig)


def _source_id_for(store: Any, uri: str) -> str | None:
    row = store.get_source_by_uri(uri)
    if not row or row.get("source_type") != SOURCE_TYPE:
        return None
    return row["id"]


def _hit(kind: str, uri: str, version: str, row: dict) -> dict:
    text = _FRAME_RE.sub("", row.get("content") or "", count=1)
    if kind == "answers":
        m = _APPLIES_RE.search(text)
        hit_version = m.group(1) if m else None
    elif kind == "faq":
        hit_version = None
    else:
        hit_version = version
    return {
        "source": kind,
        "uri": uri,
        "text": text,
        "score": float(row.get("score") or 0.0),
        "rank": 0,
        "title": row.get("title") or "",
        "item_id": row.get("id"),
        "version": hit_version,
    }


def _merge(hits_by_source: dict[str, list[dict]], top_k: int,
           per_source_k: int | None) -> list[dict]:
    """Priority merge: answers > faq > docs > codemap.

    Each source first gets up to *per_source_k* of its best hits (default
    ``top_k // 4``, at least 1) so a strong doc or codemap hit is not starved by many
    weak answers; slots left over are filled in priority order. Output is grouped by
    priority, best score first within a source. ``per_source_k=top_k`` gives strict
    priority (a lower source only appears once higher ones run out of hits).
    """
    quota = per_source_k if per_source_k is not None else max(1, top_k // len(PRIORITY))
    chosen = {k: hits_by_source.get(k, [])[:quota] for k in PRIORITY}
    remaining = top_k - sum(len(v) for v in chosen.values())
    for kind in PRIORITY:
        if remaining <= 0:
            break
        pool = hits_by_source.get(kind, [])
        extra = pool[len(chosen[kind]):len(chosen[kind]) + remaining]
        chosen[kind].extend(extra)
        remaining -= len(extra)
    merged = [h for kind in PRIORITY for h in chosen[kind]][:top_k]
    for rank, h in enumerate(merged, 1):
        h["rank"] = rank
    return merged


def search_product_knowledge(
    product: str,
    version: str,
    query: str,
    top_k: int = 8,
    *,
    handle: KnowledgeHandle | None = None,
    min_score: float = DEFAULT_MIN_SCORE,
    per_source_k: int | None = None,
) -> list[dict]:
    """Search one product's four sources and merge them by priority.

    Returns ``[{source, uri, text, score, rank, title, item_id, version}]`` where
    ``source`` is one of answers/faq/docs/codemap and ``rank`` is 1-based in merged
    order. Blocking: run off the event loop. Raises ValueError for an invalid
    product/version (URI injection guard); returns ``[]`` when Kiro Crew's knowledge
    layer is unavailable (see the module docstring's open integration question).
    """
    uris = product_source_uris(product, version)  # validates product + version
    if not isinstance(query, str) or not query.strip():
        return []
    top_k = max(1, min(int(top_k), MAX_TOP_K))
    try:
        handle = resolve_handle(handle)
        retriever = _build_retriever(handle)
    except (ImportError, FileNotFoundError, RuntimeError) as exc:
        logger.warning("vse retrieval unavailable (%s: %s); returning no hits",
                       type(exc).__name__, exc)
        return []

    hits_by_source: dict[str, list[dict]] = {}
    for kind, uri in uris.items():
        sid = _source_id_for(handle.store, uri)
        if sid is None:
            hits_by_source[kind] = []
            continue
        rows = retriever.search(query, limit=top_k, source_id=sid)
        hits = [
            _hit(kind, uri, version, r) for r in rows
            # Graph-leg rows from other sources are dropped here: no cross-product leakage.
            if r.get("source") == sid and float(r.get("score") or 0.0) >= min_score
        ]
        hits.sort(key=lambda h: h["score"], reverse=True)
        hits_by_source[kind] = hits
    return _merge(hits_by_source, top_k, per_source_k)


async def asearch_product_knowledge(product: str, version: str, query: str,
                                    top_k: int = 8, **kwargs: Any) -> list[dict]:
    """``search_product_knowledge`` on a worker thread, for aiohttp handlers and jobs."""
    return await asyncio.to_thread(
        search_product_knowledge, product, version, query, top_k, **kwargs)


if __name__ == "__main__":
    import sys

    _USAGE = """virtual-support-engineer scoped retrieval

Library use (blocking; in aiohttp code use asearch_product_knowledge):
  search_product_knowledge(product, version, query, top_k=8,
                           handle=KnowledgeHandle.from_http_app(ctx.http_app))
  -> [{source, uri, text, score, rank, title, item_id, version}], answers > faq > docs > codemap

CLI (no gateway or kiro_crew needed):
  python3 backend/retrieval.py --uris <product> <version>   print the four source URIs searched
"""
    argv = sys.argv[1:]
    if len(argv) == 3 and argv[0] == "--uris":
        for kind, uri in product_source_uris(argv[1], argv[2]).items():
            print(f"{kind:8s} {uri}")
    else:
        print(_USAGE)
