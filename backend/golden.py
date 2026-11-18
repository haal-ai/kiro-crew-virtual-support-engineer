"""Golden-set runner for the Kiro Crew 'virtual-support-engineer' app.

A golden set is a reviewed JSON file of test questions for one product version,
kept at ``knowledge/golden/<product>-<version>.json``:

    {"product": "kirocrew", "version": "0.9.0",
     "items": [{"id": "g01", "question": "...", "expected_points": ["...", ...],
                "expect_escalation": false, "source": "..."}]}

``run_golden`` answers every question through ``answer.run_answer`` (retrieve +
spawn + parse, no DB writes), scores it with ``score_answer`` and stores ONE
``golden_runs`` row. It never posts to Teams and never writes ``questions`` or
``drafts`` rows: a golden run is shadow-only by construction.

Scoring (``score_answer``):

- a point is hit when its normalized text (lowercase, backticks removed, spaces
  collapsed) appears in the normalized answer, or, for a point longer than 6
  words, when at least 70% of its content words appear in the answer;
- an escalation item passes when the result asks for a human (``needs_human``);
- a normal item passes when it is not escalated, hits at least ceil(60%) of its
  points and carries at least one citation.
"""

from __future__ import annotations

import asyncio
import datetime as _dt
import importlib
import json
import time
import logging
import math
import re
import sqlite3
from pathlib import Path

from .db import get_db, init_db

log = logging.getLogger(__name__)

APP_ROOT = Path(__file__).resolve().parent.parent
# No hardcoded golden path any more: the golden set comes from a knowledge pack's
# manifest (packs.Pack.golden_file). load_golden/run_golden take the path or a Pack.

PASS_RATIO = 0.6            # share of points a normal answer must hit (rounded up)
FUZZY_AFTER_WORDS = 6       # a point with MORE words than this may match by content words
FUZZY_RATIO = 0.7           # share of its content words that must appear
MIN_POINTS, MAX_POINTS = 2, 4
ANSWER_CLIP = 2000          # answer characters kept per item in golden_runs.details
NIGHTLY_MIN_GAP = _dt.timedelta(hours=20)
NIGHTLY_HOURS = range(2, 5)  # local 02:00 to 04:59

# Words that carry no fact on their own. "not" and "no" are kept on purpose:
# they flip the meaning of a point.
_STOPWORDS = frozenset(
    "a an the and or but of to in on at for with by from as is are was were be been "
    "it its this that these those you your so then than if into via can will do does "
    "there their they them which who what when where how also only just".split()
)
_EDGE_PUNCT = ".,;:!?()[]{}\"'"


# ── scoring ───────────────────────────────────────────────────────────────────

def _normalize(text: str) -> str:
    """Lowercase, drop backticks, collapse whitespace."""
    return re.sub(r"\s+", " ", str(text or "").lower().replace("`", "")).strip()


def _words(normalized: str) -> list[str]:
    out = []
    for raw in normalized.split(" "):
        w = raw.strip(_EDGE_PUNCT)
        if w:
            out.append(w)
    return out


def _point_hit(point: str, answer_norm: str, answer_words: set[str]) -> bool:
    p = _normalize(point)
    if not p:
        return False
    if p in answer_norm:
        return True
    words = p.split(" ")
    if len(words) <= FUZZY_AFTER_WORDS:
        return False
    content = [w for w in _words(p) if w not in _STOPWORDS]
    if not content:
        return False
    found = sum(1 for w in content if w in answer_words)
    return found / len(content) >= FUZZY_RATIO


def _citations(value) -> list:
    """Citations as a list; accepts a list or the JSON text stored in drafts."""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return [value] if value.strip() else []
    if isinstance(value, (list, tuple)):
        return [c for c in value if c]
    return []


def score_answer(item: dict, result: dict | None) -> dict:
    """Score one ``run_answer`` result against one golden item.

    Returns ``{"passed", "points_hit", "points_total", "notes"}``.
    """
    result = result or {}
    points = [str(p) for p in (item.get("expected_points") or [])]
    answer_norm = _normalize(result.get("answer") or "")
    answer_words = set(_words(answer_norm))
    missed = [p for p in points if not _point_hit(p, answer_norm, answer_words)]
    hit = len(points) - len(missed)
    escalated = bool(result.get("needs_human"))
    notes: list[str] = []
    if result.get("ok") is False:
        notes.append("run not ok" + (f" ({result['error']})" if result.get("error") else ""))

    if item.get("expect_escalation"):
        passed = escalated
        notes.append("escalated as expected" if escalated else "expected escalation, got an answer")
    else:
        need = math.ceil(PASS_RATIO * len(points))
        has_citation = bool(_citations(result.get("citations")))
        passed = (not escalated) and hit >= need and has_citation
        if escalated:
            notes.append("escalated, expected an answer")
        if hit < need:
            notes.append(f"hit {hit}/{len(points)}, need {need}")
        if not has_citation:
            notes.append("no citation")
        if missed:
            notes.append("missed: " + " | ".join(missed))
    return {"passed": passed, "points_hit": hit, "points_total": len(points),
            "notes": "; ".join(notes)}


# ── golden file ───────────────────────────────────────────────────────────────

def load_golden(path: str | Path) -> dict:
    """Read and validate a golden-set file. Raises ValueError when it is malformed.

    ``path`` is required: it comes from a knowledge pack's manifest
    (``packs.Pack.golden_file``). There is no built-in default golden set any more.
    """
    if path is None:
        raise ValueError("load_golden needs a path: the golden set lives in a knowledge pack "
                         "(set the channel's pack_id and configure the pack location)")
    p = Path(path)
    data = json.loads(p.read_text(encoding="utf-8"))
    for key in ("product", "version"):
        if not isinstance(data.get(key), str) or not data[key].strip():
            raise ValueError(f"{p.name}: missing {key!r}")
    items = data.get("items")
    if not isinstance(items, list) or not items:
        raise ValueError(f"{p.name}: no items")
    seen: set[str] = set()
    for i, it in enumerate(items):
        iid = it.get("id")
        if not isinstance(iid, str) or not iid.strip():
            raise ValueError(f"{p.name}: item {i} has no id")
        if iid in seen:
            raise ValueError(f"{p.name}: duplicate id {iid!r}")
        seen.add(iid)
        if not isinstance(it.get("question"), str) or not it["question"].strip():
            raise ValueError(f"{p.name}: {iid} has no question")
        pts = it.get("expected_points")
        if (not isinstance(pts, list) or not MIN_POINTS <= len(pts) <= MAX_POINTS
                or not all(isinstance(x, str) and x.strip() for x in pts)):
            raise ValueError(f"{p.name}: {iid} needs {MIN_POINTS} to {MAX_POINTS} expected_points")
        if not isinstance(it.get("expect_escalation"), bool):
            raise ValueError(f"{p.name}: {iid} expect_escalation must be true or false")
    return data


# ── runner ────────────────────────────────────────────────────────────────────

def _now_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _run_answer_fn():
    # Lazy: answer.py imports the gateway-side spawn path, which tests and the
    # nightly check do not need.
    return importlib.import_module(f"{__package__}.answer").run_answer


def _scrub(ctx, text: str) -> str:
    """Redact through ctx.scrub.outbound when a ctx is available.

    Fail closed: when the scrubber raises, the text is withheld, not stored raw.
    """
    outbound = getattr(getattr(ctx, "scrub", None), "outbound", None)
    if not callable(outbound) or not text:
        return text
    try:
        res = outbound(text)
    except Exception:  # noqa: BLE001 - never store unscrubbed text
        return "[withheld: scrub failed]"
    return res if isinstance(res, str) else str(getattr(res, "text", "[withheld: scrub failed]"))


def _store_run(db_path, row: dict) -> int:
    init_db(db_path)
    conn = get_db(db_path)
    try:
        cur = conn.execute(
            "INSERT INTO golden_runs (product, version, started_at, finished_at, total, passed, score, details, model, summary)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (row["product"], row["version"], row["started_at"], row["finished_at"],
             row["total"], row["passed"], row["score"], json.dumps(row["details"]), row.get("model") or "",
             json.dumps(row.get("summary") or {})),
        )
        conn.commit()
        return cur.lastrowid
    finally:
        conn.close()


async def run_golden(ctx, path: str | Path | None = None, *, pack=None, db_path=None, model: str = "") -> dict:
    """Answer and score every golden item, one at a time, and store one golden_runs row.

    Pass a ``packs.Pack`` (``pack=``) to run that pack's golden set: its ``golden_file``
    is used when ``path`` is not given, and questions are answered against the pack's
    versioned store (``pack.store_product`` + ``pack.product_version``) so a 0.9.0 and a
    0.11.0 pack never read each other's knowledge. Without a pack, ``path`` is required
    and the golden file's own ``product``/``version`` are used (tests).

    Never posts and never writes questions or drafts rows. ``db_path`` is for tests.
    Returns ``{"run_id", "product", "version", "total", "passed", "score"}``.
    """
    if path is None:
        if pack is None or pack.golden_file is None:
            raise ValueError("run_golden needs a golden path or a pack with a golden set")
        path = pack.golden_file
    golden = await asyncio.to_thread(load_golden, path)
    run_answer = _run_answer_fn()
    # The golden file labels the run (product/version for display); retrieval is scoped
    # to the pack's versioned store key when a pack is given.
    product, version = golden["product"], golden["version"]
    answer_product = pack.store_product if pack is not None else product
    answer_version = pack.product_version if pack is not None else version
    started_at = _now_iso()
    details: list[dict] = []
    passed = 0
    for item in golden["items"]:
        try:
            t0 = time.monotonic()
            kwargs = {"model": model} if model else {}
            result = await run_answer(item["question"], answer_product, answer_version, ctx=ctx, **kwargs)
            elapsed_ms = int((time.monotonic() - t0) * 1000)
        except Exception as exc:  # noqa: BLE001 - one bad item must not end the run
            log.warning("golden %s: run_answer raised %s", item["id"], type(exc).__name__)
            result = {"ok": False, "error": type(exc).__name__}
            elapsed_ms = None
        if not isinstance(result, dict):
            result = {"ok": False, "error": "result is not a dict"}
        score = score_answer(item, result)
        passed += 1 if score["passed"] else 0
        details.append({
            "id": item["id"],
            "question": item["question"],
            "expect_escalation": item["expect_escalation"],
            **score,
            "ok": result.get("ok"),
            "needs_human": bool(result.get("needs_human")),
            "confidence": result.get("confidence"),
            "citations": _citations(result.get("citations")),
            "answer": _scrub(ctx, str(result.get("answer") or ""))[:ANSWER_CLIP],
            "ms": elapsed_ms,
            "answer_ms": result.get("answer_ms"),
            "verify": _verify_summary(result.get("verification")),
        })
    total = len(details)
    score = round(passed / total, 4) if total else 0.0
    run_id = await asyncio.to_thread(_store_run, db_path, {
        "product": product, "version": version, "started_at": started_at,
        "finished_at": _now_iso(), "total": total, "passed": passed,
        "score": score, "details": details, "model": model or "agent default",
        "summary": _run_summary(details),
    })
    log.info("golden run %s %s %s: %d/%d", run_id, product, version, passed, total)
    return {"run_id": run_id, "product": product, "version": version, "model": model or "agent default",
            "total": total, "passed": passed, "score": score}


def _verify_summary(v: dict | None) -> dict | None:
    if not v:
        return None
    return {"ok": v.get("ok"), "flag": v.get("flag"), "grounded": v.get("grounded"),
            "on_topic": v.get("on_topic"), "ms": v.get("ms")}


def _run_summary(details: list[dict]) -> dict:
    """Averages that make a cloud run and a local run comparable."""
    times = [d["ms"] for d in details if isinstance(d.get("ms"), int)]
    vs = [d["verify"] for d in details if d.get("verify") and d["verify"].get("ok")]
    grounded = [float(v.get("grounded") or 0) for v in vs]
    return {
        "avg_ms": int(sum(times) / len(times)) if times else None,
        "max_ms": max(times) if times else None,
        "verified": len(vs),
        "avg_grounded": round(sum(grounded) / len(grounded), 3) if grounded else None,
        "flag_ok": sum(1 for v in vs if v.get("flag") == "ok"),
        "flag_check": sum(1 for v in vs if v.get("flag") == "check"),
        "escalation_right": sum(1 for d in details if d.get("expect_escalation") and d.get("passed")),
        "escalation_total": sum(1 for d in details if d.get("expect_escalation")),
    }


# ── nightly trigger ───────────────────────────────────────────────────────────

def _parse_ts(value: str) -> _dt.datetime | None:
    try:
        ts = _dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return ts if ts.tzinfo else ts.replace(tzinfo=_dt.timezone.utc)


def should_run_nightly(conn: sqlite3.Connection, now: _dt.datetime) -> bool:
    """True inside the local 02:00-04:59 window when no golden run started in the last 20 h.

    A naive ``now`` is read as local time. golden_runs.started_at is UTC ISO text.
    """
    local = now if now.tzinfo is None else now.astimezone()
    if local.hour not in NIGHTLY_HOURS:
        return False
    try:
        row = conn.execute(
            "SELECT started_at FROM golden_runs WHERE started_at IS NOT NULL"
            " ORDER BY started_at DESC LIMIT 1"
        ).fetchone()
    except sqlite3.OperationalError:  # table not created yet
        row = None
    last = _parse_ts(row[0]) if row else None
    if last is None:
        return True
    return now.astimezone(_dt.timezone.utc) - last > NIGHTLY_MIN_GAP
