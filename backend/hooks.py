"""Lifecycle hooks for the Kiro Crew 'virtual-support-engineer' app.

``on_startup(ctx)`` keeps the app context (``get_app_ctx()``, for routes) and
starts ONE background loop that answers queued questions, oldest first, one at a
time. ``on_shutdown(ctx)`` cancels it.

Cost is the app's to bound (manifest-reference ``permissions.spawn``: the
platform does not rate-limit spawns per app), so the loop stops spawning once
``MAX_SPAWNS_PER_HOUR`` ``spawned`` events were recorded in the last hour.

Every DB call runs off the event loop (asyncio.to_thread) on a connection opened
and closed inside the worker thread.
"""

from __future__ import annotations

import asyncio
import datetime as _dt
import logging
from typing import Any

from .db import get_db, init_db

logger = logging.getLogger("kirocrew.app.virtual-support-engineer.hooks")

LOOP_INTERVAL_SECS = 30
MAX_SPAWNS_PER_HOUR = 20

# Statuses a question is left in when the gateway stopped mid-answer.
_INTERRUPTED_STATUSES = ("classified", "retrieved")

_CTX: Any = None
_TASK: asyncio.Task | None = None


def get_app_ctx() -> Any:
    """The AppContext captured at on_startup, or None before startup / after shutdown."""
    return _CTX


# ── DB helpers (worker thread only) ───────────────────────────────────────────

def _iso(ts: _dt.datetime) -> str:
    return ts.strftime("%Y-%m-%dT%H:%M:%SZ")  # same format answer.py stores


def _requeue_interrupted() -> int:
    """Put questions a previous gateway run left mid-answer back in the queue."""
    init_db()
    conn = get_db()
    try:
        marks = ", ".join("?" for _ in _INTERRUPTED_STATUSES)
        cur = conn.execute(
            f"UPDATE questions SET status = 'queued' WHERE status IN ({marks})",
            _INTERRUPTED_STATUSES)
        conn.commit()
        return cur.rowcount
    finally:
        conn.close()


def _spawns_last_hour() -> int:
    since = _iso(_dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(hours=1))
    conn = get_db()
    try:
        return conn.execute(
            "SELECT COUNT(*) FROM events WHERE kind = 'spawned' AND created_at >= ?",
            (since,)).fetchone()[0]
    finally:
        conn.close()


def _oldest_queued() -> int | None:
    conn = get_db()
    try:
        row = conn.execute(
            "SELECT id FROM questions WHERE status = 'queued' "
            "ORDER BY received_at ASC, id ASC LIMIT 1").fetchone()
        return row["id"] if row else None
    finally:
        conn.close()


def _golden_due() -> bool:
    from .golden import should_run_nightly

    conn = get_db()
    try:
        return should_run_nightly(conn, _dt.datetime.now())
    finally:
        conn.close()


def _configured_golden_packs() -> list:
    """Distinct packs named by channels (channels.pack_id) that resolve and have a golden set.

    Reads the channels table and the pack registry (settings, VSE_PACKS fallback). Returns
    a list of packs.Pack, de-duplicated by store_product. A channel with no pack_id, an
    unregistered pack, or a pack without a golden file is skipped (nightly golden is
    best-effort). Blocking: run in a thread.
    """
    from . import packs
    from .db import pack_locations

    conn = get_db()
    try:
        rows = conn.execute(
            "SELECT DISTINCT pack_id FROM channels WHERE pack_id IS NOT NULL AND pack_id != ''"
        ).fetchall()
        settings = pack_locations(conn)
    except Exception:
        return []
    finally:
        conn.close()
    out: list = []
    seen: set[str] = set()
    for row in rows:
        pack_id = row["pack_id"]
        try:
            pack = packs.resolve_pack(pack_id, settings=settings)
        except packs.PackError as exc:
            logger.warning("vse golden: cannot resolve pack %r: %s", pack_id, exc)
            continue
        if pack.golden_file is None or pack.store_product in seen:
            continue
        seen.add(pack.store_product)
        out.append(pack)
    return out


# ── the loop ──────────────────────────────────────────────────────────────────

async def _answer_loop(ctx: Any) -> None:
    from .answer import answer_question

    try:
        requeued = await asyncio.to_thread(_requeue_interrupted)
        if requeued:
            logger.info("vse answer loop: requeued %d interrupted question(s)", requeued)
    except Exception:
        logger.exception("vse answer loop: could not requeue interrupted questions")

    over_budget = False
    while True:
        await asyncio.sleep(LOOP_INTERVAL_SECS)
        try:
            spawned = await asyncio.to_thread(_spawns_last_hour)
            if spawned >= MAX_SPAWNS_PER_HOUR:
                if not over_budget:
                    logger.warning("vse answer loop: %d spawns in the last hour (max %d); pausing",
                                   spawned, MAX_SPAWNS_PER_HOUR)
                over_budget = True
                continue
            over_budget = False
            # Nightly golden set (local 02:00-04:59, at most once per 20 h).
            # Shadow only: run_golden never posts and writes no question rows. One run
            # per configured (pack, version); packs come from the channels + VSE_PACKS.
            if await asyncio.to_thread(_golden_due):
                # Nightly: re-ingest any pack whose store is empty or content changed
                # (cheap when nothing changed), then run the golden set over it.
                try:
                    from .pack_ingest import ingest_registered_packs

                    records = await ingest_registered_packs(ctx, force=False)
                    done = [r for r in records if "skipped_reason" not in r]
                    if done:
                        logger.info("vse answer loop: nightly re-ingested %d pack(s): %s",
                                    len(done), [r.get("store_product") for r in done])
                except Exception:
                    logger.exception("vse answer loop: nightly pack ingest failed")
                packs = await asyncio.to_thread(_configured_golden_packs)
                if not packs:
                    logger.info("vse answer loop: golden due but no pack with a golden set "
                                "is configured (set channel pack_id + VSE_PACKS); skipping")
                    continue
                from .golden import run_golden

                for pack in packs:
                    try:
                        summary = await run_golden(ctx, pack=pack)
                        logger.info("vse answer loop: golden run %s", summary)
                    except Exception:
                        logger.exception("vse answer loop: golden run failed for pack %s", pack.store_product)
                continue
            question_id = await asyncio.to_thread(_oldest_queued)
            if question_id is None:
                continue
            result = await answer_question(question_id, ctx=ctx)
            logger.info("vse answer loop: question %s -> %s%s", question_id, result.get("status"),
                        f" ({result['error']})" if result.get("error") else "")
        except asyncio.CancelledError:
            raise
        except Exception:  # one bad tick must not end the loop
            logger.exception("vse answer loop: tick failed")


async def on_startup(ctx: Any) -> None:
    """Keep ctx and start the answer loop. Returns at once (startup is time-bounded)."""
    global _CTX, _TASK
    _CTX = ctx
    if getattr(ctx, "http_app", None) is None:
        ctx.health.mark_degraded(
            "no gateway application (ctx.http_app): the manifest must declare "
            "backend.hooks.routes; retrieval falls back to a private knowledge store handle")
    if getattr(ctx, "spawn", None) is None:
        ctx.health.mark_degraded(
            "answer loop not started: no spawn capability (ctx.spawn); "
            "the manifest must declare permissions.spawn true")
        return
    # Auto-ingest registered packs whose store is empty or whose content changed, in
    # the background so startup stays time-bounded and the embedder can never stall it.
    asyncio.create_task(_startup_ingest(ctx), name="vse-startup-ingest")
    if _TASK is not None and not _TASK.done():
        return  # already running: never start a second loop
    _TASK = asyncio.create_task(_answer_loop(ctx), name="vse-answer-loop")


async def _startup_ingest(ctx: Any) -> None:
    """Ingest each registered pack whose store is empty or changed (not forced)."""
    try:
        from .pack_ingest import ingest_registered_packs

        records = await ingest_registered_packs(ctx, force=False)
        done = [r for r in records if "skipped_reason" not in r]
        if done:
            logger.info("vse startup ingest: %d pack(s) ingested: %s",
                        len(done), [r.get("store_product") for r in done])
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.exception("vse startup ingest: failed")


async def on_shutdown(ctx: Any) -> None:
    """Cancel the answer loop and drop the stored ctx."""
    global _CTX, _TASK
    task, _TASK = _TASK, None
    _CTX = None
    if task is None or task.done():
        return
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    except Exception:
        logger.exception("vse answer loop: error while stopping")
