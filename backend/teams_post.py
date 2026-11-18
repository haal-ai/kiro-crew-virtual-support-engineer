"""Post threaded replies to a Teams channel for the 'virtual-support-engineer' app.

Every Teams write of the app goes through ``post_reply``.

Primary path: the internal Teams chatsvc API, the same threaded-reply call the
original VSE makes (the earlier support workflow, ``monitor_channel._post_chatsvc_reply``;
decision recorded in its ``docs/adr/ADR-20260424-teams-api-hybrid-strategy.md``).
chatsvc is OUTSIDE Microsoft's documented API surface: it has no public support
guarantee and can change or break without notice.

Fallback path: the documented Microsoft Graph ``.../messages/{id}/replies``
endpoint, used ONLY when no chatsvc token is available.

The target channel is ALWAYS ``channel["team_id"]`` / ``channel["thread_id"]``
from the argument. There is no default channel and no fallback ID in this file.

Tokens come from ``vendor.teams_auth.TeamsBearerProvider`` (storage in the app
data dir). A token is never logged, stored or returned; errors carry only an
HTTP status code and a short reason.
"""

from __future__ import annotations

import html
import logging
import re
import time
from typing import Any

try:
    from .db import DATA_DIR
except ImportError:  # Loaded as a standalone script file, not as a package.
    import sys
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from db import DATA_DIR  # type: ignore[no-redef]

logger = logging.getLogger(__name__)

# From the earlier support workflow monitor_channel.py:71 and :972-975.
CHATSVC_REPLY_URL = (
    "https://teams.microsoft.com/api/chatsvc/emea/v1/users/ME/"
    "conversations/{thread_id};messageid={root_message_id}/messages"
)
# From the earlier support workflow channel/teams_monitor.py:41 and :395-399 (payload :405-410).
GRAPH_REPLY_URL = (
    "https://graph.microsoft.com/v1.0/teams/{team_id}"
    "/channels/{thread_id}/messages/{root_message_id}/replies"
)
HTTP_TIMEOUT_SECS = 30
DEFAULT_DISCLOSURE = "Kiro Crew Support Engineer (AI assistant)"

# Teams ids are a "19:..." thread id, a GUID, or digits. Anything else
# (a '/', ';', '?', space...) would change the URL, so it is refused.
_SAFE_ID = re.compile(r"^[A-Za-z0-9:@._=-]+$")


def _result(ok: bool, message_id: str | None = None, error: str | None = None) -> dict:
    return {"ok": ok, "message_id": message_id, "error": error}


def _field(channel: Any, key: str) -> str:
    """Read one channel field from a dict or a sqlite3.Row; '' when absent."""
    try:
        value = channel[key]
    except (KeyError, IndexError, TypeError):
        return ""
    return str(value).strip() if value is not None else ""


_LINK_RE = re.compile(r"https://[^\s<()]+[^\s<().,;:!?]")
_OL_RE = re.compile(r"^\s*(\d+)[.)]\s+(.*)$")
_UL_RE = re.compile(r"^\s*[-*\u2022]\s+(.*)$")


def _inline(escaped: str) -> str:
    """Inline markup on ALREADY-ESCAPED text: `code`, **bold**, https links."""
    parts = re.split(r"(`[^`\n]+`)", escaped)
    out = []
    for part in parts:
        if len(part) > 1 and part.startswith("`") and part.endswith("`"):
            out.append(f"<code>{part[1:-1]}</code>")
            continue
        part = re.sub(r"\*\*([^*\n]+)\*\*", r"<b>\1</b>", part)
        part = _LINK_RE.sub(lambda m: f'<a href="{m.group(0)}">{m.group(0)}</a>', part)
        out.append(part)
    return "".join(out)


def markdown_to_html(text: str) -> str:
    """The small Markdown subset the answer agent writes, as safe Teams HTML.

    Paragraphs, "1." numbered and "-" bullet lists, ``` code blocks, `code`,
    **bold** and https links. Everything is HTML-escaped FIRST, so no tag in the
    text survives; only the tags built here reach Teams.
    """
    lines = html.escape(str(text or "").replace("\r\n", "\n"), quote=True).split("\n")
    blocks: list[str] = []
    para: list[str] = []
    items: list[str] = []
    kind = ""

    def flush_para():
        if para:
            blocks.append("<p>" + "<br>".join(_inline(x) for x in para) + "</p>")
            para.clear()

    def flush_list():
        nonlocal kind
        if items:
            tag = "ol" if kind == "ol" else "ul"
            blocks.append(f"<{tag}>" + "".join(f"<li>{_inline(x)}</li>" for x in items) + f"</{tag}>")
            items.clear()
        kind = ""

    i = 0
    while i < len(lines):
        line = lines[i]
        if line.strip().startswith("```"):
            flush_para(); flush_list()
            code = []
            i += 1
            while i < len(lines) and not lines[i].strip().startswith("```"):
                code.append(lines[i])
                i += 1
            blocks.append("<pre><code>" + "\n".join(code) + "</code></pre>")
            i += 1
            continue
        m_ol, m_ul = _OL_RE.match(line), _UL_RE.match(line)
        if m_ol or m_ul:
            flush_para()
            new_kind = "ol" if m_ol else "ul"
            if kind and kind != new_kind:
                flush_list()
            kind = new_kind
            items.append(m_ol.group(2) if m_ol else m_ul.group(1))
        elif not line.strip():
            flush_para(); flush_list()
        elif items and line.startswith(("  ", "\t")):
            items[-1] += "<br>" + line.strip()     # continuation of a list item
        else:
            flush_list()
            para.append(line.strip())
        i += 1
    flush_para(); flush_list()
    return "".join(blocks)


def to_html(text: str, disclosure: str | None) -> str:
    """The answer (Markdown subset) plus a final disclosure line (none when None), as safe HTML."""
    body = markdown_to_html(text.strip())
    if disclosure is not None:
        body += f"<p><i>-- {html.escape(disclosure.strip(), quote=True)}</i></p>"
    return body


def _get_credential() -> dict:
    """Return the TeamsBearerProvider credential. May raise."""
    try:
        from .vendor.teams_auth import TeamsBearerProvider
    except ImportError:
        from vendor.teams_auth import TeamsBearerProvider  # type: ignore[no-redef]
    return TeamsBearerProvider(DATA_DIR).get_credential()


def _load_tokens() -> tuple[str | None, str | None]:
    """Return (chatsvc_token, graph_token); either may be None."""
    cred = _get_credential() or {}
    tokens = cred.get("tokens") or {}
    return tokens.get("chatsvc") or None, tokens.get("graph") or cred.get("token") or None


def _http_error(resp: Any) -> str:
    reason = str(getattr(resp, "reason", "") or "")[:80]
    return f"HTTP {resp.status_code}" + (f": {reason}" if reason else "")


def _post_chatsvc(token: str, thread_id: str, root_message_id: str, body_html: str) -> dict:
    import requests  # Imported lazily so the module loads without it.

    url = CHATSVC_REPLY_URL.format(thread_id=thread_id, root_message_id=root_message_id)
    # Payload shape from the earlier support workflow monitor_channel.py:976-983.
    payload = {
        "content": body_html,
        "messagetype": "RichText/Html",
        "contenttype": "text",
        "amsreferences": [],
        "clientmessageid": str(int(time.time() * 1000)),
        "properties": {"importance": "", "subject": ""},
    }
    resp = requests.post(
        url,
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        json=payload,
        timeout=HTTP_TIMEOUT_SECS,
    )
    if resp.status_code not in (200, 201):
        return _result(False, error=_http_error(resp))
    return _result(True, message_id=_chatsvc_message_id(resp))


def _chatsvc_message_id(resp: Any) -> str | None:
    """Best-effort id of the new message (VSE itself does not read it).

    chatsvc answers 201 with {"OriginalArrivalTime": <ms>}, which Teams uses as
    the message id; the Location header, when present, ends with the id.
    """
    try:
        data = resp.json() or {}
    except Exception:
        data = {}
    if isinstance(data, dict):
        for key in ("id", "messageId", "OriginalArrivalTime"):
            if data.get(key):
                return str(data[key])
    location = str((getattr(resp, "headers", None) or {}).get("Location") or "")
    tail = location.rstrip("/").rsplit("/", 1)[-1]
    return tail or None


def _post_graph(token: str, team_id: str, thread_id: str, root_message_id: str, body_html: str) -> dict:
    import requests  # Imported lazily so the module loads without it.

    url = GRAPH_REPLY_URL.format(team_id=team_id, thread_id=thread_id, root_message_id=root_message_id)
    resp = requests.post(
        url,
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        json={"body": {"contentType": "html", "content": body_html}},
        timeout=HTTP_TIMEOUT_SECS,
    )
    if resp.status_code not in (200, 201):
        return _result(False, error=_http_error(resp))
    try:
        message_id = (resp.json() or {}).get("id")
    except Exception:
        message_id = None
    return _result(True, message_id=str(message_id) if message_id else None)


def post_reply(channel: dict, root_message_id: str, text: str, *, disclosure: str | None) -> dict:
    """Post `text` as a threaded reply under `root_message_id` in the channel given by
    channel["team_id"] / channel["thread_id"] ONLY (no default channel, ever).
    Returns {"ok": bool, "message_id": str | None, "error": str | None}. Never raises."""
    try:
        team_id = _field(channel, "team_id")
        thread_id = _field(channel, "thread_id")
        root_id = str(root_message_id or "").strip()
        if not thread_id:
            return _result(False, error="channel has no thread_id")
        if not team_id:
            return _result(False, error="channel has no team_id")
        if not root_id:
            return _result(False, error="no root_message_id")
        for name, value in (("team_id", team_id), ("thread_id", thread_id), ("root_message_id", root_id)):
            if not _SAFE_ID.match(value):
                return _result(False, error=f"invalid {name}")
        if not str(text or "").strip():
            return _result(False, error="empty reply text")

        body_html = to_html(str(text), None if disclosure is None
                            else (str(disclosure).strip() or DEFAULT_DISCLOSURE))

        try:
            chatsvc_token, graph_token = _load_tokens()
        except Exception as exc:
            return _result(False, error=f"no Teams token: {type(exc).__name__}")

        # Graph first: it is Microsoft's documented API and the Teams web token
        # carries ChannelMessage.Send. chatsvc (internal) is only a fallback.
        result, path = None, ""
        if graph_token:
            result = _post_graph(graph_token, team_id, thread_id, root_id, body_html)
            path = "graph"
        # Fall back only when Graph refused the token (401/403): nothing was posted,
        # so a second attempt cannot double-post. Any other failure stops here.
        graph_auth_refused = result is not None and not result["ok"] and str(
            result["error"] or "").startswith(("HTTP 401", "HTTP 403"))
        if (result is None or graph_auth_refused) and chatsvc_token:
            graph_error = result["error"] if result else None
            result = _post_chatsvc(chatsvc_token, thread_id, root_id, body_html)
            path = "chatsvc"
            if not result["ok"] and graph_error:
                result["error"] = f"graph: {graph_error}; chatsvc: {result['error']}"
        if result is None:
            return _result(False, error="no Teams token available")

        if result["ok"]:
            logger.info("Teams reply posted via %s under %s", path, root_id)
        else:
            logger.warning("Teams reply via %s failed under %s: %s", path, root_id, result["error"])
        return result
    except Exception as exc:  # Never raise to the caller; never echo a token.
        logger.warning("Teams reply failed: %s", type(exc).__name__)
        return _result(False, error=f"post failed: {type(exc).__name__}")
