"""Teams channel poller for the 'virtual-support-engineer' app.

Each cycle:
  1. pulls new ROOT messages from every configured channel via Microsoft Graph
     and stores each human one as a 'queued' question (plain text);
  2. for questions posted in the last 7 days, reads the thread's replies and
     records learning signals: expert replies (candidates rows), follow-ups
     from the question author (followup events) and reactions on our posted
     answer (reaction events). Each signal is stored once.

KiroCrew cron script contract (kiro_crew/cron_script.py, ScriptContext):
  - registered as script='<path>/poller.py:run_poll_cycle'; called synchronously
    as fn(ctx) -- the runner refuses ``async def``;
  - ctx.message is the cron job's message field (free-form args);
  - ctx.notify(text) delivers a message through the gateway;
  - raise Skip() to end the tick silently (fires again next interval),
    Done(msg) to deliver and remove the job, Report(msg) to deliver and keep it.
"""

from __future__ import annotations

import base64
import html
import json
import os
import time
import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

try:  # Public aliases exported by the KiroCrew runtime.
    from kiro_crew.cron_script import Done, Report, Skip  # noqa: F401
except ImportError:  # Outside the gateway venv (tests, py_compile): local stand-ins.

    class Skip(Exception):  # type: ignore[no-redef]
        """Abort this tick silently."""

    class Done(Exception):  # type: ignore[no-redef]
        def __init__(self, message: str = ""):
            self.message = message
            super().__init__(message)

    class Report(Exception):  # type: ignore[no-redef]
        def __init__(self, message: str = ""):
            self.message = message
            super().__init__(message)


try:
    from .db import DATA_DIR, IMAGE_RETENTION_DAYS, IMAGES_DIR, get_db, init_db
except ImportError:  # Loaded as a standalone cron script file, not as a package.
    import sys
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from db import DATA_DIR, IMAGE_RETENTION_DAYS, IMAGES_DIR, get_db, init_db  # type: ignore[no-redef]

try:
    from .vendor.teams_auth import TeamsBearerProvider
except ImportError:
    try:  # Standalone cron script: the backend dir is on sys.path.
        from vendor.teams_auth import TeamsBearerProvider  # type: ignore[no-redef]
    except ImportError:
        TeamsBearerProvider = None  # type: ignore[assignment,misc]

logger = logging.getLogger(__name__)

GRAPH_MESSAGES_URL = "https://graph.microsoft.com/v1.0/teams/{team_id}/channels/{thread_id}/messages"
GRAPH_REPLIES_URL = GRAPH_MESSAGES_URL + "/{message_id}/replies?$top=50"
HTTP_TIMEOUT_SECS = 30

# Learning-signal scan bounds.
LEARNING_WINDOW_DAYS = 7
MAX_THREAD_FETCHES = 50  # Per cycle, across every channel.
MAX_REPLY_PAGES = 5  # Per thread, following @odata.nextLink.

# None means the default database (db.DB_PATH). Tests point it at a temp file.
DB_PATH = None


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_ts(value: str | None) -> datetime | None:
    """Parse a Graph or isoformat() timestamp into an aware UTC datetime."""
    if not value:
        return None
    text = value.strip().replace("Z", "+00:00")
    # Graph may send more than 6 fractional digits; datetime takes at most 6.
    text = re.sub(r"(\.\d{6})\d+", r"\1", text)
    try:
        ts = datetime.fromisoformat(text)
    except ValueError:
        return None
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return ts


def _get_token(provider: Any) -> str:
    """Return the Graph bearer token. Never log the returned value."""
    credential = provider.get_credential() or {}
    token = (credential.get("tokens") or {}).get("graph")
    if not token:
        raise RuntimeError("TeamsBearerProvider returned no Graph token")
    return str(token)


def _make_scrub(ctx) -> Callable[[str], str]:
    """Return ctx.scrub.outbound when the context provides it, else identity."""
    outbound = getattr(getattr(ctx, "scrub", None), "outbound", None)
    if callable(outbound):
        return lambda text: outbound(text)
    return lambda text: text


def _graph_get(token: str, url: str) -> dict:
    import requests  # Imported lazily so the module loads without it.

    resp = requests.get(
        url,
        headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
        timeout=HTTP_TIMEOUT_SECS,
    )
    resp.raise_for_status()
    return resp.json() or {}


def _fetch_new_messages(token: str, team_id: str, thread_id: str, since: str | None) -> list[dict]:
    """GET the channel's messages and return those created after ``since``.

    ``since`` is an ISO-8601 timestamp (the newest received_at already stored)
    or None to take everything Graph returns on the first page.
    """
    url = GRAPH_MESSAGES_URL.format(team_id=team_id, thread_id=thread_id)
    messages = _graph_get(token, url).get("value", []) or []
    if since:
        messages = [m for m in messages if (m.get("createdDateTime") or "") > since]
    return messages


def _fetch_replies(token: str, team_id: str, thread_id: str, message_id: str) -> list[dict]:
    """GET every reply of one root message (up to MAX_REPLY_PAGES pages)."""
    url = GRAPH_REPLIES_URL.format(team_id=team_id, thread_id=thread_id, message_id=message_id)
    replies: list[dict] = []
    for _ in range(MAX_REPLY_PAGES):
        data = _graph_get(token, url)
        replies.extend(data.get("value", []) or [])
        url = data.get("@odata.nextLink")
        if not url:
            break
    return replies


def _message_text(msg: dict) -> str:
    """Plain text of a Graph message body: tags stripped, entities unescaped."""
    body = msg.get("body") or {}
    content = body.get("content") or ""
    content = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</li>", "\n", content)
    content = re.sub(r"<[^>]+>", "", content)
    content = html.unescape(content).replace("\xa0", " ")
    lines = [" ".join(line.split()) for line in content.splitlines()]
    return "\n".join(line for line in lines if line).strip()


def _message_author(msg: dict) -> str:
    sender = msg.get("from") or {}
    user = sender.get("user") or sender.get("application") or {}
    return user.get("displayName") or user.get("id") or ""


def _is_human(msg: dict) -> bool:
    """True when a real user sent the message (not an application or bot).

    Bot replies come back with from.application set, or with from.user missing
    or carrying no displayName (chatsvc-posted bot messages).
    """
    sender = msg.get("from") or {}
    if sender.get("application"):
        return False
    user = sender.get("user") or {}
    return bool((user.get("displayName") or "").strip())


def _is_user_message(msg: dict) -> bool:
    """True for an ordinary, non-deleted user message (not a system event)."""
    if (msg.get("messageType") or "message") != "message":
        return False
    if msg.get("eventDetail") or msg.get("deletedDateTime"):
        return False
    return True


# ── screenshots ──────────────────────────────────────────────────────────────

MAX_IMAGES_PER_QUESTION = 3
MAX_IMAGE_BYTES = 5 * 1024 * 1024
_IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp")
_IMG_SRC_RE = re.compile(r"""<img\b[^>]*\bsrc\s*=\s*["']([^"']+)["']""", re.I)
_HOSTED_RE = re.compile(
    r"^https://graph\.microsoft\.com/(?:v1\.0|beta)/(?:teams/[^/?#]+/channels|chats)/[^/?#]+"
    r"/messages/[^/?#]+(?:/replies/[^/?#]+)?/hostedContents/[^/?#]+/\$value$")
_CT_EXT = {"image/png": ".png", "image/jpeg": ".jpg", "image/gif": ".gif",
           "image/webp": ".webp", "image/bmp": ".bmp"}


def _image_refs(msg: dict) -> list[dict]:
    """Screenshots in a Graph message: pasted images (hostedContents) and image
    files attached from SharePoint/OneDrive. Only Microsoft hosts are kept, so
    the Graph token is never sent anywhere else."""
    refs: list[dict] = []
    content = (msg.get("body") or {}).get("content") or ""
    for src in _IMG_SRC_RE.findall(content):
        src = html.unescape(src)
        if _HOSTED_RE.match(src):
            refs.append({"url": src, "source": "pasted", "name": None})
    for att in msg.get("attachments") or []:
        url = str(att.get("contentUrl") or "")
        name = str(att.get("name") or "")
        if att.get("contentType") != "reference" or not url.lower().endswith(_IMAGE_EXTS):
            continue
        host = re.sub(r"^https://([^/]+)/.*$", r"\1", url)
        if not (host.endswith(".sharepoint.com") or host.endswith(".sharepoint-df.com")):
            continue
        share = base64.urlsafe_b64encode(url.encode()).decode().rstrip("=")
        refs.append({"url": f"https://graph.microsoft.com/v1.0/shares/u!{share}/driveItem/content",
                     "source": "attached", "name": name})
    return refs[:MAX_IMAGES_PER_QUESTION]


def _download_image(token: str, url: str) -> tuple[bytes, str] | None:
    import requests

    resp = requests.get(url, headers={"Authorization": f"Bearer {token}"},
                        timeout=HTTP_TIMEOUT_SECS, stream=True, allow_redirects=True)
    if resp.status_code != 200:
        logger.info("vse poller: screenshot download HTTP %s", resp.status_code)
        return None
    ctype = (resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
    data = b""
    for chunk in resp.iter_content(64 * 1024):
        data += chunk
        if len(data) > MAX_IMAGE_BYTES:
            logger.info("vse poller: screenshot over %d bytes, skipped", MAX_IMAGE_BYTES)
            return None
    if not ctype.startswith("image/") and not data[:8].startswith(b"\x89PNG"):
        return None
    return data, _CT_EXT.get(ctype, ".png")


def _save_images(token: str, question_id: int, refs: list[dict]) -> list[dict]:
    saved: list[dict] = []
    folder = IMAGES_DIR / str(question_id)
    for n, ref in enumerate(refs, 1):
        try:
            got = _download_image(token, ref["url"])
        except Exception as exc:  # one bad image never loses the question
            logger.info("vse poller: screenshot download failed: %s", type(exc).__name__)
            continue
        if not got:
            continue
        data, ext = got
        folder.mkdir(parents=True, exist_ok=True)
        os.chmod(folder, 0o700)
        path = folder / f"screenshot-{n}{ext}"
        path.write_bytes(data)
        os.chmod(path, 0o600)
        saved.append({"path": str(path), "name": ref.get("name") or path.name,
                      "size": len(data), "source": ref["source"]})
    return saved


def _prune_images(conn) -> None:
    """Delete screenshot folders older than the retention window."""
    if not IMAGES_DIR.is_dir():
        return
    cutoff = time.time() - IMAGE_RETENTION_DAYS * 86400
    for folder in IMAGES_DIR.iterdir():
        if not folder.is_dir() or not folder.name.isdigit() or folder.stat().st_mtime > cutoff:
            continue
        for f in folder.iterdir():
            if f.is_file():
                f.unlink()
        folder.rmdir()
        conn.execute("UPDATE questions SET images = NULL WHERE id = ?", (int(folder.name),))
    conn.commit()


def _poll_channel(conn, token: str, channel, scrub: Callable[[str], str]) -> int:
    """Store new root messages for one channel. Returns how many were inserted."""
    row = conn.execute(
        "SELECT MAX(received_at) AS since FROM questions WHERE channel_id = ? "
        "AND parent_question_id IS NULL",
        (channel["id"],),
    ).fetchone()
    since = row["since"] if row else None
    if not since:
        # First poll: never backfill the channel's history -- start from when the
        # channel was added to the app. (Teams stamps "...Z" like created_at.)
        try:
            since = channel["created_at"] or None
        except (IndexError, KeyError):
            since = None

    inserted = 0
    for msg in _fetch_new_messages(token, channel["team_id"], channel["thread_id"], since):
        msg_id = msg.get("id")
        if not msg_id or msg.get("replyToId"):
            continue  # Only root messages become questions.
        if not _is_user_message(msg) or not _is_human(msg):
            continue
        text = _message_text(msg)
        refs = _image_refs(msg)
        if not text and not refs:
            continue
        if not text:
            text = "(The user posted only a screenshot, with no text.)"
        if conn.execute(
            "SELECT 1 FROM questions WHERE teams_message_id = ?", (msg_id,)
        ).fetchone():
            continue
        cur = conn.execute(
            "INSERT INTO questions (channel_id, teams_message_id, author, text, "
            "received_at, product, version, status) VALUES (?, ?, ?, ?, ?, ?, ?, 'queued')",
            (
                channel["id"],
                msg_id,
                _message_author(msg),
                scrub(text),
                msg.get("createdDateTime") or _now_iso(),
                channel["product"],
                channel["default_version"],
            ),
        )
        if refs:
            images = _save_images(token, cur.lastrowid, refs)
            if images:
                conn.execute("UPDATE questions SET images = ? WHERE id = ?",
                             (json.dumps(images), cur.lastrowid))
        inserted += 1
    conn.commit()
    return inserted


def _seen_signals(conn, question_id: int) -> tuple[set, set]:
    """Return (followup reply ids, reaction keys) already stored for a question."""
    followups: set = set()
    reactions: set = set()
    rows = conn.execute(
        "SELECT kind, payload FROM events WHERE question_id = ? AND kind IN ('followup', 'reaction')",
        (question_id,),
    ).fetchall()
    for row in rows:
        try:
            payload = json.loads(row["payload"] or "{}")
        except ValueError:
            continue
        if row["kind"] == "followup":
            followups.add(payload.get("message_id"))
        else:
            reactions.add((payload.get("message_id"), payload.get("user"), payload.get("emoji")))
    return followups, reactions


def _add_event(conn, question_id: int, kind: str, payload: dict) -> None:
    conn.execute(
        "INSERT INTO events (question_id, kind, payload, created_at) VALUES (?, ?, ?, ?)",
        (question_id, kind, json.dumps(payload), _now_iso()),
    )


def _scan_thread(conn, token: str, question, scrub: Callable[[str], str]) -> dict:
    """Record learning signals from one posted question's thread."""
    counts = {"candidates": 0, "followups": 0, "reactions": 0, "followup_questions": 0}
    posted_at = _parse_ts(question["posted_at"])
    our_id = question["posted_message_id"]
    # Everything WE posted in this thread (answer, acknowledgement, follow-up
    # answers): under the signed-in person's name, so never read back as a reply.
    ours = {r[0] for r in conn.execute(
        "SELECT posted_message_id FROM questions WHERE id = ? OR parent_question_id = ? "
        "UNION SELECT ack_message_id FROM questions WHERE id = ? OR parent_question_id = ?",
        (question["id"],) * 4) if r[0]}
    replies = _fetch_replies(
        token, question["team_id"], question["thread_id"], question["teams_message_id"]
    )
    seen_followups, seen_reactions = _seen_signals(conn, question["id"])

    for reply in replies:
        reply_id = reply.get("id")
        if not reply_id:
            continue

        if reply_id == our_id:
            for reaction in reply.get("reactions") or []:
                emoji = reaction.get("reactionType") or ""
                who = (reaction.get("user") or {}).get("user") or {}
                user = who.get("displayName") or who.get("id") or ""
                key = (reply_id, user, emoji)
                if not emoji or key in seen_reactions:
                    continue
                _add_event(conn, question["id"], "reaction",
                           {"emoji": emoji, "user": user, "message_id": reply_id})
                seen_reactions.add(key)
                counts["reactions"] += 1
            continue

        if reply_id in ours:
            continue
        if not _is_user_message(reply) or not _is_human(reply):
            continue
        created = _parse_ts(reply.get("createdDateTime"))
        if posted_at is None or created is None or created <= posted_at:
            continue
        text = _message_text(reply)
        if not text:
            continue
        author = _message_author(reply)

        if author == question["author"]:
            if reply_id in seen_followups:
                continue
            try:
                from .followup import classify_followup
            except ImportError:  # run as a plain script by the cron runner
                from followup import classify_followup  # type: ignore[no-redef]
            kind = classify_followup(text)
            _add_event(conn, question["id"], "followup",
                       {"message_id": reply_id, "author": author, "text": scrub(text), "kind": kind})
            seen_followups.add(reply_id)
            counts["followups"] += 1
            if kind and not conn.execute("SELECT 1 FROM questions WHERE followup_message_id = ?",
                                         (reply_id,)).fetchone():
                conn.execute(
                    "INSERT INTO questions (channel_id, teams_message_id, author, text, received_at, "
                    "product, version, status, parent_question_id, followup_kind, followup_message_id) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, 'queued', ?, ?, ?)",
                    (question["channel_id"], question["teams_message_id"], author, scrub(text),
                     reply.get("createdDateTime") or _now_iso(), question["product"],
                     question["version"], question["id"], kind, reply_id))
                counts["followup_questions"] += 1
        else:
            cur = conn.execute(
                "INSERT OR IGNORE INTO candidates (question_id, kind, author, text, "
                "teams_message_id, created_at, status) VALUES (?, 'expert_reply', ?, ?, ?, ?, 'open')",
                (question["id"], author, scrub(text), reply_id,
                 reply.get("createdDateTime") or _now_iso()),
            )
            counts["candidates"] += cur.rowcount
    conn.commit()
    return counts


def _recent_posted(conn) -> list:
    """Posted questions from the last LEARNING_WINDOW_DAYS, newest first."""
    cutoff = datetime.now(timezone.utc) - timedelta(days=LEARNING_WINDOW_DAYS)
    rows = conn.execute(
        "SELECT q.id, q.teams_message_id, q.author, q.posted_at, q.posted_message_id, "
        "q.product, q.version, c.id AS channel_id, c.team_id, c.thread_id "
        "FROM questions q JOIN channels c ON c.id = q.channel_id "
        "WHERE q.status = 'posted' AND q.posted_at IS NOT NULL AND q.parent_question_id IS NULL "
        "ORDER BY q.posted_at DESC"
    ).fetchall()
    recent = []
    for row in rows:
        ts = _parse_ts(row["posted_at"])
        if ts is not None and ts >= cutoff:
            recent.append(row)
    return recent


def run_poll_cycle(ctx) -> None:
    """Cron entry point: poll every active channel once, then scan recent threads."""
    if TeamsBearerProvider is None:
        logger.warning("vse poller: backend.vendor.teams_auth not available; skipping cycle")
        raise Skip()

    init_db(DB_PATH)
    try:
        token = _get_token(TeamsBearerProvider(storage_dir=DATA_DIR))
    except Exception as exc:
        logger.warning("vse poller: no Teams token: %s", type(exc).__name__)
        raise Report(f"VSE poll: no Teams token ({type(exc).__name__}: {exc}).")
    scrub = _make_scrub(ctx)

    conn = get_db(DB_PATH)
    channels: list = []
    total = 0
    signals = {"candidates": 0, "followups": 0, "reactions": 0, "followup_questions": 0}
    failures: list[str] = []
    try:
        channels = conn.execute(
            "SELECT * FROM channels WHERE mode IS NULL OR mode != 'disabled'"
        ).fetchall()
        for channel in channels:
            try:
                total += _poll_channel(conn, token, channel, scrub)
            except Exception as exc:  # One channel failing must not stop the others.
                conn.rollback()
                logger.exception("vse poller: channel %s failed", channel["id"])
                failures.append(f"channel {channel['id']}: {type(exc).__name__}: {exc}")

        try:
            _prune_images(conn)
        except Exception as exc:
            logger.info("vse poller: screenshot cleanup failed: %s", type(exc).__name__)

        for question in _recent_posted(conn)[:MAX_THREAD_FETCHES]:
            try:
                for key, value in _scan_thread(conn, token, question, scrub).items():
                    signals[key] += value
            except Exception as exc:  # One question failing must not stop the others.
                conn.rollback()
                logger.exception("vse poller: thread of question %s failed", question["id"])
                failures.append(f"question {question['id']}: {type(exc).__name__}: {exc}")
    finally:
        conn.close()

    if not total and not any(signals.values()) and not failures:
        raise Skip()
    summary = (
        f"VSE poll: {total} new question(s) queued from {len(channels)} channel(s); "
        f"{signals['candidates']} expert reply candidate(s), {signals['followups']} "
        f"follow-up(s) ({signals['followup_questions']} to answer), {signals['reactions']} reaction(s)."
    )
    if failures:
        summary += " Failures: " + "; ".join(failures)
    raise Report(summary)
