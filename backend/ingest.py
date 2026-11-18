"""Knowledge ingest for the Kiro Crew 'virtual-support-engineer' app.

Authoritative spec: artifact ``vse-as-a-kiro-crew-app-design`` section 4
("Knowledge model on Kiro Crew", 4.1 pinned versions, 4.2 starting knowledge).

Sources per product. The URI is the source identity; every version is its own
source, so dropping a version means deleting one source:

    vse://{product}/faq                 one document per FAQ entry, keyed by slug
    vse://{product}/answers             one document per approved answer, keyed by
                                        sha256(question)[:16] -- never by position
    vse://{product}/docs@{version}      docs/**/*.md + CHANGELOG.md + README,
                                        split at headings (<= 3000 chars)
    vse://{product}/codemap@{version}   module path + top-level classes/functions +
                                        docstring first lines, one doc per .py file

Every source holds many independently replaceable documents. Each document is
one ``content_hash`` group of items (the same unit Kiro Crew's own aggregate
sources use), and the source row's properties carry ``vse_index``:
``{doc_key: content_hash}``. An upsert replaces exactly that key's group, so one
approval can never overwrite another (VSE's bug: human answers shared one fixed
UNIQUE key and only the first one survived).

Kiro Crew internal API used (NOT an app SDK; pinned to 0.9.0 @296969bb0, cover
with a test and re-check on every Kiro Crew upgrade):

    kiro_crew/knowledge/ingestion.py:477   class IngestionPipeline
    kiro_crew/knowledge/ingestion.py:480   __init__(store, extractor, chunker, reader,
                                                    embedder=None, dedup_enabled=True)
    kiro_crew/knowledge/ingestion.py:1285  async ingest_text(text, title, source_type,
                                                    source_id, old_item_ids, on_duplicate)
    kiro_crew/knowledge/ingestion.py:560   _skip_as_duplicate (pre-ingest exact-hash gate)
    kiro_crew/knowledge/ingestion.py:721   _maybe_dedup (post-ingest sweep; the only
                                                    thing dedup_enabled turns off, line 730)
    kiro_crew/knowledge/extractor.py:58    class EntityExtractor(pool=None)
    kiro_crew/knowledge/chunker.py:23      class HeadingAwareChunker (800/200 tok, 50 cap)
    kiro_crew/knowledge/readers.py:89      class FileReader
    kiro_crew/knowledge/store.py:765       class KnowledgeStore(db_path)
    kiro_crew/knowledge/store.py:2512      add_source(name, source_type, uri, properties=)
    kiro_crew/knowledge/store.py:2525      get_source_by_uri(uri)
    kiro_crew/knowledge/store.py:1810      delete_items_batch(item_ids, owner_source_id=)
    kiro_crew/dashboard/state.py:7230      DashboardState.knowledge_store (live store)
    kiro_crew/dashboard/handlers/knowledge.py:3063  the gateway's own pipeline (dedup ON,
                                                    LLM extraction ON) -- deliberately unused

Discrepancies from the design doc's assumption
``IngestionPipeline(..., EntityExtractor(pool=None), dedup_enabled=False)``:

1. The constructor also REQUIRES ``store``, ``chunker`` and ``reader`` (and takes an
   optional ``embedder``); see ``_build_private_pipeline``.
2. ``dedup_enabled=False`` only disables the post-ingest sweep. The pre-ingest
   exact-hash gate (``_skip_as_duplicate``, called from ``ingest_text`` at
   ingestion.py:1369) still runs and REFUSES a write whose whole-text hash already
   exists in another source, attaching a location to that copy instead. Mitigation:
   every document is framed with its own source URI and key (``_frame``), so the
   hash is unique per product/version/key and the gate never matches across sources.
3. ``ingest_text`` takes no URI. A source with a chosen URI must be created first
   with ``store.add_source(uri=...)`` and passed as ``source_id``.
4. ``ingest_text(source_id=X, old_item_ids=None)`` REPLACES EVERY ITEM in source X.
   This module always passes a list (possibly empty) so only one key's group moves.
5. The gateway's own pipeline still runs cross-source dedup on OTHER ingests. Its
   tier-1 (exact hash) cannot match our framed text; tier-2 (fuzzy) needs a filename
   near-match AND cosine >= 0.95 (knowledge/dedup.py:477). Titles are prefixed with
   ``[product version kind]`` to keep the filename gate from matching. The manual
   ``knowledge_dedup`` tool can still collapse documents -- do not run it with
   ``apply=true`` on a library holding several products.
6. ``AppContext`` (apps/context.py:55) has no knowledge service. In-gateway, the live
   store and embedder are reached through ``ctx.http_app`` (granted only to apps
   declaring a ``backend.hooks.routes`` hook); out of process (a script cron) a
   private ``KnowledgeStore`` is opened on the same database file.
7. ``ingest_text`` always counts against ``knowledge.import_chunk_budget``
   (unbounded by default). A configured budget can raise ``ImportChunkBudgetError``
   mid-way through a large codemap; the index is persisted before it propagates.
"""

from __future__ import annotations

import ast
import asyncio
import hashlib
import json
import logging
import os
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable

logger = logging.getLogger("kirocrew.app.virtual-support-engineer.ingest")

KIROCREW_API_PIN = "0.9.0 @296969bb0"
SOURCE_TYPE = "vse"  # custom type: not watched by the folder watcher, not "persistent"
MAX_SECTION_CHARS = 3000  # ~650 tokens: one Kiro Crew chunk, far below the 50-chunk cap

_INDEX_PROP = "vse_index"
_INDEX_FLUSH_EVERY = 50
_MAX_FILE_BYTES = 2 * 1024 * 1024

_PRODUCT_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
_VERSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]{0,63}$")
_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,127}$")

_DOC_ROOT_FILES = ("README.md", "README.rst", "README.txt", "README", "CHANGELOG.md")
_SKIP_DIRS = frozenset({
    ".git", ".venv", "venv", "node_modules", "__pycache__", "build", "dist",
    ".tox", ".mypy_cache", ".pytest_cache", ".ruff_cache", "site-packages",
})
_TEST_DIRS = frozenset({"tests", "test", "testing"})


# --------------------------------------------------------------------------- URIs


def _check_product(product: str) -> str:
    if not isinstance(product, str) or not _PRODUCT_RE.match(product):
        raise ValueError(f"invalid product {product!r}: expected [a-z0-9-], max 64 chars")
    return product


def _check_version(version: str) -> str:
    if not isinstance(version, str) or not _VERSION_RE.match(version):
        raise ValueError(f"invalid version {version!r}: expected [A-Za-z0-9._+-], max 64 chars")
    return version


def faq_uri(product: str) -> str:
    return f"vse://{_check_product(product)}/faq"


def answers_uri(product: str) -> str:
    return f"vse://{_check_product(product)}/answers"


def docs_uri(product: str, version: str) -> str:
    return f"vse://{_check_product(product)}/docs@{_check_version(version)}"


def codemap_uri(product: str, version: str) -> str:
    return f"vse://{_check_product(product)}/codemap@{_check_version(version)}"


def product_source_uris(product: str, version: str) -> dict[str, str]:
    """The four source URIs of one product at one version, in retrieval priority order."""
    return {
        "answers": answers_uri(product),
        "faq": faq_uri(product),
        "docs": docs_uri(product, version),
        "codemap": codemap_uri(product, version),
    }


def store_passage_count(product: str, version: str, *,
                        handle: "KnowledgeHandle | None" = None,
                        kinds: Iterable[str] | None = None) -> int:
    """Number of ingested items across this product/version's sources (0 when none).

    ``kinds`` limits the count to some of answers/faq/docs/codemap (default: all four).
    Used to tell an EMPTY store (nothing ingested) from a populated one, and to decide
    whether a (pack, version) needs a first ingest. Blocking (SQLite): call off the
    event loop. Returns 0 when the Kiro Crew knowledge layer is unavailable.
    """
    try:
        handle = resolve_handle(handle)
        store = handle.store
    except (ImportError, FileNotFoundError, RuntimeError):
        return 0
    uris = product_source_uris(_check_product(product), _check_version(version))
    wanted = set(kinds) if kinds is not None else set(uris)
    total = 0
    for kind, uri in uris.items():
        if kind not in wanted:
            continue
        row = store.get_source_by_uri(uri)
        if not row or row.get("source_type") != SOURCE_TYPE:
            continue
        got = store.db.execute(
            "SELECT COUNT(*) FROM items WHERE source_id = ?", (row["id"],)).fetchone()
        total += int(got[0]) if got else 0
    return total


def answer_key(question: str) -> str:
    """Stable answers-source key: content-derived, never a file position or row id."""
    return hashlib.sha256(question.encode()).hexdigest()[:16]


# ----------------------------------------------------------------- store handle


@dataclass
class KnowledgeHandle:
    """The Kiro Crew knowledge store (+ embedder) this app writes to and reads from."""

    store: Any
    embedder: Any = None
    _pipeline: Any = field(default=None, repr=False)

    @classmethod
    def from_http_app(cls, http_app: Any) -> "KnowledgeHandle":
        """Live gateway store, from ``ctx.http_app`` inside an app route handler.

        Reuses the gateway's embedder so stored vectors share the embedding space
        that ``local_knowledge_search`` and the dashboard search query against.
        """
        if http_app is None:
            raise RuntimeError(
                "ctx.http_app is None: the app manifest must declare "
                "backend.hooks.routes to reach the knowledge store in-process")
        state = http_app.get("state")
        if state is None or not hasattr(state, "knowledge_store"):
            raise RuntimeError("gateway state exposes no knowledge_store")
        return cls(store=state.knowledge_store, embedder=http_app.get("knowledge_embedder"))

    @classmethod
    def standalone(cls, db_path: str | os.PathLike | None = None, *,
                   with_embedder: bool = True) -> "KnowledgeHandle":
        """Private store on the gateway's knowledge.db, for a process outside the gateway.

        Mirrors what the local_knowledge_search MCP server does
        (mcp_tools/knowledge.py:205 db path, mcp_core.py:546 store + embedder).
        Raises ImportError when kiro_crew is not importable from this interpreter.
        """
        from kiro_crew.config.paths import config_dir
        from kiro_crew.knowledge.store import KnowledgeStore

        base = Path(config_dir())
        db = Path(db_path) if db_path else base / "workspace" / "knowledge" / "knowledge.db"
        if not db.exists():
            # KnowledgeStore would silently create an empty library here.
            raise FileNotFoundError(f"knowledge database not found: {db}")
        store = KnowledgeStore(str(db))
        embedder = None
        if with_embedder:
            from kiro_crew.knowledge.embedder import create_embedder_from_config

            cfg_path = base / "config.json"
            try:
                cfg = json.loads(cfg_path.read_text()) if cfg_path.exists() else {}
            except (OSError, ValueError):
                cfg = {}
            embedder = create_embedder_from_config(cfg)
        return cls(store=store, embedder=embedder)

    def pipeline(self) -> Any:
        if self._pipeline is None:
            self._pipeline = _build_private_pipeline(self.store, self.embedder)
        return self._pipeline


_DEFAULT_HANDLE: KnowledgeHandle | None = None


def resolve_handle(handle: KnowledgeHandle | None) -> KnowledgeHandle:
    """The given handle, else one cached standalone handle for this process."""
    global _DEFAULT_HANDLE
    if handle is not None:
        return handle
    if _DEFAULT_HANDLE is None:
        _DEFAULT_HANDLE = KnowledgeHandle.standalone()
    return _DEFAULT_HANDLE


def _build_private_pipeline(store: Any, embedder: Any) -> Any:
    """IngestionPipeline with no LLM entity extraction and no cross-source dedup.

    DISCREPANCY (see module docstring, items 1-2): the real constructor at
    kiro_crew/knowledge/ingestion.py:480 is
    ``IngestionPipeline(store, extractor, chunker, reader, embedder=None,
    dedup_enabled=True)``; the design doc only named the extractor and the dedup
    flag. ``EntityExtractor(pool=None)`` returns an empty result without any LLM
    call (extractor.py:59 __init__, :77 extract_batch), so items get no entities and no
    summary. ``dedup_enabled=False`` turns off the post-ingest sweep only.
    """
    from kiro_crew.knowledge.chunker import HeadingAwareChunker
    from kiro_crew.knowledge.extractor import EntityExtractor
    from kiro_crew.knowledge.ingestion import IngestionPipeline
    from kiro_crew.knowledge.readers import FileReader

    return IngestionPipeline(
        store=store,
        extractor=EntityExtractor(pool=None),
        chunker=HeadingAwareChunker(),
        reader=FileReader(),
        embedder=embedder,
        dedup_enabled=False,
    )


# ------------------------------------------------------------- keyed upserts


@dataclass
class IngestReport:
    uri: str
    source_id: str
    documents: int = 0
    written: int = 0
    unchanged: int = 0
    pruned: int = 0
    refused_duplicate: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return asdict(self)


_URI_LOCKS: dict[str, asyncio.Lock] = {}


def _uri_lock(uri: str) -> asyncio.Lock:
    # In-process serialization per source; a second process writing the same URI
    # at the same time is not guarded (the app runs one writer per source).
    lock = _URI_LOCKS.get(uri)
    if lock is None:
        lock = _URI_LOCKS[uri] = asyncio.Lock()
    return lock


def _frame(uri: str, key: str, title: str, body: str) -> str:
    """Document text as stored. The URI + key line makes the content hash unique per
    source and key, which keeps Kiro Crew's pre-ingest exact-hash gate from treating
    one product's copy as a duplicate of another's (discrepancy 2)."""
    return f"Source: {uri} | {key}\n# {title}\n\n{body.strip()}\n"


def _item_title(product: str, kind: str, version: str, title: str) -> str:
    tag = f"{product} {version} {kind}" if version else f"{product} {kind}"
    return f"[{tag}] {title}"[:200]


def _props_dict(raw: Any) -> dict:
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return {}
    return raw if isinstance(raw, dict) else {}


def _ensure_source(store: Any, uri: str, name: str, props: dict) -> tuple[str, dict]:
    row = store.get_source_by_uri(uri)
    if row:
        if row.get("source_type") != SOURCE_TYPE:
            raise RuntimeError(
                f"{uri} exists with source_type {row.get('source_type')!r}; refusing to write")
        merged = {**_props_dict(row.get("properties")), **props}
        return row["id"], merged
    sid = store.add_source(name=name, source_type=SOURCE_TYPE, uri=uri, properties=props)
    return sid, dict(props)


def _group_ids(store: Any, source_id: str, hashes: Iterable[str | None]) -> list[str]:
    wanted = sorted({h for h in hashes if h})
    if not wanted:
        return []
    marks = ",".join("?" * len(wanted))
    rows = store.db.execute(
        f"SELECT id FROM items WHERE source_id = ? AND content_hash IN ({marks})",  # noqa: S608
        (source_id, *wanted)).fetchall()
    return [r["id"] for r in rows]


def _save_index(store: Any, source_id: str, props: dict, index: dict[str, str]) -> None:
    out = dict(props)
    out[_INDEX_PROP] = dict(index)
    out["vse_updated_at"] = datetime.now(timezone.utc).isoformat()
    store.update_source(source_id, properties=out)


async def _upsert_documents(
    handle: KnowledgeHandle | None,
    *,
    uri: str,
    name: str,
    kind: str,
    product: str,
    version: str,
    docs: dict[str, tuple[str, str]],
    prune: bool,
    extra_props: dict | None = None,
    skipped: list[str] | None = None,
) -> dict:
    """Upsert ``{key: (title, body)}`` into the source at *uri*, one hash group per key.

    ``prune=True`` removes keys no longer present (a full rebuild of the source).
    """
    handle = resolve_handle(handle)
    store = handle.store
    pipeline = handle.pipeline()
    async with _uri_lock(uri):
        base_props = {
            "vse_product": product, "vse_kind": kind, "vse_version": version,
            "vse_api_pin": KIROCREW_API_PIN, **(extra_props or {}),
        }
        sid, props = await asyncio.to_thread(_ensure_source, store, uri, name, base_props)
        index: dict[str, str] = dict(props.get(_INDEX_PROP) or {})
        report = IngestReport(uri=uri, source_id=sid, documents=len(docs),
                              skipped=list(skipped or []))
        dirty = 0
        try:
            for key, (title, body) in docs.items():
                text = _frame(uri, key, title, body)
                # Same hash ingest_text computes (ingestion.py:1335), so the index
                # names the exact item group the pipeline writes.
                new_hash = hashlib.sha256(text.encode()).hexdigest()
                prev_hash = index.get(key)
                if prev_hash == new_hash and await asyncio.to_thread(
                        _group_ids, store, sid, [new_hash]):
                    report.unchanged += 1
                    continue
                # Both hashes: a run interrupted after the write but before the index
                # flush left the new group under a stale index entry; replacing it
                # here keeps a re-run from writing a second copy.
                old_ids = await asyncio.to_thread(_group_ids, store, sid, [prev_hash, new_hash])
                await pipeline.ingest_text(
                    text,
                    _item_title(product, kind, version, title),
                    source_type=SOURCE_TYPE,
                    source_id=sid,
                    old_item_ids=old_ids,  # never None: None replaces the WHOLE source
                )
                if await asyncio.to_thread(_group_ids, store, sid, [new_hash]):
                    index[key] = new_hash
                    report.written += 1
                else:
                    # Refused by the exact-hash gate: identical text already lives in
                    # another source and this source only holds a location on it.
                    index.pop(key, None)
                    report.refused_duplicate.append(key)
                dirty += 1
                if dirty >= _INDEX_FLUSH_EVERY:
                    await asyncio.to_thread(_save_index, store, sid, props, index)
                    dirty = 0
            if prune:
                stale = [k for k in index if k not in docs]
                if stale:
                    ids = await asyncio.to_thread(
                        _group_ids, store, sid, [index[k] for k in stale])
                    if ids:
                        await asyncio.to_thread(store.delete_items_batch, ids,
                                                owner_source_id=sid)
                    for k in stale:
                        index.pop(k, None)
                    report.pruned = len(stale)
        finally:
            await asyncio.to_thread(_save_index, store, sid, props, index)
    logger.info("vse ingest %s: %s", uri, report.as_dict())
    return report.as_dict()


def _scrubbed(text: str, scrub: Callable[[str], str] | None) -> str:
    return scrub(text) if scrub else text


# ---------------------------------------------------------------------- FAQ


async def ingest_faq_source(
    product: str,
    faq_entries: list[dict],
    *,
    handle: KnowledgeHandle | None = None,
    prune: bool = True,
    scrub: Callable[[str], str] | None = None,
) -> dict:
    """Write ``vse://{product}/faq``: one document per entry, keyed by its slug.

    *faq_entries*: ``[{"slug", "question", "answer"}, ...]``. With ``prune=True`` the
    list is the whole FAQ and entries missing from it are removed. *scrub* is applied
    to question and answer text (pass ``lambda t: ctx.scrub.outbound(t).text``).
    """
    product = _check_product(product)
    docs: dict[str, tuple[str, str]] = {}
    for i, entry in enumerate(faq_entries):
        if not isinstance(entry, dict):
            raise TypeError(f"faq entry {i}: expected a dict, got {type(entry).__name__}")
        slug = str(entry.get("slug") or "").strip().lower()
        question = str(entry.get("question") or "").strip()
        answer = str(entry.get("answer") or "").strip()
        if not _SLUG_RE.match(slug):
            raise ValueError(f"faq entry {i}: invalid slug {slug!r}")
        if not question or not answer:
            raise ValueError(f"faq entry {i} ({slug}): question and answer are required")
        if slug in docs:
            raise ValueError(f"faq entry {i}: duplicate slug {slug!r}")
        question, answer = _scrubbed(question, scrub), _scrubbed(answer, scrub)
        docs[slug] = (question, f"Question: {question}\n\nAnswer:\n{answer}")
    if prune and not docs:
        raise ValueError("refusing to prune the whole FAQ with an empty entry list")
    return await _upsert_documents(
        handle, uri=faq_uri(product), name=f"VSE {product} FAQ", kind="faq",
        product=product, version="", docs=docs, prune=prune)


# ---------------------------------------------------------------- answers


async def write_answer(
    product: str,
    question: str,
    answer: str,
    version: str,
    citations: list[str | dict],
    approver: str,
    thread_url: str,
    *,
    handle: KnowledgeHandle | None = None,
    scrub: Callable[[str], str] | None = None,
    approved_at: str | None = None,
) -> dict:
    """Upsert one approved answer into ``vse://{product}/answers``.

    Keyed by ``sha256(question)[:16]`` over the question text exactly as given, so
    re-approving the same question replaces its answer and different questions never
    collide. Normalise the question (if wanted) before calling. The returned report
    carries ``key``.
    """
    product = _check_product(product)
    version = _check_version(version)
    if not question.strip() or not answer.strip():
        raise ValueError("question and answer are required")
    if thread_url and not thread_url.startswith("https://"):
        raise ValueError("thread_url must be an https:// link")
    key = answer_key(question)
    q, a = _scrubbed(question.strip(), scrub), _scrubbed(answer.strip(), scrub)
    cite_lines = []
    for c in citations or []:
        if isinstance(c, dict):
            label = str(c.get("title") or c.get("source") or "").strip()
            ref = str(c.get("uri") or c.get("url") or c.get("path") or "").strip()
            line = " — ".join(x for x in (label, ref) if x)
        else:
            line = str(c).strip()
        if line:
            cite_lines.append(f"- {_scrubbed(line, scrub)}")
    stamp = approved_at or datetime.now(timezone.utc).isoformat(timespec="seconds")
    body = (
        f"Question: {q}\n\nAnswer:\n{a}\n\n"
        f"Applies to: {product} {version}\n"
        f"Citations:\n{chr(10).join(cite_lines) if cite_lines else '- (none)'}\n"
        f"Approved by: {approver}\nApproved at: {stamp}\nThread: {thread_url or '(none)'}"
    )
    report = await _upsert_documents(
        handle, uri=answers_uri(product), name=f"VSE {product} approved answers",
        kind="answers", product=product, version="",
        docs={key: (q[:150], body)}, prune=False)
    report["key"] = key
    return report


# ------------------------------------------------------------------- docs


_HEADING_RE = re.compile(r"^(#{1,6})[ \t]+(.+?)[ \t]*#*[ \t]*$")
_FENCE_RE = re.compile(r"^[ \t]{0,3}(`{3,}|~{3,})")


def _pack(body: str, max_chars: int, cont_prefix: str) -> list[str]:
    """Greedy-pack an oversized section: paragraphs, then lines, then hard slices."""
    budget = max(100, max_chars - len(cont_prefix))
    pieces: list[tuple[str, str]] = []  # (text, joiner used before it)
    for para in re.split(r"\n[ \t]*\n", body):
        if not para.strip():
            continue
        if len(para) <= budget:
            pieces.append((para, "\n\n"))
            continue
        sep = "\n\n"
        for line in para.split("\n"):
            while len(line) > budget:
                pieces.append((line[:budget], sep))
                line, sep = line[budget:], "\n"
            if line:
                pieces.append((line, sep))
            sep = "\n"
    parts: list[str] = []
    buf = ""
    for text, sep in pieces:
        cand = text if not buf else f"{buf}{sep}{text}"
        if len(cand) <= budget:
            buf = cand
        else:
            parts.append(buf)
            buf = text
    if buf:
        parts.append(buf)
    return [p if i == 0 else cont_prefix + p for i, p in enumerate(parts)]


def _split_at_headings(text: str, max_chars: int = MAX_SECTION_CHARS) -> list[tuple[str, str]]:
    """Split Markdown at ATX headings into ``[(breadcrumb, section_text)]``.

    Headings inside fenced code blocks are ignored. A heading with no body of its own
    is carried into the next section. A section longer than *max_chars* is packed by
    paragraph, then line; continuation parts repeat the breadcrumb. Kiro Crew's
    chunker caps a file at 50 chunks silently (chunker.py:15), so this runs first.
    """
    if max_chars < 200:
        raise ValueError("max_chars must be >= 200")
    sections: list[tuple[str, list[str]]] = []
    stack: list[tuple[int, str]] = []
    head, lines = "", []
    fence_char, fence_len = "", 0
    for line in text.splitlines():
        m_fence = _FENCE_RE.match(line)
        if fence_char:
            stripped = line.strip()
            if stripped and set(stripped) == {fence_char} and len(stripped) >= fence_len:
                fence_char, fence_len = "", 0
            lines.append(line)
            continue
        if m_fence:
            fence_char, fence_len = m_fence.group(1)[0], len(m_fence.group(1))
            lines.append(line)
            continue
        m_head = _HEADING_RE.match(line)
        if m_head:
            if lines:
                sections.append((head, lines))
            level, title = len(m_head.group(1)), m_head.group(2).strip()
            while stack and stack[-1][0] >= level:
                stack.pop()
            stack.append((level, title))
            head, lines = " > ".join(t for _, t in stack), [line]
            continue
        lines.append(line)
    if lines:
        sections.append((head, lines))

    merged: list[tuple[str, list[str]]] = []
    carry: list[str] = []
    for sec_head, sec_lines in sections:
        has_heading = bool(sec_lines) and bool(_HEADING_RE.match(sec_lines[0]))
        own_body = sec_lines[1:] if has_heading else sec_lines
        if has_heading and not "".join(own_body).strip():
            carry.extend(sec_lines)
            continue
        merged.append((sec_head, carry + sec_lines))
        carry = []
    if carry:
        merged.append((sections[-1][0] if sections else "", carry))

    out: list[tuple[str, str]] = []
    for sec_head, sec_lines in merged:
        body = "\n".join(sec_lines).strip()
        if not body:
            continue
        if len(body) <= max_chars:
            out.append((sec_head, body))
        else:
            prefix = f"(continued) {sec_head}\n\n" if sec_head else ""
            out.extend((sec_head, part) for part in _pack(body, max_chars, prefix))
    return out


def _check_worktree(worktree_path: str | os.PathLike) -> Path:
    root = Path(worktree_path).expanduser().resolve()
    if not root.is_dir():
        raise NotADirectoryError(f"worktree not found: {root}")
    return root


def _read_text(path: Path) -> str | None:
    try:
        if path.stat().st_size > _MAX_FILE_BYTES:
            return None
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def _walk(root: Path, base: Path, suffix: str, *, skip_tests: bool) -> list[Path]:
    """Files under *base* ending in *suffix*; never follows symlinks out of the worktree."""
    found: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(base, followlinks=False):
        dirnames[:] = sorted(
            d for d in dirnames
            if d not in _SKIP_DIRS and not d.startswith(".")
            and not (skip_tests and d in _TEST_DIRS))
        for fn in sorted(filenames):
            if not fn.endswith(suffix):
                continue
            p = Path(dirpath) / fn
            if p.is_symlink() or not p.is_file():
                continue
            found.append(p)
    return found


def _slug(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return s[:60] or "top"


def build_docs_documents(worktree_path: str | os.PathLike,
                         max_chars: int = MAX_SECTION_CHARS) -> tuple[dict, list[str]]:
    """Pure-stdlib: ``({key: (title, body)}, skipped)`` for docs/**/*.md, CHANGELOG, README.

    Keys are ``{relpath}#{heading-slug}~{n}`` so editing one section does not shift
    the keys of the others.
    """
    root = _check_worktree(worktree_path)
    files = [root / n for n in _DOC_ROOT_FILES if (root / n).is_file() and not (root / n).is_symlink()]
    # User-facing packaged docs (getting-started, troubleshooting, apps, ...) are
    # what a support question actually needs; walked first so they rank earlier in
    # the merge-stable key order. Contributor/architecture docs under docs/ are
    # ingested too (RFCs and system-specs do answer "why" questions) but are not
    # user-facing: see docs/README.md's own rule that shipped docs live in
    # src/kiro_crew/docs/, not docs/.
    packaged = root / "src" / "kiro_crew" / "docs"
    if packaged.is_dir() and not packaged.is_symlink():
        files += _walk(root, packaged, ".md", skip_tests=False)
    if (root / "docs").is_dir() and not (root / "docs").is_symlink():
        files += _walk(root, root / "docs", ".md", skip_tests=False)
    docs: dict[str, tuple[str, str]] = {}
    skipped: list[str] = []
    for path in files:
        rel = path.relative_to(root).as_posix()
        text = _read_text(path)
        if text is None:
            skipped.append(f"{rel}: unreadable or larger than {_MAX_FILE_BYTES} bytes")
            continue
        seen: dict[str, int] = {}
        file_line = f"File: {rel}\n\n"
        for heading, chunk in _split_at_headings(text, max(200, max_chars - len(file_line))):
            slug = _slug(heading.split(" > ")[-1]) if heading else "top"
            n = seen.get(slug, 0)
            seen[slug] = n + 1
            title = f"{rel} — {heading}" if heading else rel
            docs[f"{rel}#{slug}~{n}"] = (title, file_line + chunk)
    return docs, skipped


async def ingest_docs_source(
    product: str,
    version: str,
    worktree_path: str | os.PathLike,
    *,
    handle: KnowledgeHandle | None = None,
    commit: str | None = None,
    max_chars: int = MAX_SECTION_CHARS,
) -> dict:
    """Rebuild ``vse://{product}/docs@{version}`` from the pinned worktree (prunes stale keys)."""
    uri = docs_uri(product, version)
    docs, skipped = await asyncio.to_thread(build_docs_documents, worktree_path, max_chars)
    if not docs:
        raise ValueError(f"no docs found under {worktree_path}; refusing to empty {uri}")
    return await _upsert_documents(
        handle, uri=uri, name=f"VSE {product} docs {version}", kind="docs",
        product=product, version=version, docs=docs, prune=True,
        extra_props={"vse_commit": commit or ""}, skipped=skipped)


# ---------------------------------------------------------------- codemap
#
# Python stdlib ``ast`` instead of the design doc's tree-sitter suggestion: it needs
# no native wheel or compiled grammar (the app backend runs inside the gateway
# process and scripts/install.sh installs a fixed dependency list), it is exact for
# Python, and ``ast.parse`` only parses -- nothing from the pinned worktree is ever
# imported or executed. Cost: TypeScript (~0.54 M lines in Kiro Crew) is NOT mapped;
# add a TS pass (tree-sitter or the ``code`` tool) if TS questions show up as gaps.


def _first_line(doc: str | None, limit: int = 160) -> str:
    if not doc:
        return ""
    for line in doc.strip().splitlines():
        if line.strip():
            return line.strip()[:limit]
    return ""


def _module_name(rel: str) -> str:
    parts = rel[:-3].split("/")
    if parts and parts[0] in ("src", "lib"):
        parts = parts[1:]
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts) or rel


def _is_test_file(name: str) -> bool:
    return name.startswith("test_") or name.endswith("_test.py") or name == "conftest.py"


def build_codemap_documents(
    worktree_path: str | os.PathLike,
    *,
    include_private: bool = False,
    include_tests: bool = False,
    max_chars: int = MAX_SECTION_CHARS,
) -> tuple[dict, list[str]]:
    """Pure-stdlib: ``({relpath[#pN]: (title, body)}, skipped)``, one doc per .py file.

    Each body: module name, path, module docstring first line, and the top-level
    classes and functions with their line and docstring first line. A module too
    long for one document is split into parts that each repeat the header.
    """
    root = _check_worktree(worktree_path)
    docs: dict[str, tuple[str, str]] = {}
    skipped: list[str] = []
    for path in _walk(root, root, ".py", skip_tests=not include_tests):
        rel = path.relative_to(root).as_posix()
        if not include_tests and _is_test_file(path.name):
            continue
        src = _read_text(path)
        if src is None:
            skipped.append(f"{rel}: unreadable or too large")
            continue
        try:
            tree = ast.parse(src, filename=rel)
        except (SyntaxError, ValueError) as exc:
            skipped.append(f"{rel}: parse error ({type(exc).__name__})")
            continue
        entries: list[str] = []
        for node in tree.body:
            if isinstance(node, ast.ClassDef):
                kind = "class"
            elif isinstance(node, ast.AsyncFunctionDef):
                kind = "async def"
            elif isinstance(node, ast.FunctionDef):
                kind = "def"
            else:
                continue
            if node.name.startswith("_") and not include_private:
                continue
            line = f"- {kind} `{node.name}` (line {node.lineno})"
            doc = _first_line(ast.get_docstring(node))
            entries.append(f"{line} — {doc}" if doc else line)
        mod_doc = _first_line(ast.get_docstring(tree), 300)
        if not entries and not mod_doc:
            continue  # nothing that could route a question here
        module = _module_name(rel)
        header = f"Module: {module}\nPath: {rel}\n"
        if mod_doc:
            header += f"Summary: {mod_doc}\n"
        header += "Symbols:\n"
        parts: list[list[str]] = [[]]
        size = len(header)
        for e in entries or ["- (no public top-level symbols)"]:
            if parts[-1] and size + len(e) + 1 > max_chars:
                parts.append([])
                size = len(header)
            parts[-1].append(e)
            size += len(e) + 1
        for n, chunk in enumerate(parts):
            key = rel if n == 0 else f"{rel}#p{n}"
            title = module if n == 0 else f"{module} (part {n + 1})"
            docs[key] = (title, header + "\n".join(chunk))
    return docs, skipped


async def ingest_codemap_source(
    product: str,
    version: str,
    worktree_path: str | os.PathLike,
    *,
    handle: KnowledgeHandle | None = None,
    commit: str | None = None,
    include_private: bool = False,
    include_tests: bool = False,
) -> dict:
    """Rebuild ``vse://{product}/codemap@{version}`` from the pinned worktree (prunes stale keys)."""
    uri = codemap_uri(product, version)
    docs, skipped = await asyncio.to_thread(
        lambda: build_codemap_documents(
            worktree_path, include_private=include_private, include_tests=include_tests))
    if not docs:
        raise ValueError(f"no Python modules found under {worktree_path}; refusing to empty {uri}")
    return await _upsert_documents(
        handle, uri=uri, name=f"VSE {product} codemap {version}", kind="codemap",
        product=product, version=version, docs=docs, prune=True,
        extra_props={"vse_commit": commit or ""}, skipped=skipped[:200])


if __name__ == "__main__":
    import sys

    _USAGE = f"""virtual-support-engineer knowledge ingest (Kiro Crew internal API pin {KIROCREW_API_PIN})

Library use (async; inside the gateway pass handle=KnowledgeHandle.from_http_app(ctx.http_app)):
  await ingest_faq_source(product, [{{"slug", "question", "answer"}}, ...])  -> vse://{{product}}/faq
  await write_answer(product, question, answer, version, citations, approver, thread_url)
                                                         -> vse://{{product}}/answers (key = sha256(question)[:16])
  await ingest_docs_source(product, version, worktree)   -> vse://{{product}}/docs@{{version}}
  await ingest_codemap_source(product, version, worktree)-> vse://{{product}}/codemap@{{version}}

CLI (read-only, no gateway or kiro_crew needed):
  python3 backend/ingest.py --dry-run <worktree>   count the docs/codemap documents a build would write
"""
    argv = sys.argv[1:]
    if len(argv) == 2 and argv[0] == "--dry-run":
        d_docs, d_skip = build_docs_documents(argv[1])
        c_docs, c_skip = build_codemap_documents(argv[1])
        print(f"docs:    {len(d_docs)} documents, {len(d_skip)} skipped, "
              f"largest {max((len(b) for _, b in d_docs.values()), default=0)} chars")
        print(f"codemap: {len(c_docs)} documents, {len(c_skip)} skipped, "
              f"largest {max((len(b) for _, b in c_docs.values()), default=0)} chars")
        for line in (d_skip + c_skip)[:10]:
            print(f"  skipped {line}")
    else:
        print(_USAGE)
