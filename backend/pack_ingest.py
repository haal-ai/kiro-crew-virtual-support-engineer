"""Load a knowledge pack's content into the store — the missing production caller.

The answer path only READS the store (``retrieval.asearch_product_knowledge``).
Something has to WRITE a registered pack's FAQ (and, when a worktree is pinned,
its docs/codemap) into that pack's versioned store, or VSE answers from nothing.
That is this module: it is the one production caller of
``ingest.ingest_faq_source`` / ``ingest_docs_source`` / ``ingest_codemap_source``.

Keyed by ``Pack.store_product`` (``pack_id`` + ``product_version``), so re-ingesting
one version replaces only that version's FAQ and never touches another version or
the approved-answer source. ``ingest_faq_source`` prunes stale slugs, so a re-run is
idempotent: same FAQ in, same documents out, no duplicates.

Change detection: the FAQ files (and, when ingested, the worktree commit) are hashed
into a ``content_hash`` stored per pack-version in the app ``settings`` table
(``db.pack_ingest``). Startup and the nightly hook re-ingest only when the store is
empty or the hash changed, so a quiet pack costs nothing.

Docs/codemap are OPT-IN: they are ingested only when the manifest pins an upstream
docs/code source AND a local worktree is configured for this pack-version in the
``versions`` table (keyed by ``store_product`` + ``product_version``). Nothing is
cloned and no worktree is invented — an unconfigured worktree is reported as
``docs: not configured`` and skipped.

Blocking file I/O (FAQ parse, worktree walk) and the embedding call inside ingest
run on worker threads; this module is called from the event loop with
``asyncio.to_thread`` where it touches the DB, and ingest itself already offloads.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

logger = logging.getLogger("kirocrew.app.virtual-support-engineer.pack_ingest")

# A whole-pack ingest must not hang the gateway forever if the embedder (Ollama)
# stalls: ingest's own network call carries a timeout, and the answer loop runs
# this in a background task, but cap the whole operation as a backstop too.
INGEST_TIMEOUT_SECS = 20 * 60


@dataclass
class PackIngestResult:
    """What one ``ingest_pack`` run did, for the status card and the API."""

    store_product: str
    pack_id: str
    product_version: str
    content_hash: str
    faq: int = 0
    docs: int = 0
    codemap: int = 0
    skipped: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    reingested: bool = True
    last_ingest_at: str = ""

    def as_record(self) -> dict:
        """The record stored in settings (db.set_pack_ingest) and echoed to the UI."""
        return {
            "store_product": self.store_product,
            "pack_id": self.pack_id,
            "product_version": self.product_version,
            "content_hash": self.content_hash,
            "counts": {"faq": self.faq, "docs": self.docs, "codemap": self.codemap},
            "skipped": self.skipped,
            "errors": self.errors,
            "last_ingest_at": self.last_ingest_at,
        }


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def pack_content_hash(pack: Any, *, worktree_commit: str | None = None) -> str:
    """A stable hash of what this pack-version would ingest: every FAQ file's bytes,
    plus the worktree commit when docs/codemap are in scope.

    Reads the FAQ files (blocking). Used to decide whether a re-ingest is needed;
    an unreadable FAQ file still contributes its path so a later fix changes the hash.
    """
    h = hashlib.sha256()
    h.update(f"v1\n{pack.pack_id}\n{pack.product_version}\n".encode())
    for p in pack.faq_files:
        h.update(f"faq:{Path(p).name}\n".encode())
        try:
            h.update(Path(p).read_bytes())
        except OSError as exc:
            h.update(f"<unreadable:{exc.errno}>".encode())
        h.update(b"\n")
    if worktree_commit:
        h.update(f"worktree:{worktree_commit}\n".encode())
    return h.hexdigest()


def _faq_entries(pack: Any) -> list[dict]:
    """Parse the pack's FAQ files. Raises on a duplicate slug across files."""
    try:
        from .faq_loader import load_faq_files
    except ImportError:  # run directly
        from faq_loader import load_faq_files  # type: ignore
    return load_faq_files(pack.faq_files)


async def ingest_pack(
    pack: Any,
    *,
    handle: Any = None,
    worktree_path: str | None = None,
    worktree_commit: str | None = None,
    scrub: Callable[[str], str] | None = None,
) -> PackIngestResult:
    """Ingest *pack*'s FAQ (always) and docs/codemap (only with a worktree) into the
    pack's versioned store (``pack.store_product``).

    *handle* is the knowledge store handle (``ingest.KnowledgeHandle``); None opens the
    standalone store. *worktree_path* enables docs/codemap ingest — pass it only when
    the manifest pins a docs source AND a local worktree is configured (see
    ``plan_docs_ingest``). Returns a :class:`PackIngestResult`; never raises for a
    per-source failure (the error is recorded and the other sources still run).
    """
    from . import ingest as _ingest

    store_product = pack.store_product
    result = PackIngestResult(
        store_product=store_product, pack_id=pack.pack_id,
        product_version=pack.product_version,
        content_hash=pack_content_hash(pack, worktree_commit=worktree_commit),
        last_ingest_at=_now_iso())

    # FAQ — always.
    try:
        entries = await asyncio.to_thread(_faq_entries, pack)
        report = await asyncio.wait_for(
            _ingest.ingest_faq_source(store_product, entries, handle=handle, scrub=scrub),
            timeout=INGEST_TIMEOUT_SECS)
        result.faq = int(report.get("written", 0)) + int(report.get("unchanged", 0))
    except asyncio.TimeoutError:
        result.errors.append(f"faq: timed out after {INGEST_TIMEOUT_SECS}s (embedder stalled?)")
    except Exception as exc:  # noqa: BLE001 — one bad source must not lose the others
        logger.warning("vse pack ingest: FAQ failed for %s: %s", store_product, exc)
        result.errors.append(f"faq: {type(exc).__name__}: {str(exc)[:200]}")

    # Docs + codemap — only when a worktree is configured for this pack-version.
    if not worktree_path:
        result.skipped.append("docs: not configured (no worktree pinned for this pack-version)")
        result.skipped.append("codemap: not configured (no worktree pinned for this pack-version)")
    else:
        for kind, fn in (("docs", _ingest.ingest_docs_source),
                         ("codemap", _ingest.ingest_codemap_source)):
            try:
                report = await asyncio.wait_for(
                    fn(store_product, pack.product_version, worktree_path,
                       handle=handle, commit=worktree_commit or None),
                    timeout=INGEST_TIMEOUT_SECS)
                count = int(report.get("written", 0)) + int(report.get("unchanged", 0))
                setattr(result, kind, count)
            except asyncio.TimeoutError:
                result.errors.append(f"{kind}: timed out after {INGEST_TIMEOUT_SECS}s")
            except Exception as exc:  # noqa: BLE001
                logger.warning("vse pack ingest: %s failed for %s: %s", kind, store_product, exc)
                result.errors.append(f"{kind}: {type(exc).__name__}: {str(exc)[:200]}")
    logger.info("vse pack ingest %s: %s", store_product, result.as_record()["counts"])
    return result


def plan_docs_ingest(conn: Any, pack: Any) -> tuple[str | None, str | None]:
    """Decide whether docs/codemap can be ingested for *pack*: return
    ``(worktree_path, commit)`` when the manifest pins a docs source AND a local
    worktree is configured in the ``versions`` table for this pack-version, else
    ``(None, None)``.

    The worktree is looked up by (``store_product``, ``product_version``) — the same
    key the answer path uses (``answer._worktree_for``) — so configuring a worktree in
    the versions table both enables docs ingest and lets the agent read the tree.
    Reads the DB (blocking): call in a worker thread. Never clones or invents a path.
    """
    manifest = getattr(pack, "manifest", None) or {}
    upstream = manifest.get("upstream") if isinstance(manifest.get("upstream"), dict) else {}
    if not (upstream.get("docs_repo") or upstream.get("pinned_ref")):
        return None, None  # the pack does not pin a docs/code source
    row = conn.execute(
        "SELECT worktree_path, commit_sha FROM versions WHERE product = ? AND version = ?",
        (pack.store_product, pack.product_version)).fetchone()
    if not row or not row["worktree_path"]:
        return None, None
    path = str(row["worktree_path"])
    if not Path(path).is_dir():
        return None, None  # configured but not present: skip rather than error out
    commit = (row["commit_sha"] if "commit_sha" in row.keys() else None) or upstream.get("pinned_ref")
    return path, (str(commit) if commit else None)


# ── orchestration (shared by the route, startup and the nightly hook) ──────────

def _handle_from_ctx(ctx: Any):
    """A knowledge store handle from the live gateway store, else the standalone store.

    Returns None when neither is reachable (ingest then opens its own standalone
    handle, which raises a clear error if kiro_crew / the DB are unavailable).
    """
    from . import ingest as _ingest

    http_app = getattr(ctx, "http_app", None)
    if http_app is not None:
        try:
            return _ingest.KnowledgeHandle.from_http_app(http_app)
        except RuntimeError as exc:
            logger.warning("vse pack ingest: live store unavailable (%s); using standalone", exc)
    return None


def _scrubber(ctx: Any) -> Callable[[str], str] | None:
    outbound = getattr(getattr(ctx, "scrub", None), "outbound", None)
    if outbound is None:
        return None
    return lambda text: outbound(text).text


def _resolve_registered_packs(conn: Any) -> list:
    """Every distinct pack registered in Settings, loaded. Blocking: run in a thread.

    De-duplicated by store_product. A pack whose location fails to load is skipped
    (the health route surfaces the error); this is best-effort auto-ingest.
    """
    from . import packs
    from .db import pack_locations

    settings = pack_locations(conn)
    out, seen = [], set()
    for pack_id in sorted(settings):
        try:
            pack = packs.resolve_pack(pack_id, settings=settings)
        except packs.PackError as exc:
            logger.warning("vse pack ingest: cannot resolve %r: %s", pack_id, exc)
            continue
        if pack.store_product in seen:
            continue
        seen.add(pack.store_product)
        out.append(pack)
    return out


def needs_reingest(conn: Any, pack: Any, *, worktree_commit: str | None = None,
                   handle: Any = None) -> tuple[bool, str]:
    """Should this pack-version be (re)ingested? Returns (needed, reason).

    True when: never ingested, the store is empty (nothing ever reached it), or the
    FAQ/worktree content hash changed since the last ingest. False ('up to date')
    otherwise. Reads the DB and the store (blocking): run in a worker thread.
    """
    from . import ingest as _ingest
    from .db import get_pack_ingest

    record = get_pack_ingest(conn, pack.store_product)
    if record is None:
        return True, "never ingested"
    if _ingest.store_passage_count(pack.store_product, pack.product_version, handle=handle) == 0:
        return True, "store empty"
    current = pack_content_hash(pack, worktree_commit=worktree_commit)
    if record.get("content_hash") != current:
        return True, "content changed"
    return False, "up to date"


async def ingest_registered_packs(ctx: Any, *, force: bool = False,
                                  only_store_product: str | None = None) -> list[dict]:
    """(Re)ingest the registered packs, recording each result in the settings table.

    ``force`` ingests every pack regardless of the change check (the Load-knowledge
    button and a changed pack). Without it, only packs that are new, empty or changed
    are ingested (startup / nightly). ``only_store_product`` limits the run to one
    pack-version. Returns one record per pack considered (``skipped_reason`` set for an
    up-to-date pack that was not re-ingested). Never raises; per-pack errors are in the
    record's ``errors``.
    """
    from .db import get_db

    def _load():
        conn = get_db()
        try:
            return _resolve_registered_packs(conn)
        finally:
            conn.close()

    packs_list = await asyncio.to_thread(_load)
    handle = _handle_from_ctx(ctx)
    scrub = _scrubber(ctx)
    out: list[dict] = []
    for pack in packs_list:
        if only_store_product and pack.store_product != only_store_product:
            continue

        def _plan(conn, _pack=pack):
            wt, commit = plan_docs_ingest(conn, _pack)
            needed, reason = (True, "forced") if force else needs_reingest(
                conn, _pack, worktree_commit=commit, handle=handle)
            return wt, commit, needed, reason

        worktree, commit, needed, reason = await asyncio.to_thread(_with_conn, _plan)
        if not needed:
            out.append({"store_product": pack.store_product, "pack_id": pack.pack_id,
                        "product_version": pack.product_version, "skipped_reason": reason})
            continue
        result = await ingest_pack(pack, handle=handle, worktree_path=worktree,
                                   worktree_commit=commit, scrub=scrub)
        record = result.as_record()
        await asyncio.to_thread(_store_record, pack.store_product, record)
        record["reingested_reason"] = reason
        out.append(record)
    return out


def _with_conn(fn):
    from .db import get_db

    conn = get_db()
    try:
        return fn(conn)
    finally:
        conn.close()


def _store_record(store_product: str, record: dict) -> None:
    from .db import get_db, set_pack_ingest

    conn = get_db()
    try:
        set_pack_ingest(conn, store_product, record)
        conn.commit()
    finally:
        conn.close()
