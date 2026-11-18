"""
backend/routes.py — Virtual Support Engineer app routes (in-process external-app style).

Contract (external apps): register_routes(ctx) returns list[AppRoute] with paths
RELATIVE to /api/apps/virtual-support-engineer; handlers take (request, ctx). See
the kirocrew-app-dev skill "In-Process Backend for External Apps".

State lives in the app's SQLite DB (backend/db.py):
  ~/.kiro/crew/apps/virtual-support-engineer/data/vse.db

Every DB call runs OFF the event loop (asyncio.to_thread) on a connection opened
and closed inside that worker thread, so a slow disk can never stall the gateway
and sqlite3's same-thread rule is respected.

Sibling modules owned by other workers (answer.py, hooks.py, sharepoint.py) are
imported lazily inside the handlers that need them, so this module loads and its
read routes keep working even when one of them is missing or broken.
"""

from __future__ import annotations

import asyncio
import datetime as _dt
import json
import logging
import re
import shutil
import sqlite3
import statistics
import threading
import time
from collections import Counter
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, unquote, urlsplit

from aiohttp import web

from kiro_crew.apps.route_registry import AppRoute  # type: ignore  # noqa: E402

from .db import get_db, init_db

APP_NAME = "virtual-support-engineer"

logger = logging.getLogger("kirocrew.app.virtual-support-engineer.routes")

# Posting modes, as enforced by the channels.mode CHECK constraint in db.py.
# "draft" is accepted as an alias for "shadow" (draft-only, never posts).
VALID_MODES = ("shadow", "review", "auto")
_MODE_ALIASES = {"draft": "shadow"}
_POSTING_MODES = ("review", "auto")

# Used when channels.disclosure is NULL (see db.py).
DEFAULT_DISCLOSURE = "Kiro Crew Support Engineer (AI assistant)"

# Writable channel columns (POST /channels, PATCH /channels/{id}). A body key is
# only ever looked up in this tuple; it is never used as a column name itself.
# "teams_link" is accepted too: it is parsed into team_id, thread_id and name.
_CHANNEL_FIELDS = ("team_id", "thread_id", "name", "product", "mode",
                   "supported_versions", "default_version", "model",
                   "disclosure", "sharepoint_url", "auto_threshold", "pack_id")
_CHANNEL_REQUIRED = ("team_id", "thread_id", "product")

# Channel settings limits.
TEAMS_HOST = "teams.microsoft.com"
SHAREPOINT_SUFFIX = ".sharepoint.com"
MAX_NAME_CHARS = 200
MAX_DISCLOSURE_CHARS = 200
MAX_URL_CHARS = 2000
MAX_ID_CHARS = 300
AUTO_THRESHOLD_MIN = 0.5
AUTO_THRESHOLD_MAX = 1.0
_GUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
_THREAD_RE = re.compile(r"^19:[^\s/@]+@thread\.(?:tacv2|skype)$")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_SPACE_RE = re.compile(r"\s")

# GET /models: the model list of the local kiro-cli, cached.
MODELS_ARGS = ("chat", "--list-models", "--format", "json")
MODELS_TIMEOUT_SECS = 20
MODELS_CACHE_SECS = 10 * 60

# A question in one of these states has already been decided.
_TERMINAL_STATUSES = ("approved", "rejected", "posted")

# POST /questions/{id}/retry puts a question back in the answer loop's queue
# only from one of these states.
_RETRYABLE_STATUSES = ("unparsed", "rejected", "review", "drafted", "escalated")

# Columns stored as JSON text, decoded on the way out.
_JSON_COLUMNS = ("supported_versions", "citations", "payload", "details", "attachments", "links", "draft_links",
                 "images", "image_context", "verification", "summary",
                 "draft_verification")

_QUESTIONS_DEFAULT_LIMIT = 200
_QUESTIONS_MAX_LIMIT = 1000

_CANDIDATE_STATUSES = ("open", "promoted", "dismissed")
_CANDIDATES_LIMIT = 200

# Stats: a question whose best retrieval hit scores below this had no strong
# knowledge match (fused RRF scores top out around 0.033), so it is a gap.
GAP_SCORE_THRESHOLD = 0.0155
_GAPS_LIMIT = 10
_STATS_DEFAULT_DAYS = 7
_STATS_MAX_DAYS = 365
_GOLDEN_LIMIT = 10


# ── helpers ───────────────────────────────────────────────────────────────────

def _require_user(request):
    return request.get("user") is not None


def _now_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _decode(row: sqlite3.Row | None) -> dict | None:
    """sqlite3.Row -> dict, with JSON-text columns parsed when they parse."""
    if row is None:
        return None
    out = dict(row)
    for col in _JSON_COLUMNS:
        val = out.get(col)
        if isinstance(val, str) and val:
            try:
                out[col] = json.loads(val)
            except ValueError:
                pass  # leave non-JSON text as stored
    return out


def _decode_all(rows) -> list[dict]:
    return [_decode(r) for r in rows]


def _normalize_mode(mode: Any) -> str:
    m = str(mode or "").strip().lower()
    return _MODE_ALIASES.get(m, m)


def _path_id(request) -> int | None:
    try:
        return int(request.match_info.get("id", ""))
    except (TypeError, ValueError):
        return None


async def _read_json(request) -> dict | None:
    """Request body as a dict; {} for an empty body, None for invalid JSON."""
    if not request.can_read_body:
        return {}
    try:
        body = await request.json()
    except (ValueError, UnicodeDecodeError):
        return None
    return body if isinstance(body, dict) else None


def _scrubber(ctx) -> Callable[[str], str] | None:
    """ctx.scrub.outbound as a str -> str callable, or None without a ctx."""
    outbound = getattr(getattr(ctx, "scrub", None), "outbound", None)
    if outbound is None:
        return None
    return lambda text: outbound(text).text


def _safe_error(ctx, text: Any) -> str:
    """An error string fit to store: scrubbed when possible, and short."""
    text = str(text or "unknown error")[:500]
    scrub = _scrubber(ctx)
    if scrub is not None:
        try:
            return scrub(text)
        except Exception:
            return "error text withheld (outbound scrub failed)"
    return text


_SCHEMA_READY = False
_SCHEMA_LOCK = threading.Lock()


def _ensure_schema() -> None:
    """Create tables on first use, so routes work before the poller ever ran."""
    global _SCHEMA_READY
    if _SCHEMA_READY:
        return
    with _SCHEMA_LOCK:
        if not _SCHEMA_READY:
            init_db()
            _SCHEMA_READY = True


def _with_db(fn: Callable[[sqlite3.Connection], tuple[dict, int]]) -> tuple[dict, int]:
    """Run fn(conn) in one transaction: commit on success, roll back on error."""
    _ensure_schema()
    conn = get_db()
    try:
        payload, status = fn(conn)
        if status < 400:
            conn.commit()
        else:
            conn.rollback()
        return payload, status
    except sqlite3.IntegrityError as e:
        conn.rollback()
        return {"ok": False, "error": f"constraint failed: {e}"}, 400
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


async def _db_run(fn: Callable[[sqlite3.Connection], tuple[dict, int]]) -> tuple[dict, int]:
    """_with_db off the event loop; an unexpected error becomes a 500 payload."""
    try:
        return await asyncio.to_thread(_with_db, fn)
    except Exception as e:
        return {"ok": False, "error": str(e)}, 500


async def _db_call(fn: Callable[[sqlite3.Connection], tuple[dict, int]]):
    payload, status = await _db_run(fn)
    return web.json_response(payload, status=status)


def _latest_draft(conn: sqlite3.Connection, question_id: int) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM drafts WHERE question_id = ? ORDER BY id DESC LIMIT 1",
        (question_id,),
    ).fetchone()


def _log_event(conn: sqlite3.Connection, question_id: int, kind: str, payload: dict) -> None:
    conn.execute(
        "INSERT INTO events (question_id, kind, payload, created_at) VALUES (?, ?, ?, ?)",
        (question_id, kind, json.dumps(payload), _now_iso()),
    )


def _as_citations(val: Any) -> list:
    """drafts.citations is JSON text; accept a list, JSON text or a bare string."""
    if isinstance(val, str):
        try:
            val = json.loads(val)
        except ValueError:
            val = [val] if val else []
    return val if isinstance(val, list) else []


def _as_links(val: Any) -> list[dict]:
    """drafts.links is JSON text: a list of {title, url}; [] otherwise."""
    if isinstance(val, str):
        try:
            val = json.loads(val)
        except ValueError:
            return []
    return [v for v in val if isinstance(v, dict) and v.get("url")] if isinstance(val, list) else []


def _as_attachments(val: Any) -> list[dict]:
    """drafts.attachments is JSON text: a list of {name, path | content}; [] otherwise."""
    if isinstance(val, str):
        try:
            val = json.loads(val) if val.strip() else []
        except ValueError:
            val = []
    return [a for a in val if isinstance(a, dict)] if isinstance(val, list) else []


def _app_ctx(ctx):
    """The ctx captured at on_startup (hooks.get_app_ctx), else the route's own ctx."""
    try:
        from .hooks import get_app_ctx

        return get_app_ctx() or ctx
    except Exception:
        return ctx


# ── channel settings (pure: parse and validate, no I/O) ───────────────────────

def _text(value: Any, field: str) -> str:
    """A body value as stripped text; '' for None. Lists, dicts and booleans are refused."""
    if value is None:
        return ""
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        raise ValueError(f"{field} must be text")
    return str(value).strip()


def _single_line(value: Any, field: str, limit: int) -> str | None:
    """Stripped one-line text of at most `limit` characters; None when empty."""
    text = _text(value, field)
    if not text:
        return None
    if _CONTROL_RE.search(text):
        raise ValueError(f"{field} must be a single line")
    if len(text) > limit:
        raise ValueError(f"{field} is {len(text)} characters; the maximum is {limit}")
    return text


def parse_teams_link(url: Any) -> dict:
    """The link Teams copies for a channel ("Get link to channel") ->
    {"team_id", "thread_id", "name"}. Raises ValueError saying what is wrong.

    Shape: https://teams.microsoft.com/l/channel/<thread id>/<name>?groupId=<team id>&...
    thread id and name are url-decoded path segments; team id is the groupId GUID.
    """
    if not isinstance(url, str) or not url.strip():
        raise ValueError("the Teams channel link is empty")
    text = url.strip()
    if len(text) > MAX_URL_CHARS:
        raise ValueError("the Teams channel link is too long")
    parts = urlsplit(text)
    if parts.scheme != "https" or (parts.hostname or "") != TEAMS_HOST:
        raise ValueError(f"not a Teams channel link: it must start with https://{TEAMS_HOST}/l/channel/")
    segments = parts.path.split("/")  # ['', 'l', 'channel', <thread id>, <name>]
    if len(segments) == 6 and segments[5] == "":
        segments = segments[:5]  # tolerate one trailing slash
    if len(segments) != 5 or segments[1] != "l" or segments[2] != "channel":
        raise ValueError("not a Teams channel link: expected /l/channel/<channel id>/<channel name>; "
                         "in Teams use 'Get link to channel' on the channel")
    thread_id = unquote(segments[3]).strip()
    if not _THREAD_RE.match(thread_id):
        raise ValueError("the link has no valid channel id: expected 19:...@thread.tacv2 or 19:...@thread.skype")
    name = _single_line(unquote(segments[4]), "channel name", MAX_NAME_CHARS)
    if not name:
        raise ValueError("the link has no channel name")
    group_ids = parse_qs(parts.query).get("groupId") or []
    team_id = group_ids[0].strip() if group_ids else ""
    if not team_id:
        raise ValueError("the link has no groupId (the team id); copy it again with 'Get link to channel'")
    if not _GUID_RE.match(team_id):
        raise ValueError("the link's groupId is not a team id (expected a GUID)")
    return {"team_id": team_id, "thread_id": thread_id, "name": name}


def validate_model(model: Any, known_ids) -> str | None:
    """'' -> None (agent default); otherwise one of `known_ids` (the GET /models ids)."""
    value = _single_line(model, "model", MAX_ID_CHARS)
    if value is None:
        return None
    if not known_ids:
        raise ValueError("cannot check the model: the model list is not available "
                         "(kiro-cli --list-models failed); leave it empty for the agent default")
    if value not in known_ids:
        raise ValueError(f"unknown model {value[:80]!r}: pick one from the model list, "
                         "or leave it empty for the agent default")
    return value


def validate_sharepoint_url(url: Any) -> str | None:
    """'' -> None (no uploads); otherwise an https URL on a <tenant>.sharepoint.com host."""
    text = _text(url, "sharepoint_url")
    if not text:
        return None
    if len(text) > MAX_URL_CHARS:
        raise ValueError("sharepoint_url is too long")
    if _SPACE_RE.search(text) or _CONTROL_RE.search(text):
        raise ValueError("sharepoint_url must be one URL with no spaces "
                         "(copy the folder link from the browser address bar)")
    parts = urlsplit(text)
    host = parts.hostname or ""
    try:
        port = parts.port
    except ValueError:
        port = -1
    if (parts.scheme != "https" or not host.endswith(SHAREPOINT_SUFFIX)
            or len(host) <= len(SHAREPOINT_SUFFIX) or port is not None
            or parts.username or parts.password):
        raise ValueError("sharepoint_url must be an https link to a SharePoint folder, "
                         "on a host ending in .sharepoint.com")
    return text


def validate_disclosure(text: Any) -> str | None:
    """'' -> None (the default sentence); otherwise one line of at most 200 characters."""
    return _single_line(text, "disclosure", MAX_DISCLOSURE_CHARS)


def validate_auto_threshold(value: Any) -> float | None:
    """'' or None -> None (0.8); otherwise a number from 0.5 to 1.0."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    message = f"auto_threshold must be a number from {AUTO_THRESHOLD_MIN} to {AUTO_THRESHOLD_MAX}"
    if isinstance(value, bool):
        raise ValueError(message)
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ValueError(message) from None
    if not AUTO_THRESHOLD_MIN <= number <= AUTO_THRESHOLD_MAX:  # NaN fails too
        raise ValueError(message)
    return number


def _clean_versions(value: Any) -> str | None:
    """supported_versions is TEXT: a list is stored as JSON, a string as-is; empty -> None."""
    if isinstance(value, (list, tuple)):
        items = [_text(v, "supported_versions") for v in value]
        items = [v for v in items if v]
        return json.dumps(items) if items else None
    return _single_line(value, "supported_versions", MAX_URL_CHARS)


def _clean_field(field: str, value: Any) -> Any:
    if field == "mode":
        return _normalize_mode(_text(value, "mode"))
    if field == "name":
        return _single_line(value, "name", MAX_NAME_CHARS)
    if field == "supported_versions":
        return _clean_versions(value)
    if field == "disclosure":
        return validate_disclosure(value)
    if field == "sharepoint_url":
        return validate_sharepoint_url(value)
    if field == "auto_threshold":
        return validate_auto_threshold(value)
    # team_id, thread_id, product, default_version, model (checked against the list later)
    return _single_line(value, field, MAX_ID_CHARS)


def clean_channel_fields(body: dict, *, creating: bool) -> dict:
    """The column -> value map for POST (creating) or PATCH /channels. Raises ValueError.

    Keys come from _CHANNEL_FIELDS only. A non-empty "teams_link" fills team_id,
    thread_id and, unless a name is given, name. An empty string stores NULL.
    The model is checked against the model list separately (validate_model).
    """
    values: dict[str, Any] = {}
    link = _text(body.get("teams_link"), "teams_link")
    if link:
        parsed = parse_teams_link(link)
        for key in ("team_id", "thread_id"):
            given = _text(body.get(key), key)
            if given and given != parsed[key]:
                raise ValueError(f"{key} does not match the Teams channel link; send one or the other")
        values.update(parsed)
    for field in _CHANNEL_FIELDS:
        if field not in body:
            continue
        if link and field in ("team_id", "thread_id"):
            continue
        cleaned = _clean_field(field, body[field])
        if link and field == "name" and cleaned is None:
            continue  # an empty name keeps the one from the link
        values[field] = cleaned

    if creating and not values.get("mode"):
        values["mode"] = "review"
    if "mode" in values and values["mode"] not in VALID_MODES:
        raise ValueError(f"mode must be one of {', '.join(VALID_MODES)} (or 'draft')")
    if creating:
        missing = [f for f in _CHANNEL_REQUIRED if not values.get(f)]
        if missing:
            hint = (" (paste the Teams channel link, or give team_id and thread_id)"
                    if {"team_id", "thread_id"} & set(missing) else "")
            raise ValueError(f"missing required fields: {', '.join(missing)}{hint}")
    else:
        for f in _CHANNEL_REQUIRED:
            if f in values and not values[f]:
                raise ValueError(f"{f} cannot be empty")
    return values


# ── models (GET /models) ──────────────────────────────────────────────────────

def parse_models_json(text: str) -> dict:
    """`kiro-cli chat --list-models --format json` output ->
    {"models": [{"id", "rate_multiplier"}], "default_model"}. Raises ValueError."""
    data = json.loads(text)
    rows = data.get("models") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        raise ValueError("no models list in the kiro-cli output")
    models = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        model_id = row.get("model_id") or row.get("id")
        if not isinstance(model_id, str) or not model_id.strip():
            continue
        rate = row.get("rate_multiplier")
        if isinstance(rate, bool) or not isinstance(rate, (int, float)):
            rate = None
        models.append({"id": model_id.strip(), "rate_multiplier": rate})
    if not models:
        raise ValueError("the kiro-cli model list is empty")
    default = data.get("default_model")
    return {"models": models, "default_model": default if isinstance(default, str) and default else None}


def _kiro_cli() -> str | None:
    """kiro-cli on PATH, else the default install location (the gateway PATH may lack it)."""
    found = shutil.which("kiro-cli")
    if found:
        return found
    fallback = Path.home() / ".local" / "bin" / "kiro-cli"
    return str(fallback) if fallback.is_file() else None


async def _run_list_models() -> dict:
    """Run kiro-cli (no shell) with a timeout; parse_models_json on its stdout. Raises."""
    exe = _kiro_cli()
    if exe is None:
        raise RuntimeError("kiro-cli not found")
    proc = await asyncio.create_subprocess_exec(
        exe, *MODELS_ARGS,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=MODELS_TIMEOUT_SECS)
    except asyncio.TimeoutError:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        await proc.wait()
        raise RuntimeError(f"kiro-cli --list-models timed out after {MODELS_TIMEOUT_SECS} s") from None
    if proc.returncode != 0:
        raise RuntimeError(f"kiro-cli --list-models exited with status {proc.returncode}")
    return parse_models_json((out or b"").decode("utf-8", "replace"))


# {"at": time.monotonic(), "models": [...], "default_model": ...} of the last good run.
_MODELS_CACHE: dict | None = None
# One kiro-cli run at a time: callers that arrive during a run wait and share it.
_MODELS_LOCK = asyncio.Lock()


async def load_models() -> dict:
    """{"models", "default_model"} from the cache (10 min) or kiro-cli. Never raises.

    On failure: the last cached list with "error" and "stale": true, or an empty
    list with "error".
    """
    global _MODELS_CACHE
    async with _MODELS_LOCK:
        cache = _MODELS_CACHE
        if cache and time.monotonic() - cache["at"] < MODELS_CACHE_SECS:
            return {"models": cache["models"], "default_model": cache["default_model"]}
        try:
            listing = await _run_list_models()
        except Exception as e:
            error = (str(e) or type(e).__name__)[:300]
            logger.warning("models: could not list the kiro-cli models: %s", error)
            if cache:
                return {"models": cache["models"], "default_model": cache["default_model"],
                        "error": error, "stale": True}
            return {"models": [], "default_model": None, "error": error}
        _MODELS_CACHE = {"at": time.monotonic(), **listing}
        return dict(listing)


async def get_models(request, ctx):
    """GET /models — the model ids the answer agent can use, with their cost multiplier."""
    listing = await load_models()
    return web.json_response({"ok": bool(listing["models"]), **listing})


# ── channels ──────────────────────────────────────────────────────────────────

async def list_channels(request, ctx):
    def _do(conn):
        rows = conn.execute("SELECT * FROM channels ORDER BY id").fetchall()
        return {"ok": True, "channels": _decode_all(rows)}, 200

    return await _db_call(_do)


async def _channel_values(body: dict, *, creating: bool) -> dict:
    """clean_channel_fields plus the model check, which needs the model list."""
    values = clean_channel_fields(body, creating=creating)
    if values.get("model"):
        listing = await load_models()
        values["model"] = validate_model(values["model"], {m["id"] for m in listing["models"]})
    if values.get("pack_id"):
        def _known():
            conn = get_db()
            try:
                from .db import pack_locations
                return set(pack_locations(conn))
            finally:
                conn.close()
        known = await asyncio.to_thread(_known)
        if values["pack_id"] not in known:
            listed = ", ".join(sorted(known)) or "(none registered)"
            raise ValueError(f"unknown pack_id {values['pack_id']!r}: register it in Settings "
                             f"(Knowledge packs) first. Registered packs: {listed}")
    return values


async def create_channel(request, ctx):
    """POST /channels  body: {teams_link | team_id + thread_id, product, name?, mode?,
    supported_versions?, default_version?, model?, disclosure?, sharepoint_url?, auto_threshold?}"""
    if not _require_user(request):
        return web.json_response({"error": "unauthorized"}, status=401)
    body = await _read_json(request)
    if body is None:
        return web.json_response({"ok": False, "error": "body must be a JSON object"}, status=400)
    try:
        values = await _channel_values(body, creating=True)
    except ValueError as e:
        return web.json_response({"ok": False, "error": str(e)}, status=400)
    values["created_at"] = _now_iso()

    def _do(conn):
        # Column names come from the _CHANNEL_FIELDS allowlist, never from the body.
        cols = ", ".join(values)
        marks = ", ".join("?" for _ in values)
        cur = conn.execute(f"INSERT INTO channels ({cols}) VALUES ({marks})", tuple(values.values()))
        row = conn.execute("SELECT * FROM channels WHERE id = ?", (cur.lastrowid,)).fetchone()
        return {"ok": True, "channel": _decode(row)}, 201

    return await _db_call(_do)


async def update_channel(request, ctx):
    """PATCH /channels/{id} — the same fields as POST /channels; omitted fields are kept."""
    if not _require_user(request):
        return web.json_response({"error": "unauthorized"}, status=401)
    channel_id = _path_id(request)
    if channel_id is None:
        return web.json_response({"ok": False, "error": "channel id must be an integer"}, status=400)
    body = await _read_json(request)
    if body is None:
        return web.json_response({"ok": False, "error": "body must be a JSON object"}, status=400)
    try:
        values = await _channel_values(body, creating=False)
    except ValueError as e:
        return web.json_response({"ok": False, "error": str(e)}, status=400)
    if not values:
        return web.json_response({"ok": False, "error": "nothing to update; writable fields: teams_link, "
                                                        f"{', '.join(_CHANNEL_FIELDS)}"}, status=400)

    def _do(conn):
        # Column names come from the _CHANNEL_FIELDS allowlist, never from the body.
        sets = ", ".join(f"{col} = ?" for col in values)
        cur = conn.execute(f"UPDATE channels SET {sets} WHERE id = ?", (*values.values(), channel_id))
        if cur.rowcount == 0:
            return {"ok": False, "error": f"unknown channel: {channel_id}"}, 404
        row = conn.execute("SELECT * FROM channels WHERE id = ?", (channel_id,)).fetchone()
        return {"ok": True, "channel": _decode(row)}, 200

    return await _db_call(_do)


async def _check_sharepoint(url: Any):
    """sharepoint.check_folder(url) off the event loop, as a JSON response."""
    try:
        url = validate_sharepoint_url(url)
    except ValueError as e:
        return web.json_response({"ok": False, "error": str(e)}, status=400)
    if not url:
        return web.json_response({"ok": False, "error": "no SharePoint folder URL to check"}, status=400)
    try:
        from .sharepoint import check_folder
    except Exception as e:
        return web.json_response(
            {"ok": False, "error": f"the SharePoint module is not available: {type(e).__name__}: {e}"},
            status=503)
    try:
        result = await asyncio.to_thread(check_folder, url)
    except Exception as e:  # check_folder never raises; guard anyway
        logger.exception("check-sharepoint: check_folder failed")
        result = {"ok": False, "error": f"check_folder failed: {type(e).__name__}"}
    if not isinstance(result, dict):
        result = {"ok": False, "error": "check_folder returned no result"}
    return web.json_response(result)


async def check_channel_sharepoint(request, ctx):
    """POST /channels/{id}/check-sharepoint  body: {sharepoint_url?}

    Resolves the channel's SharePoint folder. A sharepoint_url in the body is
    checked instead of the stored one, so an edit can be checked before saving.
    """
    if not _require_user(request):
        return web.json_response({"error": "unauthorized"}, status=401)
    channel_id = _path_id(request)
    if channel_id is None:
        return web.json_response({"ok": False, "error": "channel id must be an integer"}, status=400)
    body = await _read_json(request)
    if body is None:
        return web.json_response({"ok": False, "error": "body must be a JSON object"}, status=400)
    if "sharepoint_url" in body:
        return await _check_sharepoint(body["sharepoint_url"])

    def _read(conn):
        row = conn.execute("SELECT sharepoint_url FROM channels WHERE id = ?", (channel_id,)).fetchone()
        if row is None:
            return {"ok": False, "error": f"unknown channel: {channel_id}"}, 404
        return {"ok": True, "sharepoint_url": row["sharepoint_url"]}, 200

    found, status = await _db_run(_read)
    if status != 200:
        return web.json_response(found, status=status)
    if not found["sharepoint_url"]:
        return web.json_response({"ok": False, "error": "this channel has no SharePoint folder"}, status=400)
    return await _check_sharepoint(found["sharepoint_url"])


async def check_sharepoint_url(request, ctx):
    """POST /sharepoint/check  body: {sharepoint_url} — check a folder before the channel exists."""
    if not _require_user(request):
        return web.json_response({"error": "unauthorized"}, status=401)
    body = await _read_json(request)
    if body is None:
        return web.json_response({"ok": False, "error": "body must be a JSON object"}, status=400)
    return await _check_sharepoint(body.get("sharepoint_url"))


# ── questions ─────────────────────────────────────────────────────────────────

async def list_questions(request, ctx):
    """GET /questions?status=review&channel=3&limit=200 — newest first.

    Each row carries its latest draft (as `draft`: answer_text, citations,
    confidence, needs_human, version), its id and confidence flattened for the
    queue view, and the channel's mode.
    """
    status = (request.query.get("status") or "").strip()
    channel_raw = (request.query.get("channel") or "").strip()
    try:
        channel = int(channel_raw) if channel_raw else None
        limit = int(request.query.get("limit") or _QUESTIONS_DEFAULT_LIMIT)
    except ValueError:
        return web.json_response({"ok": False, "error": "channel and limit must be integers"}, status=400)
    limit = max(1, min(limit, _QUESTIONS_MAX_LIMIT))

    where, params = [], []
    if status:
        where.append("q.status = ?")
        params.append(status)
    if channel is not None:
        where.append("q.channel_id = ?")
        params.append(channel)
    clause = f"WHERE {' AND '.join(where)}" if where else ""

    def _do(conn):
        rows = conn.execute(
            f"""
            SELECT q.*,
                   c.mode AS channel_mode,
                   d.id AS latest_draft_id,
                   d.confidence AS latest_draft_confidence,
                   d.answer_text AS draft_answer_text,
                   d.citations AS draft_citations,
                   d.needs_human AS draft_needs_human,
                   d.version AS draft_version,
                   d.verification AS draft_verification,
                   d.links AS draft_links
              FROM questions q
              LEFT JOIN channels c ON c.id = q.channel_id
              LEFT JOIN drafts d ON d.id = (SELECT MAX(id) FROM drafts WHERE question_id = q.id)
              {clause}
             ORDER BY q.received_at DESC, q.id DESC
             LIMIT ?
            """,
            (*params, limit),
        ).fetchall()
        questions = []
        for row in rows:
            q = _decode(row)
            draft = None
            if q["latest_draft_id"] is not None:
                draft = {
                    "id": q["latest_draft_id"],
                    "answer_text": q["draft_answer_text"],
                    "citations": _as_citations(q["draft_citations"]),
                    "confidence": q["latest_draft_confidence"],
                    "needs_human": bool(q["draft_needs_human"]),
                    "version": q["draft_version"],
                    "links": _as_links(q.get("draft_links")),
                }
            for k in ("draft_answer_text", "draft_citations", "draft_needs_human", "draft_version", "draft_links"):
                q.pop(k, None)
            q["draft"] = draft
            questions.append(q)
        return {"ok": True, "questions": questions, "limit": limit}, 200

    return await _db_call(_do)


async def get_question(request, ctx):
    """GET /questions/{id} — the question plus its channel, drafts, reviews and events."""
    question_id = _path_id(request)
    if question_id is None:
        return web.json_response({"ok": False, "error": "question id must be an integer"}, status=400)

    def _do(conn):
        q = conn.execute("SELECT * FROM questions WHERE id = ?", (question_id,)).fetchone()
        if q is None:
            return {"ok": False, "error": f"unknown question: {question_id}"}, 404
        channel = conn.execute("SELECT * FROM channels WHERE id = ?", (q["channel_id"],)).fetchone()
        drafts = conn.execute(
            "SELECT * FROM drafts WHERE question_id = ? ORDER BY id DESC", (question_id,)
        ).fetchall()
        reviews = conn.execute(
            """SELECT r.* FROM reviews r JOIN drafts d ON d.id = r.draft_id
                WHERE d.question_id = ? ORDER BY r.id DESC""",
            (question_id,),
        ).fetchall()
        events = conn.execute(
            "SELECT * FROM events WHERE question_id = ? ORDER BY id", (question_id,)
        ).fetchall()
        return {
            "ok": True,
            "question": _decode(q),
            "channel": _decode(channel),
            "drafts": _decode_all(drafts),
            "reviews": _decode_all(reviews),
            "events": _decode_all(events),
        }, 200

    return await _db_call(_do)


# Question ids with a Teams post in flight in this process: a second approve
# click that lands while the first is still posting must not post twice.
_POSTING: set[int] = set()
_POSTING_LOCK = threading.Lock()


def _clean_uploads(uploads: Any, ctx) -> list[dict]:
    """post_answer's uploads as [{name, ok, web_url, error}], errors scrubbed."""
    out = []
    for u in uploads if isinstance(uploads, list) else []:
        if not isinstance(u, dict):
            continue
        web_url = u.get("web_url")
        out.append({
            "name": str(u.get("name") or ""),
            "ok": bool(u.get("ok")),
            "web_url": web_url if isinstance(web_url, str) else None,
            "error": _safe_error(ctx, u["error"]) if u.get("error") else None,
        })
    return out


async def _post_approved(question_id: int, channel: dict, question: dict,
                         final_text: str, attachments: list[dict], ctx,
                         links: list[dict] | None = None) -> dict:
    """Post an approved answer into its thread when the channel mode allows it.

    Goes through answer.post_answer, the one posting path: it uploads the draft's
    attachments to the channel's SharePoint folder (when it has one), adds their
    links and posts with the channel disclosure.

    Returns the response fields to merge: {"posting": "posted" | "failed" |
    "shadow" | "already_posted" | "in_progress", "uploads"?, ...}. Never raises.
    Idempotent: a question whose posted_message_id is set is never posted again.
    """
    mode = _normalize_mode(channel.get("mode"))
    if mode not in _POSTING_MODES:
        return {"posting": "shadow"}

    with _POSTING_LOCK:
        if question_id in _POSTING:
            return {"posting": "in_progress"}
        _POSTING.add(question_id)
    try:
        def _check(conn):
            row = conn.execute(
                "SELECT posted_message_id FROM questions WHERE id = ?", (question_id,)
            ).fetchone()
            return {"posted_message_id": row["posted_message_id"] if row else None}, 200

        state, status = await _db_run(_check)
        if status == 200 and state.get("posted_message_id"):
            return {"posting": "already_posted", "posted_message_id": state["posted_message_id"]}

        error = None
        result: dict = {}
        if not question.get("teams_message_id"):
            error = "question has no Teams message id to reply under"
        else:
            text = final_text
            scrub = _scrubber(ctx)
            try:
                if scrub is not None:
                    text = scrub(final_text)
            except Exception:
                # Fail closed: an answer that could not be scrubbed is not published.
                error = "outbound scrub failed; answer not posted"
            if error is None:
                try:
                    from .answer import post_answer
                except Exception as e:
                    logger.exception("approve: answer.post_answer unavailable for question_id=%s", question_id)
                    result = {"ok": False, "error": f"answer.post_answer unavailable: {type(e).__name__}"}
                else:
                    try:
                        result = await post_answer(channel, question, text, attachments, ctx=_app_ctx(ctx),
                                                   links=links)
                    except Exception as e:  # post_answer never raises; guard anyway
                        logger.exception("approve: post_answer failed for question_id=%s", question_id)
                        result = {"ok": False, "error": f"post_answer failed: {type(e).__name__}"}
                if not isinstance(result, dict):
                    result = {"ok": False, "error": "post_answer returned no result"}
                if not result.get("ok"):
                    error = result.get("error") or "post_answer reported failure"
        uploads = _clean_uploads(result.get("uploads"), ctx)

        if error is None:
            message_id = result.get("message_id")
            posted_payload: dict = {"message_id": message_id}
            if uploads:
                posted_payload["uploads"] = [{"name": u["name"], "ok": u["ok"]} for u in uploads]

            def _mark_posted(conn):
                conn.execute(
                    "UPDATE questions SET status = 'posted', posted_at = ?, posted_message_id = ? WHERE id = ?",
                    (_now_iso(), message_id, question_id),
                )
                _log_event(conn, question_id, "posted", posted_payload)
                return {}, 200

            _, status = await _db_run(_mark_posted)
            if status != 200:
                # Teams has the reply but we could not record it; say so loudly,
                # since a retry would post it a second time.
                logger.error("approve: posted question_id=%s but could not record it", question_id)
                return {"posting": "posted", "posted_message_id": message_id, "posting_recorded": False,
                        "uploads": uploads}
            return {"posting": "posted", "posted_message_id": message_id, "uploads": uploads}

        safe = _safe_error(ctx, error)

        def _mark_failed(conn):
            _log_event(conn, question_id, "post_failed", {"error": safe})
            return {}, 200

        await _db_run(_mark_failed)
        return {"posting": "failed", "posting_error": safe, "uploads": uploads}
    finally:
        with _POSTING_LOCK:
            _POSTING.discard(question_id)


class _SkipKnowledge(Exception):
    """Internal: this approval is not written to the approved-answer knowledge."""


async def approve_question(request, ctx):
    """POST /questions/{id}/approve  body: {edited_text?, reviewer?, draft_id?}

    Approves the latest draft (or draft_id). Supplying edited_text that differs
    from the draft records the review as 'edited'. Then writes the answer to the
    product's knowledge and, in review or auto mode, posts it into the thread.

    Calling it again on a question that is approved but not posted yet (a failed
    post or knowledge write) records no new review: it re-runs those two
    idempotent steps with the text already approved.

    Posting goes through answer.post_answer with the approved draft's attachments;
    the response carries its "uploads" ([{name, ok, web_url, error}]).
    """
    if not _require_user(request):
        return web.json_response({"error": "unauthorized"}, status=401)
    question_id = _path_id(request)
    if question_id is None:
        return web.json_response({"ok": False, "error": "question id must be an integer"}, status=400)
    body = await _read_json(request)
    if body is None:
        return web.json_response({"ok": False, "error": "body must be a JSON object"}, status=400)
    edited_text = body.get("edited_text")
    reviewer = str(body.get("reviewer") or "dashboard")
    draft_id = body.get("draft_id")
    # Filled by _do for the steps after commit; kept out of the response body.
    post_info: dict = {}

    def _do(conn):
        q = conn.execute("SELECT * FROM questions WHERE id = ?", (question_id,)).fetchone()
        if q is None:
            return {"ok": False, "error": f"unknown question: {question_id}"}, 404
        channel = conn.execute("SELECT * FROM channels WHERE id = ?", (q["channel_id"],)).fetchone()
        post_info["channel"] = dict(channel) if channel else {}
        post_info["question"] = dict(q)

        if q["status"] == "approved" and not q["posted_message_id"]:
            prior = conn.execute(
                """SELECT r.id AS review_id, r.verdict, r.edited_text, r.reviewer,
                          d.id AS draft_id, d.answer_text, d.citations, d.version,
                          d.attachments, d.links
                     FROM reviews r JOIN drafts d ON d.id = r.draft_id
                    WHERE d.question_id = ? AND r.verdict IN ('approved', 'edited')
                    ORDER BY r.id DESC LIMIT 1""",
                (question_id,),
            ).fetchone()
            if prior is None:
                return {"ok": False, "error": "question already approved"}, 409
            post_info["approver"] = prior["reviewer"] or reviewer
            post_info["attachments"] = _as_attachments(prior["attachments"])
            post_info["links"] = _as_links(prior["links"])
            return {
                "ok": True,
                "question_id": question_id,
                "status": "approved",
                "resumed": True,
                "draft_id": prior["draft_id"],
                "review_id": prior["review_id"],
                "verdict": prior["verdict"],
                "final_text": prior["edited_text"] or prior["answer_text"],
                "question_text": q["text"],
                "product": q["product"],
                "version": prior["version"] or q["version"],
                "citations": prior["citations"],
            }, 200

        if draft_id is not None:
            draft = conn.execute(
                "SELECT * FROM drafts WHERE id = ? AND question_id = ?", (draft_id, question_id)
            ).fetchone()
        else:
            draft = _latest_draft(conn, question_id)
        if draft is None:
            return {"ok": False, "error": "no draft to approve for this question"}, 409

        # Check-and-set in one statement, so two reviewers cannot both decide it.
        marks = ", ".join("?" for _ in _TERMINAL_STATUSES)
        cur = conn.execute(
            f"UPDATE questions SET status = 'approved' WHERE id = ? AND status NOT IN ({marks})",
            (question_id, *_TERMINAL_STATUSES),
        )
        if cur.rowcount == 0:
            return {"ok": False, "error": f"question already {q['status']}"}, 409

        edited = bool(edited_text) and edited_text != draft["answer_text"]
        verdict = "edited" if edited else "approved"
        final_text = edited_text if edited else draft["answer_text"]
        rcur = conn.execute(
            "INSERT INTO reviews (draft_id, verdict, edited_text, reviewer, created_at) VALUES (?, ?, ?, ?, ?)",
            (draft["id"], verdict, edited_text if edited else None, reviewer, _now_iso()),
        )
        _log_event(conn, question_id, "review_approved",
                   {"draft_id": draft["id"], "review_id": rcur.lastrowid, "verdict": verdict, "reviewer": reviewer})
        post_info["approver"] = reviewer
        post_info["attachments"] = _as_attachments(draft["attachments"])
        post_info["links"] = _as_links(draft["links"])

        return {
            "ok": True,
            "question_id": question_id,
            "status": "approved",
            "draft_id": draft["id"],
            "review_id": rcur.lastrowid,
            "verdict": verdict,
            "final_text": final_text,
            "question_text": q["text"],
            "product": q["product"],
            "version": draft["version"] or q["version"],
            "citations": draft["citations"],
        }, 200

    payload, status = await _db_run(_do)
    if status != 200 or not payload.get("ok"):
        return web.json_response(payload, status=status)

    # Promote the approved answer into the product's knowledge AFTER the
    # transaction above has committed, so a knowledge-write failure never
    # rolls back the already-recorded review decision. ingest.write_answer
    # is idempotent per question (keyed by sha256(question)[:16]), so a
    # retry after a failure here is safe to redo from the dashboard.
    try:
        from .ingest import write_answer

        if post_info.get("question", {}).get("parent_question_id"):
            # A follow-up reply ("too technical", "and what about...") is not a
            # stand-alone question: keep it out of the approved-answer knowledge.
            raise _SkipKnowledge()
        await write_answer(
            product=payload["product"],
            question=payload["question_text"],
            answer=payload["final_text"],
            version=payload.get("version") or "unknown",
            citations=_as_citations(payload.get("citations")),
            approver=post_info.get("approver") or reviewer,
            thread_url="",
            scrub=_scrubber(ctx),
        )
    except _SkipKnowledge:
        payload["knowledge_write"] = "skipped: follow-up"
    except Exception:
        # Review decision is already durable in SQLite; the knowledge write
        # can be retried by approving again. Log and surface a soft warning
        # rather than failing an approval that already succeeded.
        logger.exception("approve_question: write_answer failed for question_id=%s", question_id)
        payload["knowledge_write"] = "failed"

    # Post last: the approval and the knowledge write stand whatever Teams does.
    posting = await _post_approved(
        question_id, post_info.get("channel") or {}, post_info.get("question") or {},
        payload["final_text"] or "", post_info.get("attachments") or [], ctx,
        links=post_info.get("links") or [])
    payload.update(posting)
    if posting.get("posting") == "posted":
        payload["status"] = "posted"
    return web.json_response(payload, status=200)


async def reject_question(request, ctx):
    """POST /questions/{id}/reject  body: {reason?, reviewer?, close?}

    Rejecting a DRAFT keeps the QUESTION open: it moves to 'escalated' (needs a
    human answer) and stays in the review queue, where it can be redrafted,
    amended, answered by hand or acknowledged. Only ``close: true`` ends the
    question (status 'rejected', shown as closed): spam, duplicate, answered
    elsewhere. A closed question can be reopened.
    """
    if not _require_user(request):
        return web.json_response({"error": "unauthorized"}, status=401)
    question_id = _path_id(request)
    if question_id is None:
        return web.json_response({"ok": False, "error": "question id must be an integer"}, status=400)
    body = await _read_json(request)
    if body is None:
        return web.json_response({"ok": False, "error": "body must be a JSON object"}, status=400)
    reason = str(body.get("reason") or "")[:500]
    reviewer = str(body.get("reviewer") or "dashboard")
    close = bool(body.get("close"))
    new_status = "rejected" if close else "escalated"

    def _do(conn):
        q = conn.execute("SELECT * FROM questions WHERE id = ?", (question_id,)).fetchone()
        if q is None:
            return {"ok": False, "error": f"unknown question: {question_id}"}, 404
        if not close and q["status"] in ("queued", "classified", "retrieved"):
            return {"ok": False, "error": "the question is being answered; wait for the draft"}, 409
        marks = ", ".join("?" for _ in _TERMINAL_STATUSES)
        cur = conn.execute(
            f"UPDATE questions SET status = ? WHERE id = ? AND status NOT IN ({marks})",
            (new_status, question_id, *_TERMINAL_STATUSES),
        )
        if cur.rowcount == 0:
            return {"ok": False, "error": f"question already {q['status']}"}, 409

        draft = _latest_draft(conn, question_id)
        review_id = None
        already_rejected = draft is not None and conn.execute(
            "SELECT 1 FROM reviews WHERE draft_id = ? AND verdict = 'rejected'", (draft["id"],)).fetchone()
        if draft is not None and not already_rejected:
            rcur = conn.execute(
                "INSERT INTO reviews (draft_id, verdict, edited_text, reviewer, created_at) VALUES (?, 'rejected', NULL, ?, ?)",
                (draft["id"], reviewer, _now_iso()),
            )
            review_id = rcur.lastrowid
        _log_event(conn, question_id, "closed" if close else "review_rejected",
                   {"draft_id": draft["id"] if draft else None, "review_id": review_id,
                    "reviewer": reviewer, "reason": reason, "question_open": not close})
        return {"ok": True, "question_id": question_id, "status": new_status, "review_id": review_id,
                "closed": close}, 200

    return await _db_call(_do)


async def reopen_question(request, ctx):
    """POST /questions/{id}/reopen — bring a closed question back to the queue (as 'escalated')."""
    if not _require_user(request):
        return web.json_response({"error": "unauthorized"}, status=401)
    question_id = _path_id(request)
    if question_id is None:
        return web.json_response({"ok": False, "error": "question id must be an integer"}, status=400)

    def _do(conn):
        cur = conn.execute("UPDATE questions SET status = 'escalated' WHERE id = ? AND status = 'rejected'",
                           (question_id,))
        if cur.rowcount == 0:
            return {"ok": False, "error": "only a closed question can be reopened"}, 409
        _log_event(conn, question_id, "reopened", {})
        return {"ok": True, "question_id": question_id, "status": "escalated"}, 200

    return await _db_call(_do)


async def retry_question(request, ctx):
    """POST /questions/{id}/retry — put an unparsed, rejected or review question
    back to 'queued' so the answer loop answers it again."""
    if not _require_user(request):
        return web.json_response({"error": "unauthorized"}, status=401)
    question_id = _path_id(request)
    if question_id is None:
        return web.json_response({"ok": False, "error": "question id must be an integer"}, status=400)

    def _do(conn):
        q = conn.execute("SELECT * FROM questions WHERE id = ?", (question_id,)).fetchone()
        if q is None:
            return {"ok": False, "error": f"unknown question: {question_id}"}, 404
        marks = ", ".join("?" for _ in _RETRYABLE_STATUSES)
        cur = conn.execute(
            f"UPDATE questions SET status = 'queued' WHERE id = ? AND status IN ({marks})",
            (question_id, *_RETRYABLE_STATUSES),
        )
        if cur.rowcount == 0:
            return {"ok": False, "error": f"cannot retry a question that is {q['status']}; "
                                          f"only {', '.join(_RETRYABLE_STATUSES)} can be retried"}, 409
        _log_event(conn, question_id, "requeued", {"from_status": q["status"]})
        return {"ok": True, "question_id": question_id, "status": "queued",
                "previous_status": q["status"]}, 200

    return await _db_call(_do)


async def improve_wording_route(request, ctx):
    """POST /wording {text}: copy edit a field without saving or publishing it."""
    if not _require_user(request):
        return web.json_response({"ok": False, "error": "unauthorized"}, status=401)
    from .wording import MAX_TEXT_CHARS, improve_wording

    try:
        body = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "invalid JSON"}, status=400)
    text = body.get("text") if isinstance(body, dict) else None
    if not isinstance(text, str) or not text.strip() or len(text) > MAX_TEXT_CHARS:
        return web.json_response({"ok": False, "error": "Enter between 1 and 20000 characters."}, status=400)
    result = await improve_wording(text, _app_ctx(ctx))
    return web.json_response(result, status=200 if result.get("ok") else 503)


async def amend_question_route(request, ctx):
    """POST /questions/{id}/amend {answer, instruction} — rewrite the draft with
    the reviewer's instructions (same agent, knowledge, rules and local check).

    Stores a NEW draft and never posts. Takes as long as one answer (about a minute).
    """
    if not _require_user(request):
        return web.json_response({"error": "unauthorized"}, status=401)
    question_id = _path_id(request)
    if question_id is None:
        return web.json_response({"ok": False, "error": "question id must be an integer"}, status=400)
    try:
        body = await request.json()
    except Exception:
        body = {}
    instruction = str((body or {}).get("instruction") or "").strip()
    base = str((body or {}).get("answer") or "")
    if not instruction:
        return web.json_response({"ok": False, "error": "say what to change first"}, status=400)
    if len(instruction) > 8000 or len(base) > 20000:
        return web.json_response({"ok": False, "error": "instruction or answer too long"}, status=400)
    try:
        from .answer import amend_question
        from .hooks import get_app_ctx
    except Exception as e:
        return web.json_response({"ok": False, "error": f"the answer loop is not available: {type(e).__name__}"},
                                 status=503)
    app_ctx = get_app_ctx()
    if app_ctx is None:
        return web.json_response({"ok": False, "error": "the app context is not available: re-enable the app"},
                                 status=503)
    if not base.strip():
        def _latest(conn):
            row = conn.execute("SELECT answer_text FROM drafts WHERE question_id = ? ORDER BY id DESC LIMIT 1",
                               (question_id,)).fetchone()
            return {"answer": row["answer_text"] if row else ""}, 200
        found, _status = await _db_run(_latest)
        base = found.get("answer") or ""
    result = await amend_question(question_id, ctx=app_ctx, base_answer=base, instruction=instruction)
    return web.json_response(result, status=200 if result.get("ok") else 409)


_EDITABLE_STATUSES = ("drafted", "review", "escalated", "unparsed")


async def list_drafts(request, ctx):
    """GET /questions/{id}/drafts — every draft of a question, newest first (the history)."""
    question_id = _path_id(request)
    if question_id is None:
        return web.json_response({"ok": False, "error": "question id must be an integer"}, status=400)

    def _do(conn):
        rows = conn.execute(
            "SELECT id, answer_text, confidence, needs_human, created_at FROM drafts "
            "WHERE question_id = ? ORDER BY id DESC LIMIT 50", (question_id,)).fetchall()
        kinds = {}
        for ev in conn.execute("SELECT kind, payload FROM events WHERE question_id = ? AND kind IN "
                               "('drafted', 'amended', 'draft_saved')", (question_id,)):
            did = _json_obj(ev["payload"]).get("draft_id")
            if did is not None:
                kinds[did] = {"drafted": "engineer", "amended": "amended", "draft_saved": "your edit"}[ev["kind"]]
        return {"ok": True, "drafts": [{**dict(r), "origin": kinds.get(r["id"], "engineer")} for r in rows]}, 200

    return await _db_call(_do)


async def save_draft(request, ctx):
    """POST /questions/{id}/drafts {answer_text} — keep the reviewer's text as the newest draft.

    Copies citations, links, attachments and version from the newest draft; the
    local check is dropped, since it was about the old text. Nothing is posted.
    """
    if not _require_user(request):
        return web.json_response({"error": "unauthorized"}, status=401)
    question_id = _path_id(request)
    if question_id is None:
        return web.json_response({"ok": False, "error": "question id must be an integer"}, status=400)
    body = await _read_json(request)
    text = str((body or {}).get("answer_text") or "")
    if not text.strip():
        return web.json_response({"ok": False, "error": "the answer is empty"}, status=400)
    if len(text) > 20000:
        return web.json_response({"ok": False, "error": "the answer is too long"}, status=400)

    def _do(conn):
        q = conn.execute("SELECT status FROM questions WHERE id = ?", (question_id,)).fetchone()
        if q is None:
            return {"ok": False, "error": f"unknown question: {question_id}"}, 404
        if q["status"] not in _EDITABLE_STATUSES:
            return {"ok": False, "error": f"cannot change the draft of a question that is {q['status']}"}, 409
        last = _latest_draft(conn, question_id)
        if last is not None and last["answer_text"] == text:
            return {"ok": True, "draft_id": last["id"], "unchanged": True}, 200
        last = dict(last) if last is not None else {}
        cur = conn.execute(
            "INSERT INTO drafts (question_id, answer_text, citations, confidence, needs_human, version, "
            "created_at, attachments, links) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (question_id, text, last.get("citations") or "[]", last.get("confidence"),
             int(bool(last.get("needs_human"))), last.get("version"), _now_iso(),
             last.get("attachments") or "[]", last.get("links") or "[]"))
        _log_event(conn, question_id, "draft_saved", {"draft_id": cur.lastrowid, "from_draft_id": last.get("id")})
        return {"ok": True, "draft_id": cur.lastrowid}, 200

    return await _db_call(_do)


async def acknowledge_question_route(request, ctx):
    """POST /questions/{id}/acknowledge {text?} — post "we have seen your question" in its thread."""
    if not _require_user(request):
        return web.json_response({"error": "unauthorized"}, status=401)
    question_id = _path_id(request)
    if question_id is None:
        return web.json_response({"ok": False, "error": "question id must be an integer"}, status=400)
    try:
        body = await request.json()
    except Exception:
        body = {}
    from .answer import acknowledge_question
    result = await acknowledge_question(question_id, ctx=_app_ctx(ctx), text=str((body or {}).get("text") or ""))
    return web.json_response(result, status=200 if result.get("ok") else 409)


# One "process now" run at a time from the dashboard (single event loop, so a
# plain flag is enough: it is set before the first await).
_PROCESS_BUSY = False


async def process_next(request, ctx):
    """POST /process — answer the oldest queued question now."""
    global _PROCESS_BUSY
    if not _require_user(request):
        return web.json_response({"error": "unauthorized"}, status=401)
    try:
        from .answer import answer_question
        from .hooks import get_app_ctx
    except Exception as e:
        return web.json_response(
            {"ok": False, "error": f"the answer loop is not available: {type(e).__name__}: {e}"}, status=503)
    app_ctx = get_app_ctx()
    if app_ctx is None:
        return web.json_response(
            {"ok": False, "error": "the app context is not available: the gateway has not run this "
                                   "app's on_startup hook yet. Restart the gateway or re-enable the app."},
            status=503)
    if _PROCESS_BUSY:
        return web.json_response({"ok": False, "error": "a question is already being processed"}, status=409)

    _PROCESS_BUSY = True
    try:
        def _oldest(conn):
            row = conn.execute(
                "SELECT id FROM questions WHERE status = 'queued' ORDER BY received_at, id LIMIT 1"
            ).fetchone()
            return {"question_id": row["id"] if row else None}, 200

        found, status = await _db_run(_oldest)
        if status != 200:
            return web.json_response(found, status=status)
        if found["question_id"] is None:
            return web.json_response({"ok": True, "processed": False, "message": "no queued question"})
        try:
            result = await answer_question(found["question_id"], ctx=app_ctx)
        except Exception as e:
            logger.exception("process_next: answer_question failed for question_id=%s", found["question_id"])
            return web.json_response({"ok": False, "question_id": found["question_id"],
                                      "error": f"answer_question failed: {type(e).__name__}"}, status=500)
        return web.json_response({"ok": True, "processed": True, "result": result})
    finally:
        _PROCESS_BUSY = False


# ── candidates (expert replies seen in a question's thread) ───────────────────

_CANDIDATE_SELECT = """
    SELECT c.*, q.text AS question_text, q.channel_id, q.status AS question_status,
           COALESCE(q.product, ch.product) AS product,
           COALESCE(q.version, ch.default_version) AS version
      FROM candidates c
      LEFT JOIN questions q ON q.id = c.question_id
      LEFT JOIN channels ch ON ch.id = q.channel_id
"""


async def list_candidates(request, ctx):
    """GET /candidates?status=open (open|promoted|dismissed|all) — newest first."""
    status = (request.query.get("status") or "open").strip().lower()
    if status != "all" and status not in _CANDIDATE_STATUSES:
        return web.json_response(
            {"ok": False, "error": f"status must be one of {', '.join(_CANDIDATE_STATUSES)} or all"}, status=400)

    def _do(conn):
        if status == "all":
            rows = conn.execute(f"{_CANDIDATE_SELECT} ORDER BY c.created_at DESC, c.id DESC LIMIT ?",
                                (_CANDIDATES_LIMIT,)).fetchall()
        else:
            rows = conn.execute(f"{_CANDIDATE_SELECT} WHERE c.status = ? ORDER BY c.created_at DESC, c.id DESC LIMIT ?",
                                (status, _CANDIDATES_LIMIT)).fetchall()
        return {"ok": True, "candidates": _decode_all(rows)}, 200

    return await _db_call(_do)


async def promote_candidate(request, ctx):
    """POST /candidates/{id}/promote — write the expert reply as an approved answer."""
    if not _require_user(request):
        return web.json_response({"error": "unauthorized"}, status=401)
    candidate_id = _path_id(request)
    if candidate_id is None:
        return web.json_response({"ok": False, "error": "candidate id must be an integer"}, status=400)

    def _read(conn):
        row = conn.execute(f"{_CANDIDATE_SELECT} WHERE c.id = ?", (candidate_id,)).fetchone()
        if row is None:
            return {"ok": False, "error": f"unknown candidate: {candidate_id}"}, 404
        if row["status"] != "open":
            return {"ok": False, "error": f"candidate already {row['status']}"}, 409
        if not str(row["question_text"] or "").strip() or not str(row["text"] or "").strip():
            return {"ok": False, "error": "candidate has no question or reply text to promote"}, 409
        return {"ok": True, "candidate": dict(row)}, 200

    found, status = await _db_run(_read)
    if status != 200:
        return web.json_response(found, status=status)
    cand = found["candidate"]

    # Knowledge first: a failed write leaves the candidate open to try again.
    try:
        from .ingest import write_answer

        report = await write_answer(
            product=cand["product"],
            question=cand["question_text"],
            answer=cand["text"],
            version=cand["version"] or "unknown",
            citations=[],
            approver=cand["author"] or "expert",
            thread_url="",
            scrub=_scrubber(ctx),
        )
    except Exception as e:
        logger.exception("promote_candidate: write_answer failed for candidate_id=%s", candidate_id)
        return web.json_response({"ok": False, "error": f"knowledge write failed: {type(e).__name__}: {e}"}, status=500)

    def _mark(conn):
        cur = conn.execute("UPDATE candidates SET status = 'promoted' WHERE id = ? AND status = 'open'",
                           (candidate_id,))
        if cur.rowcount == 0:
            return {"ok": False, "error": "candidate was decided while promoting"}, 409
        if cand["question_id"] is not None:
            _log_event(conn, cand["question_id"], "candidate_promoted",
                       {"candidate_id": candidate_id, "author": cand["author"]})
        return {"ok": True, "candidate_id": candidate_id, "status": "promoted",
                "key": (report or {}).get("key")}, 200

    return await _db_call(_mark)


async def dismiss_candidate(request, ctx):
    """POST /candidates/{id}/dismiss"""
    if not _require_user(request):
        return web.json_response({"error": "unauthorized"}, status=401)
    candidate_id = _path_id(request)
    if candidate_id is None:
        return web.json_response({"ok": False, "error": "candidate id must be an integer"}, status=400)

    def _do(conn):
        row = conn.execute("SELECT status FROM candidates WHERE id = ?", (candidate_id,)).fetchone()
        if row is None:
            return {"ok": False, "error": f"unknown candidate: {candidate_id}"}, 404
        cur = conn.execute("UPDATE candidates SET status = 'dismissed' WHERE id = ? AND status = 'open'",
                           (candidate_id,))
        if cur.rowcount == 0:
            return {"ok": False, "error": f"candidate already {row['status']}"}, 409
        return {"ok": True, "candidate_id": candidate_id, "status": "dismissed"}, 200

    return await _db_call(_do)


# ── stats / golden / versions ─────────────────────────────────────────────────

def _parse_ts(val: Any) -> _dt.datetime | None:
    """ISO-8601 text (Graph 'Z' form included) -> aware UTC datetime, or None."""
    if not val:
        return None
    try:
        ts = _dt.datetime.fromisoformat(str(val).strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=_dt.timezone.utc)
    return ts


def _ratio(num: float, den: float) -> float | None:
    return round(num / den, 4) if den else None


def _json_obj(text: Any) -> dict:
    if isinstance(text, dict):
        return text
    try:
        val = json.loads(text) if text else {}
    except (TypeError, ValueError):
        return {}
    return val if isinstance(val, dict) else {}


def _window_metrics(questions: list[dict], facts: dict[int, dict]) -> dict:
    """Metrics over one set of questions (a channel/product group or the window)."""
    volume = len(questions)
    answered = posts = auto_posts = reviewed_posts = 0
    escalations = unparsed = likes = dislikes = 0
    approvals = edits = rejections = 0
    cost = 0.0
    credits = 0.0
    minutes: list[float] = []
    sources: Counter = Counter()
    for q in questions:
        f = facts[q["id"]]
        status = q["status"]
        if status in ("posted", "approved"):
            answered += 1
        if status == "posted" or q["posted_at"]:
            posts += 1
            if "approved" in f["verdicts"] or "edited" in f["verdicts"]:
                reviewed_posts += 1
            else:
                auto_posts += 1
            received, posted = _parse_ts(q["received_at"]), _parse_ts(q["posted_at"])
            if received and posted:
                minutes.append((posted - received).total_seconds() / 60)
        if f["needs_human"] or status == "escalated":
            escalations += 1
        unparsed += f["unparsed"]
        likes += f["likes"]
        dislikes += f["dislikes"]
        approvals += f["verdicts"].count("approved")
        edits += f["verdicts"].count("edited")
        rejections += f["verdicts"].count("rejected")
        cost += f["cost"]
        credits += f["credits"]
        sources.update(f["sources"])
    reviews = approvals + edits + rejections
    return {
        "volume": volume,
        "answered": answered,
        "answered_rate": _ratio(answered, volume),
        "posts": posts,
        "auto_posts": auto_posts,
        "reviewed_posts": reviewed_posts,
        "median_minutes_to_post": round(statistics.median(minutes), 1) if minutes else None,
        "reviews": reviews,
        "approval_rate": _ratio(approvals + edits, reviews),
        "edit_rate": _ratio(edits, approvals + edits),
        "likes": likes,
        "dislikes": dislikes,
        "escalations": escalations,
        "unparsed": unparsed,
        "cost_usd": round(cost, 6),
        "cost_per_question_usd": round(cost / volume, 6) if volume else None,
        "cost_per_answered_usd": round(cost / answered, 6) if answered else None,
        "credits": round(credits, 4),
        "credits_per_question": round(credits / volume, 4) if volume else None,
        "credits_per_answered": round(credits / answered, 4) if answered else None,
        "source_usage": dict(sources.most_common()),
    }


def _all_time_totals(conn: sqlite3.Connection) -> dict:
    """The original /stats fields: all time, all channels."""
    by_status = {r["status"]: r["n"] for r in conn.execute(
        "SELECT status, COUNT(*) AS n FROM questions GROUP BY status")}
    by_channel = _decode_all(conn.execute(
        """SELECT q.channel_id, c.product, c.mode, q.status, COUNT(*) AS n
             FROM questions q LEFT JOIN channels c ON c.id = q.channel_id
            GROUP BY q.channel_id, q.status
            ORDER BY q.channel_id, q.status"""))
    verdicts = {r["verdict"]: r["n"] for r in conn.execute(
        "SELECT verdict, COUNT(*) AS n FROM reviews GROUP BY verdict")}
    drafts = conn.execute(
        """SELECT COUNT(*) AS drafts, AVG(confidence) AS avg_confidence,
                  SUM(CASE WHEN needs_human THEN 1 ELSE 0 END) AS needs_human
             FROM drafts""").fetchone()
    usage = conn.execute(
        """SELECT COALESCE(SUM(input_tokens), 0) AS input_tokens,
                  COALESCE(SUM(output_tokens), 0) AS output_tokens,
                  COALESCE(SUM(cost_usd), 0) AS cost_usd
             FROM events""").fetchone()
    return {
        "totals": {
            "channels": conn.execute("SELECT COUNT(*) FROM channels").fetchone()[0],
            "questions": sum(by_status.values()),
            "drafts": drafts["drafts"],
            "reviews": sum(verdicts.values()),
        },
        "questions_by_status": by_status,
        "questions_by_channel": by_channel,
        "review_verdicts": verdicts,
        "drafts": {"avg_confidence": drafts["avg_confidence"], "needs_human": drafts["needs_human"] or 0},
        "usage": dict(usage),
    }


def compute_stats(conn: sqlite3.Connection, channel_id: int | None = None,
                  days: int = _STATS_DEFAULT_DAYS, *, now: _dt.datetime | None = None,
                  usage: dict | None = None) -> dict:
    """Statistics over the questions received in the last `days` days.

    Pure: reads `conn`, writes nothing. `channel_id=None` covers every channel.
    Returns `summary` (the whole window), `groups` (one row per channel and
    product), `knowledge_gaps` and the original all-time fields (`totals`, ...).

    Definitions, per set of questions:
      answered_rate   status posted or approved, over all questions;
      auto_posts      posted with no approving review; reviewed_posts the rest;
      median_minutes_to_post  received_at -> posted_at;
      approval_rate   (approved + edited) / all reviews;
      edit_rate       edited / (approved + edited);
      likes/dislikes  `reaction` events by payload emoji;
      escalations     questions whose latest draft needs a human, or escalated;
      unparsed        `unparsed` events (answerer replies with no usable JSON);
      cost            sum of events.cost_usd, also per question and per answered;
      credits         Kiro Crew credits of every agent run (answer + screenshot
                      reading) a question's events name by spawn_id, taken from
                      `usage` = telemetry.app_credits(); also per question/answered.
                      `credits_other` = the app's credits not tied to a question in
                      the window (golden runs, Improve, older questions' redrafts).
      source_usage    hits per source over every `retrieved` event.
    A knowledge gap is a question whose latest `retrieved` top_score is below
    GAP_SCORE_THRESHOLD or whose latest draft needs a human (10 latest).
    """
    now = now or _dt.datetime.now(_dt.timezone.utc)
    days = max(1, min(int(days), _STATS_MAX_DAYS))
    since = (now - _dt.timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")

    where, params = "q.received_at >= ?", [since]
    if channel_id is not None:
        where += " AND q.channel_id = ?"
        params.append(channel_id)
    in_window = f"SELECT q.id FROM questions q WHERE {where}"

    questions = [dict(r) for r in conn.execute(
        f"""SELECT q.id, q.channel_id, q.text, q.status, q.received_at, q.posted_at,
                   COALESCE(q.product, c.product) AS product, c.mode
              FROM questions q LEFT JOIN channels c ON c.id = q.channel_id
             WHERE {where}
             ORDER BY q.received_at DESC, q.id DESC""", params)]
    by_spawn = (usage or {}).get("by_spawn") or {}
    spawns: dict[int, set] = {q["id"]: set() for q in questions}
    facts = {q["id"]: {"cost": 0.0, "credits": 0.0, "likes": 0, "dislikes": 0, "unparsed": 0,
                       "sources": Counter(), "top_score": None, "needs_human": False,
                       "verdicts": []} for q in questions}

    for ev in conn.execute(
            f"SELECT question_id, kind, payload, cost_usd FROM events "
            f"WHERE question_id IN ({in_window}) ORDER BY id", params):
        f = facts.get(ev["question_id"])
        if f is None:
            continue
        f["cost"] += ev["cost_usd"] or 0.0
        sid = _json_obj(ev["payload"]).get("spawn_id")
        if isinstance(sid, str) and sid:
            spawns[ev["question_id"]].add(sid)
        kind = ev["kind"]
        if kind == "unparsed":
            f["unparsed"] += 1
        elif kind == "reaction":
            emoji = str(_json_obj(ev["payload"]).get("emoji") or "").lower()
            if emoji == "like":
                f["likes"] += 1
            elif emoji == "dislike":
                f["dislikes"] += 1
        elif kind == "retrieved":
            payload = _json_obj(ev["payload"])
            hits = payload.get("hits") if isinstance(payload.get("hits"), list) else []
            f["sources"].update(str(h.get("source") or "unknown") for h in hits if isinstance(h, dict))
            top = payload.get("top_score")
            if top is None:
                top = max(((h.get("score") or 0.0) for h in hits if isinstance(h, dict)), default=None)
            f["top_score"] = float(top) if isinstance(top, (int, float)) else None

    attributed = 0.0
    for qid, sids in spawns.items():
        facts[qid]["credits"] = sum(by_spawn.get(s, 0.0) for s in sids)
        attributed += facts[qid]["credits"]

    for d in conn.execute(
            f"SELECT question_id, needs_human FROM drafts WHERE question_id IN ({in_window}) ORDER BY id",
            params):
        if d["question_id"] in facts:
            facts[d["question_id"]]["needs_human"] = bool(d["needs_human"])  # latest draft wins

    for r in conn.execute(
            f"""SELECT d.question_id, r.verdict FROM reviews r JOIN drafts d ON d.id = r.draft_id
                 WHERE d.question_id IN ({in_window}) ORDER BY r.id""", params):
        if r["question_id"] in facts:
            facts[r["question_id"]]["verdicts"].append(r["verdict"])

    grouped: dict[tuple, list[dict]] = {}
    for q in questions:
        grouped.setdefault((q["channel_id"], q["product"]), []).append(q)
    groups = []
    for (cid, product), qs in sorted(grouped.items(), key=lambda kv: (kv[0][0] or 0, kv[0][1] or "")):
        groups.append({"channel_id": cid, "product": product, "mode": qs[0]["mode"],
                       **_window_metrics(qs, facts)})

    gaps = []
    for q in questions:  # newest first
        f = facts[q["id"]]
        low = f["top_score"] is not None and f["top_score"] < GAP_SCORE_THRESHOLD
        if low or f["needs_human"]:
            gaps.append({
                "question_id": q["id"], "channel_id": q["channel_id"], "product": q["product"],
                "received_at": q["received_at"], "status": q["status"],
                "text": (q["text"] or "")[:300], "top_score": f["top_score"],
                "needs_human": f["needs_human"],
                "reason": "low retrieval score" if low else "needs human",
            })
            if len(gaps) >= _GAPS_LIMIT:
                break

    return {
        "ok": True,
        "days": days,
        "channel_id": channel_id,
        "since": since,
        "gap_score_threshold": GAP_SCORE_THRESHOLD,
        "summary": _window_metrics(questions, facts),
        "credits_total": round(float((usage or {}).get("total") or 0.0), 4),
        "credits_other": round(max(0.0, float((usage or {}).get("total") or 0.0) - attributed), 4),
        "credits_available": bool((usage or {}).get("available")),
        "groups": groups,
        "knowledge_gaps": gaps,
        **_all_time_totals(conn),
    }


async def get_stats(request, ctx):
    """GET /stats?channel=&days=7"""
    channel_raw = (request.query.get("channel") or "").strip()
    try:
        channel = int(channel_raw) if channel_raw else None
        days = int(request.query.get("days") or _STATS_DEFAULT_DAYS)
    except ValueError:
        return web.json_response({"ok": False, "error": "channel and days must be integers"}, status=400)
    if days < 1:
        return web.json_response({"ok": False, "error": "days must be at least 1"}, status=400)

    from . import telemetry
    days_c = max(1, min(days, _STATS_MAX_DAYS))
    now = _dt.datetime.now(_dt.timezone.utc)
    try:
        usage = await asyncio.to_thread(telemetry.app_credits, now - _dt.timedelta(days=days_c), now)
    except Exception as exc:  # noqa: BLE001 — stats must still load without telemetry
        logger.warning("vse stats: telemetry read failed: %s", exc)
        usage = None

    def _do(conn):
        return compute_stats(conn, channel, days, now=now, usage=usage), 200

    return await _db_call(_do)


async def list_golden_runs(request, ctx):
    """GET /golden?product=... — the last golden-set runs, newest first."""
    product = (request.query.get("product") or "").strip()

    def _do(conn):
        if product:
            rows = conn.execute("SELECT * FROM golden_runs WHERE product = ? ORDER BY id DESC LIMIT ?",
                                (product, _GOLDEN_LIMIT)).fetchall()
        else:
            rows = conn.execute("SELECT * FROM golden_runs ORDER BY id DESC LIMIT ?",
                                (_GOLDEN_LIMIT,)).fetchall()
        return {"ok": True, "runs": _decode_all(rows)}, 200

    return await _db_call(_do)


async def list_versions(request, ctx):
    """GET /versions?product=... — pinned product versions, default first."""
    product = (request.query.get("product") or "").strip()

    def _do(conn):
        if product:
            rows = conn.execute(
                "SELECT * FROM versions WHERE product = ? ORDER BY is_default DESC, version DESC",
                (product,)).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM versions ORDER BY product, is_default DESC, version DESC").fetchall()
        return {"ok": True, "versions": _decode_all(rows)}, 200

    return await _db_call(_do)


_GOLDEN_TASK: asyncio.Task | None = None
_SIGNIN_BUSY = False


def _teams_provider():
    from .db import DATA_DIR
    from .vendor.teams_auth import TeamsBearerProvider

    return TeamsBearerProvider(DATA_DIR)


async def teams_status(request, ctx):
    """GET /teams/status — whether a saved Teams sign-in exists and when it expires.

    Reads only the saved file (no browser, no network). Never returns a token.
    """
    def _read():
        provider = _teams_provider()
        cred = provider._load_saved() if hasattr(provider, "_load_saved") else None
        if not cred:
            return {"ok": True, "signed_in": False}
        tokens = cred.get("tokens") if isinstance(cred.get("tokens"), dict) else {}
        expired = False
        try:
            exp = _dt.datetime.fromisoformat(str(cred.get("expires_at")))  # stored as naive UTC
            expired = exp <= _dt.datetime.now(_dt.timezone.utc).replace(tzinfo=None)
        except (TypeError, ValueError):
            pass
        try:
            from .vendor.teams_auth import LAST_CDP_FAILURE
            last_failure = dict(LAST_CDP_FAILURE)
        except Exception:  # noqa: BLE001
            last_failure = {}
        return {"ok": True, "signed_in": True, "expired": expired, "last_renewal_failure": last_failure,
                "source": cred.get("source"),
                "expires_at": cred.get("expires_at"),
                "has_graph": bool(tokens.get("graph")),
                "has_chatsvc": bool(tokens.get("chatsvc") or tokens.get("teams"))}

    try:
        return web.json_response(await asyncio.to_thread(_read))
    except Exception as e:
        return web.json_response({"ok": False, "error": f"{type(e).__name__}"}, status=500)


async def teams_signin(request, ctx):
    """POST /teams/signin — get a Teams token now, opening a browser for SSO if needed.

    Can take up to ~3 minutes while you complete the Microsoft sign-in in the
    browser window. Returns the token source and expiry only, never the token.
    """
    global _SIGNIN_BUSY
    if not _require_user(request):
        return web.json_response({"error": "unauthorized"}, status=401)
    if _SIGNIN_BUSY:
        return web.json_response({"ok": False, "error": "a sign-in is already in progress"}, status=409)
    _SIGNIN_BUSY = True
    try:
        def _signin():
            cred = _teams_provider().get_credential(interactive=True)
            return {"ok": True, "source": cred.get("source"), "expires_at": cred.get("expires_at")}

        return web.json_response(await asyncio.to_thread(_signin))
    except Exception as e:
        # The message comes from our own provider and carries no token.
        return web.json_response({"ok": False, "error": str(e)[:300]}, status=502)
    finally:
        _SIGNIN_BUSY = False


_GUIDANCE_KINDS = ("avoid", "note")


async def list_guidance(request, ctx):
    """GET /guidance[?product=] — active teaching rules."""
    product = (request.query.get("product") or "").strip()

    def _do(conn):
        if product:
            rows = conn.execute("SELECT * FROM guidance WHERE active = 1 AND product = ? ORDER BY id",
                                (product,)).fetchall()
        else:
            rows = conn.execute("SELECT * FROM guidance WHERE active = 1 ORDER BY product, id").fetchall()
        return {"ok": True, "guidance": [dict(x) for x in rows]}, 200

    return await _db_call(_do)


async def add_guidance(request, ctx):
    """POST /guidance — {product, kind: avoid|note, subject?, text?, source_question_id?}."""
    if not _require_user(request):
        return web.json_response({"error": "unauthorized"}, status=401)
    body = await _read_json(request)
    if body is None:
        return web.json_response({"ok": False, "error": "body must be a JSON object"}, status=400)
    product = str(body.get("product") or "").strip()
    kind = str(body.get("kind") or "avoid").strip()
    subject = str(body.get("subject") or "").strip()[:120]
    text = str(body.get("text") or "").strip()[:500]
    if not product:
        return web.json_response({"ok": False, "error": "product is required"}, status=400)
    if kind not in _GUIDANCE_KINDS:
        return web.json_response({"ok": False, "error": "kind must be avoid or note"}, status=400)
    if kind == "avoid" and not subject:
        return web.json_response({"ok": False, "error": "say which subject to avoid"}, status=400)
    if kind == "note" and not text:
        return web.json_response({"ok": False, "error": "the note is empty"}, status=400)
    try:
        source = int(body["source_question_id"]) if body.get("source_question_id") is not None else None
    except (TypeError, ValueError):
        source = None

    def _do(conn):
        dup = conn.execute(
            "SELECT id FROM guidance WHERE active = 1 AND product = ? AND kind = 'avoid' "
            "AND lower(subject) = lower(?)", (product, subject)).fetchone() if kind == "avoid" else None
        if dup:
            return {"ok": True, "id": dup["id"], "duplicate": True}, 200
        cur = conn.execute(
            "INSERT INTO guidance (product, kind, subject, text, source_question_id, created_at, active) "
            "VALUES (?, ?, ?, ?, ?, ?, 1)", (product, kind, subject or None, text or None, source, _now_iso()))
        return {"ok": True, "id": cur.lastrowid}, 201

    return await _db_call(_do)


async def remove_guidance(request, ctx):
    """POST /guidance/{id}/remove — deactivate one rule (kept for history)."""
    if not _require_user(request):
        return web.json_response({"error": "unauthorized"}, status=401)
    gid = _path_id(request)
    if gid is None:
        return web.json_response({"ok": False, "error": "id must be an integer"}, status=400)

    def _do(conn):
        cur = conn.execute("UPDATE guidance SET active = 0 WHERE id = ? AND active = 1", (gid,))
        if cur.rowcount == 0:
            return {"ok": False, "error": f"no active rule {gid}"}, 404
        return {"ok": True, "id": gid}, 200

    return await _db_call(_do)


async def get_question_image(request, ctx):
    """GET /questions/{id}/images/{n} — one stored screenshot (1-based), for the Review page.

    Serves only files inside the screenshots folder for that question."""
    if not _require_user(request):
        return web.json_response({"error": "unauthorized"}, status=401)
    question_id = _path_id(request)
    try:
        n = int(request.match_info.get("n", ""))
    except (TypeError, ValueError):
        n = 0
    if question_id is None or n < 1:
        return web.json_response({"ok": False, "error": "bad id"}, status=400)
    from .db import IMAGES_DIR

    def _find():
        _ensure_schema()
        conn = get_db()
        try:
            row = conn.execute("SELECT images FROM questions WHERE id = ?", (question_id,)).fetchone()
        finally:
            conn.close()
        try:
            images = json.loads(row["images"]) if row and row["images"] else []
        except ValueError:
            images = []
        if n > len(images):
            return None
        path = Path(str(images[n - 1].get("path") or "")).resolve()
        root = (IMAGES_DIR / str(question_id)).resolve()
        if root not in path.parents or not path.is_file():
            return None
        return path

    path = await asyncio.to_thread(_find)
    if path is None:
        return web.json_response({"ok": False, "error": "no such screenshot"}, status=404)
    ctype = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif",
             ".webp": "image/webp", ".bmp": "image/bmp"}.get(path.suffix.lower(), "application/octet-stream")
    data = await asyncio.to_thread(path.read_bytes)
    return web.Response(body=data, content_type=ctype, headers={"Cache-Control": "private, max-age=300"})


_POLL_BUSY = False


async def poll_now(request, ctx):
    """POST /poll/now — run one poll cycle immediately (same code as the cron).

    Reads Teams only; never opens a browser and never starts an agent run.
    """
    global _POLL_BUSY
    if not _require_user(request):
        return web.json_response({"error": "unauthorized"}, status=401)
    if _POLL_BUSY:
        return web.json_response({"ok": False, "error": "a poll is already running"}, status=409)
    _POLL_BUSY = True
    try:
        from . import poller

        def _run():
            try:
                poller.run_poll_cycle(None)
            except poller.Skip:
                return "No new messages."
            except poller.Report as rep:
                return str(rep)
            return "Poll done."

        summary = await asyncio.to_thread(_run)
        if summary.startswith("VSE poll: no Teams token"):
            # Not a successful poll: nothing was read from Teams.
            return web.json_response({"ok": False, "error": summary[:500]}, status=409)
        return web.json_response({"ok": True, "summary": summary[:500]})
    except Exception as e:
        return web.json_response({"ok": False, "error": f"{type(e).__name__}: {str(e)[:200]}"}, status=502)
    finally:
        _POLL_BUSY = False


async def start_golden_run(request, ctx):
    """POST /golden/run — start one golden-set run in the background.

    A run answers every golden item one at a time (each is a full agent run), so it
    can take far longer than one HTTP request: return 202 at once and read the
    result later from GET /golden. Shadow only: it never posts.
    """
    global _GOLDEN_TASK
    if not _require_user(request):
        return web.json_response({"error": "unauthorized"}, status=401)
    try:
        from .golden import run_golden
        from .hooks import get_app_ctx
    except Exception as e:
        return web.json_response(
            {"ok": False, "error": f"the golden runner is not available: {type(e).__name__}: {e}"},
            status=503)
    app_ctx = get_app_ctx()
    if app_ctx is None:
        return web.json_response(
            {"ok": False, "error": "the app context is not available: the gateway has not run this "
                                   "app's on_startup hook yet. Restart the gateway or re-enable the app."},
            status=503)
    if _GOLDEN_TASK is not None and not _GOLDEN_TASK.done():
        return web.json_response({"ok": False, "error": "a golden run is already in progress"}, status=409)
    body = await _read_json(request) or {}
    # models: list of answer models, run one after another ('' = agent default
    # in the cloud, 'ollama:<name>' = local on this Mac). Default: one cloud run.
    models = body.get("models")
    if not isinstance(models, list) or not models:
        models = [str(body.get("model") or "")]
    models = [str(m or "").strip()[:80] for m in models][:3]

    async def _run():
        for m in models:
            try:
                summary = await run_golden(app_ctx, model=m)
                logger.info("golden run finished: %s", summary)
            except Exception:
                logger.exception("golden run failed (model %s)", m or "agent default")

    _GOLDEN_TASK = asyncio.create_task(_run(), name="vse-golden-run")
    return web.json_response({"ok": True, "started": True, "models": models}, status=202)


# ── settings / knowledge packs ────────────────────────────────────────────────

MAX_PACKS = 50
MAX_PACK_PATH_CHARS = 2000


def _clean_pack_locations(value: Any) -> dict[str, str]:
    """Validate a {pack_id: path} mapping from a request body into a clean dict.

    pack_id must match the ingest product-id shape pieces ([a-z0-9][a-z0-9._-]*, so a
    version-suffixed id like 'kirocrew-0.11.0' is allowed); the path is a non-empty,
    single-line string. Raises ValueError on a bad entry. Existence is NOT checked here
    (that is the health route's job); only shape.
    """
    if not isinstance(value, dict):
        raise ValueError("packs must be an object mapping pack_id to a local path")
    if len(value) > MAX_PACKS:
        raise ValueError(f"too many packs (max {MAX_PACKS})")
    out: dict[str, str] = {}
    for raw_id, raw_path in value.items():
        pack_id = str(raw_id or "").strip()
        path = _single_line(raw_path, "pack path", MAX_PACK_PATH_CHARS)
        if not pack_id:
            raise ValueError("a pack_id cannot be empty")
        if not re.match(r"^[a-z0-9][a-z0-9._-]{0,63}$", pack_id):
            raise ValueError(f"invalid pack_id {pack_id!r}: use [a-z0-9._-], max 64 chars")
        if not path:
            raise ValueError(f"pack {pack_id!r}: a local checkout path is required")
        out[pack_id] = path
    return out


async def get_settings(request, ctx):
    """GET /settings — the app settings the UI edits. Today: the knowledge-pack registry."""
    def _do(conn):
        from .db import pack_locations
        return {"ok": True, "settings": {"packs": pack_locations(conn)}}, 200

    return await _db_call(_do)


async def save_pack_settings(request, ctx):
    """PUT /settings/packs  body: {packs: {pack_id: local_path, ...}} — REPLACES the
    whole registry. Shape is validated; per-pack health is reported by GET /packs/health."""
    if not _require_user(request):
        return web.json_response({"error": "unauthorized"}, status=401)
    body = await _read_json(request)
    if body is None:
        return web.json_response({"ok": False, "error": "body must be a JSON object"}, status=400)
    try:
        locations = _clean_pack_locations(body.get("packs", {}))
    except ValueError as e:
        return web.json_response({"ok": False, "error": str(e)}, status=400)

    def _do(conn):
        from .db import set_pack_locations, pack_locations
        set_pack_locations(conn, locations)
        conn.commit()
        return {"ok": True, "settings": {"packs": pack_locations(conn)}}, 200

    return await _db_call(_do)


async def packs_health(request, ctx):
    """GET /packs/health — validate every registered pack by reading its pack.json.

    Returns per pack: product, version, FAQ count, has_golden, store_product, the last
    ingest record (counts / time / errors), whether it still needs ingest, and any
    error. Blocking file reads are offloaded with asyncio.to_thread."""
    def _read():
        conn = get_db()
        try:
            from .db import pack_locations, pack_ingest_state
            return pack_locations(conn), pack_ingest_state(conn)
        finally:
            conn.close()

    settings, ingest_state = await asyncio.to_thread(_read)
    from . import packs
    results = await asyncio.to_thread(packs.inspect_locations, settings)
    for p in results:
        record = ingest_state.get(p.get("store_product")) if p.get("ok") else None
        p["ingest"] = record
        p["ingested"] = bool(record and (record.get("counts") or {}).get("faq"))
    ok = all(p["ok"] for p in results) if results else True
    return web.json_response({"ok": ok, "configured": bool(results), "packs": results}, status=200)


# One pack ingest at a time per process (ingest serializes per source URI anyway,
# but this gives the button a clean 409 instead of overlapping runs).
_PACK_INGEST_BUSY: set[str] = set()
_PACK_INGEST_LOCK = threading.Lock()


async def ingest_pack_route(request, ctx):
    """POST /packs/{id}/ingest — load this registered pack's FAQ (and docs/codemap when a
    worktree is pinned) into its versioned store. Idempotent: re-running replaces the
    pack-version's FAQ, never duplicates, never touches other versions or approved answers.

    The "Load knowledge" button. Forces a re-ingest regardless of the change check.
    Returns the ingest record (counts, skipped, errors). Runs off the event loop.
    """
    if not _require_user(request):
        return web.json_response({"error": "unauthorized"}, status=401)
    pack_id = (request.match_info.get("id") or "").strip()
    if not pack_id:
        return web.json_response({"ok": False, "error": "pack id is required"}, status=400)

    def _known():
        conn = get_db()
        try:
            from .db import pack_locations
            return set(pack_locations(conn))
        finally:
            conn.close()

    known = await asyncio.to_thread(_known)
    if pack_id not in known:
        listed = ", ".join(sorted(known)) or "(none registered)"
        return web.json_response(
            {"ok": False, "error": f"unknown pack_id {pack_id!r}: register it in Settings "
                                   f"(Knowledge packs) first. Registered packs: {listed}"}, status=404)

    try:
        from . import packs, pack_ingest
    except Exception as e:  # noqa: BLE001
        return web.json_response(
            {"ok": False, "error": f"the pack-ingest module is not available: {type(e).__name__}"},
            status=503)

    def _resolve():
        conn = get_db()
        try:
            from .db import pack_locations
            return packs.resolve_pack(pack_id, settings=pack_locations(conn))
        finally:
            conn.close()
    try:
        pack = await asyncio.to_thread(_resolve)
    except packs.PackError as e:
        return web.json_response({"ok": False, "error": str(e)}, status=400)

    store_product = pack.store_product
    with _PACK_INGEST_LOCK:
        if store_product in _PACK_INGEST_BUSY:
            return web.json_response(
                {"ok": False, "error": "this pack is already being loaded"}, status=409)
        _PACK_INGEST_BUSY.add(store_product)
    try:
        records = await pack_ingest.ingest_registered_packs(
            _app_ctx(ctx), force=True, only_store_product=store_product)
    except Exception as e:  # noqa: BLE001 — ingest_registered_packs should not raise; guard anyway
        logger.exception("ingest_pack_route: ingest failed for %s", pack_id)
        return web.json_response(
            {"ok": False, "error": f"ingest failed: {type(e).__name__}: {str(e)[:200]}"}, status=500)
    finally:
        with _PACK_INGEST_LOCK:
            _PACK_INGEST_BUSY.discard(store_product)
    record = records[0] if records else {"store_product": store_product, "pack_id": pack_id}
    ok = not record.get("errors")
    return web.json_response({"ok": ok, "pack_id": pack_id, "ingest": record}, status=200)


async def list_packs(request, ctx):
    """GET /packs — registered pack ids (+ product/version when they load), for the
    channel pack_id dropdown. A broken pack still appears so the user can see/fix it."""
    def _read():
        conn = get_db()
        try:
            from .db import pack_locations
            return pack_locations(conn)
        finally:
            conn.close()

    settings = await asyncio.to_thread(_read)
    from . import packs
    results = await asyncio.to_thread(packs.inspect_locations, settings)
    items = [{"pack_id": p["pack_id"], "product": p["product"],
              "product_version": p["product_version"], "ok": p["ok"], "error": p["error"]}
             for p in results]
    return web.json_response({"ok": True, "packs": items}, status=200)


def register_routes(ctx):
    return [
        AppRoute("GET", "/channels", list_channels),
        AppRoute("POST", "/channels", create_channel),
        AppRoute("PATCH", "/channels/{id}", update_channel),
        AppRoute("POST", "/channels/{id}/check-sharepoint", check_channel_sharepoint),
        AppRoute("POST", "/sharepoint/check", check_sharepoint_url),
        AppRoute("GET", "/models", get_models),
        AppRoute("GET", "/questions", list_questions),
        AppRoute("GET", "/questions/{id}", get_question),
        AppRoute("POST", "/questions/{id}/approve", approve_question),
        AppRoute("POST", "/questions/{id}/reject", reject_question),
        AppRoute("POST", "/questions/{id}/retry", retry_question),
        AppRoute("POST", "/questions/{id}/amend", amend_question_route),
        AppRoute("POST", "/wording", improve_wording_route),
        AppRoute("POST", "/questions/{id}/acknowledge", acknowledge_question_route),
        AppRoute("POST", "/questions/{id}/reopen", reopen_question),
        AppRoute("GET", "/questions/{id}/drafts", list_drafts),
        AppRoute("POST", "/questions/{id}/drafts", save_draft),
        AppRoute("POST", "/process", process_next),
        AppRoute("GET", "/candidates", list_candidates),
        AppRoute("POST", "/candidates/{id}/promote", promote_candidate),
        AppRoute("POST", "/candidates/{id}/dismiss", dismiss_candidate),
        AppRoute("GET", "/stats", get_stats),
        AppRoute("GET", "/golden", list_golden_runs),
        AppRoute("POST", "/golden/run", start_golden_run),
        AppRoute("GET", "/teams/status", teams_status),
        AppRoute("POST", "/teams/signin", teams_signin),
        AppRoute("POST", "/poll/now", poll_now),
        AppRoute("GET", "/questions/{id}/images/{n}", get_question_image),
        AppRoute("GET", "/guidance", list_guidance),
        AppRoute("POST", "/guidance", add_guidance),
        AppRoute("POST", "/guidance/{id}/remove", remove_guidance),
        AppRoute("GET", "/versions", list_versions),
        AppRoute("GET", "/settings", get_settings),
        AppRoute("PUT", "/settings/packs", save_pack_settings),
        AppRoute("GET", "/packs", list_packs),
        AppRoute("GET", "/packs/health", packs_health),
        AppRoute("POST", "/packs/{id}/ingest", ingest_pack_route),
    ]
