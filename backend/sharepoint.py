"""Upload answer files to a SharePoint folder for the 'virtual-support-engineer' app.

Only the documented Microsoft Graph v1.0 API is used:

- Resolve the folder from its URL: ``GET /shares/{share_id}/driveItem``, where
  ``share_id = "u!" + base64url(url)`` without padding. This accepts a folder
  URL copied from the browser address bar as well as a sharing link. The item
  must carry a ``folder`` facet; ``driveId = parentReference.driveId`` and
  ``itemId = id`` address it afterwards.
- Find or create the answer's subfolder: ``GET /drives/{driveId}/items/{itemId}:/{name}``
  reuses it when it exists, else ``POST /drives/{driveId}/items/{itemId}/children``
  creates it.
- Upload each file: ``PUT /drives/{driveId}/items/{subfolderId}:/{name}:/content``.
  This simple upload is used for files up to 4 MB; bigger files are refused
  (no upload session in this version).

Permission caveat: the token is the Graph token captured from the Teams web
client (``vendor.teams_auth.TeamsBearerProvider``). That token may not carry
SharePoint write permission on every tenant. ``check_folder`` exists so the UI
can test a channel's folder before a real answer depends on it: it proves the
token can reach the folder. It cannot prove write access without writing, so a
refusal can still come at the first upload. Either way a 401/403 is reported in
plain words, not as a bare status code.

A token is never logged, stored or returned. Error strings carry only an HTTP
status and a short Graph error code/message. ``check_folder`` and
``upload_files`` never raise.
"""

from __future__ import annotations

import base64
import logging
import re
from typing import Any
from urllib.parse import urlparse

try:
    from .db import DATA_DIR
except ImportError:  # Loaded as a standalone script file, not as a package.
    import sys
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from db import DATA_DIR  # type: ignore[no-redef]

logger = logging.getLogger(__name__)

GRAPH_URL = "https://graph.microsoft.com/v1.0"
HTTP_TIMEOUT_SECS = 30
MAX_UPLOAD_BYTES = 4 * 1024 * 1024
MAX_URL_LENGTH = 2048

PERMISSION_MESSAGE = (
    "SharePoint refused the Teams sign-in token for this folder. On some tenants "
    "the Teams web token has no SharePoint permission, so files cannot be read or "
    "uploaded there with it. Check that you can open the folder yourself, or pick "
    "another folder."
)

# A plain file name: no path, no spaces, nothing that changes the Graph URL.
_NAME = re.compile(r"^[A-Za-z0-9._-]{1,80}$")
# Graph drive and item ids ("b!...", "01ABC...") before they go into a URL.
_GRAPH_ID = re.compile(r"^[A-Za-z0-9!._-]+$")


class _GraphError(Exception):
    """A step failed; str(exc) is the short, token-free error text."""


def _folder_result(ok: bool = False, drive_id=None, item_id=None, web_url=None, error=None) -> dict:
    return {"ok": ok, "drive_id": drive_id, "item_id": item_id, "web_url": web_url, "error": error}


def _upload_result(name: str, ok: bool = False, web_url=None, error=None) -> dict:
    return {"name": name, "ok": ok, "web_url": web_url, "error": error}


# ── Validation ────────────────────────────────────────────────────────────


def share_id(url: str) -> str:
    """Graph share id for a URL: "u!" + unpadded base64url of the URL."""
    encoded = base64.urlsafe_b64encode(url.encode("utf-8")).decode("ascii")
    return "u!" + encoded.rstrip("=")


def validate_url(url: Any) -> str | None:
    """Return an error string for a URL that is not a SharePoint https URL, else None."""
    if not isinstance(url, str) or not url.strip():
        return "no SharePoint folder URL"
    url = url.strip()
    if len(url) > MAX_URL_LENGTH:
        return "SharePoint URL is too long"
    if any(ch.isspace() for ch in url):
        return "SharePoint URL must not contain spaces"
    parsed = urlparse(url)
    if parsed.scheme != "https":
        return "SharePoint URL must start with https://"
    if "@" in parsed.netloc:
        return "SharePoint URL must not contain a user name"
    host = (parsed.hostname or "").lower()
    if not host.endswith(".sharepoint.com") or host == ".sharepoint.com":
        return "SharePoint URL host must end with .sharepoint.com"
    return None


def _check_name(name: Any, what: str = "file name") -> str | None:
    if not isinstance(name, str) or not _NAME.match(name) or set(name) == {"."}:
        return f"invalid {what}: use only letters, digits, '.', '_' or '-' (max 80 characters, no path)"
    return None


def _check_file(item: Any) -> tuple[str, bytes | None, str | None]:
    """Return (name, data, error) for one {"name", "data"} entry."""
    if not isinstance(item, dict):
        return "", None, "file entry must be a dict with name and data"
    raw_name = item.get("name")
    name = raw_name[:200] if isinstance(raw_name, str) else ""
    error = _check_name(raw_name)
    if error:
        return name, None, error
    data = item.get("data")
    if not isinstance(data, (bytes, bytearray)):
        return name, None, "file data must be bytes"
    if len(data) > MAX_UPLOAD_BYTES:
        return name, None, (
            f"file is larger than 4 MB ({len(data)} bytes); "
            "upload sessions are not supported in this version"
        )
    return name, bytes(data), None


# ── Token and HTTP ────────────────────────────────────────────────────────


def _get_credential() -> dict:
    """Return the TeamsBearerProvider credential. May raise."""
    try:
        from .vendor.teams_auth import TeamsBearerProvider
    except ImportError:
        from vendor.teams_auth import TeamsBearerProvider  # type: ignore[no-redef]
    return TeamsBearerProvider(DATA_DIR).get_credential()


def _graph_token() -> str:
    try:
        cred = _get_credential() or {}
    except Exception as exc:
        raise _GraphError(f"no Microsoft sign-in token: {type(exc).__name__}") from None
    token = (cred.get("tokens") or {}).get("graph")
    if not token:
        raise _GraphError("no Microsoft Graph token: sign in to Teams first")
    return str(token)


def _scrub(text: str, token: str) -> str:
    text = " ".join(str(text).split())
    return text.replace(token, "[redacted]") if token else text


def _json(resp: Any) -> dict:
    try:
        data = resp.json()
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _http_error(resp: Any, token: str) -> str:
    """Short error text: HTTP status plus the Graph error code/message."""
    status = resp.status_code
    err = _json(resp).get("error")
    code = message = ""
    if isinstance(err, dict):
        code = str(err.get("code") or "")[:60]
        message = str(err.get("message") or "")[:160]
    if status in (401, 403):
        text = f"HTTP {status}" + (f" {code}" if code else "") + f": {PERMISSION_MESSAGE}"
    else:
        text = f"HTTP {status}" + (f": {code}" if code else "") + (f": {message}" if message else "")
    return _scrub(text, token)


def _request(method: str, url: str, token: str, **kwargs: Any) -> Any:
    import requests  # Imported lazily so the module loads without it.

    headers = {"Authorization": f"Bearer {token}", **kwargs.pop("headers", {})}
    send = {"get": requests.get, "post": requests.post, "put": requests.put}[method]
    try:
        return send(url, headers=headers, timeout=HTTP_TIMEOUT_SECS, **kwargs)
    except requests.Timeout:
        raise _GraphError(f"request timed out after {HTTP_TIMEOUT_SECS} s") from None
    except Exception as exc:
        raise _GraphError(f"request failed: {type(exc).__name__}") from None


def _graph_id(value: Any, what: str) -> str:
    if not isinstance(value, str) or not _GRAPH_ID.match(value):
        raise _GraphError(f"SharePoint returned no usable {what}")
    return value


# ── Graph steps ───────────────────────────────────────────────────────────


def _resolve(url: str, token: str) -> dict:
    resp = _request("get", f"{GRAPH_URL}/shares/{share_id(url)}/driveItem", token)
    if resp.status_code != 200:
        raise _GraphError(_http_error(resp, token))
    item = _json(resp)
    if not isinstance(item.get("folder"), dict):
        raise _GraphError("the SharePoint URL points to a file, not a folder")
    drive_id = _graph_id((item.get("parentReference") or {}).get("driveId"), "drive id")
    item_id = _graph_id(item.get("id"), "folder id")
    web_url = item.get("webUrl") if isinstance(item.get("webUrl"), str) else None
    return {"drive_id": drive_id, "item_id": item_id, "web_url": web_url}


def _ensure_subfolder(drive_id: str, item_id: str, name: str, token: str) -> str:
    """Return the id of <folder>/<name>, creating it when it does not exist."""
    base = f"{GRAPH_URL}/drives/{drive_id}/items/{item_id}"
    resp = _request("get", f"{base}:/{name}", token)
    if resp.status_code == 200:
        found = _json(resp)
        if not isinstance(found.get("folder"), dict):
            raise _GraphError(f"'{name}' exists in the SharePoint folder but is not a folder")
        return _graph_id(found.get("id"), "subfolder id")
    if resp.status_code != 404:
        raise _GraphError(_http_error(resp, token))
    body = {"name": name, "folder": {}, "@microsoft.graph.conflictBehavior": "replace"}
    resp = _request("post", f"{base}/children", token, json=body)
    if resp.status_code not in (200, 201):
        raise _GraphError(_http_error(resp, token))
    return _graph_id(_json(resp).get("id"), "subfolder id")


def _upload_one(drive_id: str, folder_id: str, name: str, data: bytes, token: str) -> dict:
    url = f"{GRAPH_URL}/drives/{drive_id}/items/{folder_id}:/{name}:/content"
    try:
        resp = _request("put", url, token, data=data, headers={"Content-Type": "application/octet-stream"})
        if resp.status_code not in (200, 201):
            return _upload_result(name, error=_http_error(resp, token))
    except _GraphError as exc:
        return _upload_result(name, error=str(exc))
    web_url = _json(resp).get("webUrl")
    return _upload_result(name, ok=True, web_url=web_url if isinstance(web_url, str) else None)


# ── Public API ────────────────────────────────────────────────────────────


def check_folder(sharepoint_url: str) -> dict:
    """Resolve the folder; {"ok", "drive_id", "item_id", "web_url", "error"}. Never raises."""
    try:
        error = validate_url(sharepoint_url)
        if error:
            return _folder_result(error=error)
        token = _graph_token()
        return _folder_result(ok=True, **_resolve(sharepoint_url.strip(), token))
    except _GraphError as exc:
        logger.info("SharePoint folder check failed: %s", exc)
        return _folder_result(error=str(exc))
    except Exception as exc:  # Never raise to the caller; never echo a token.
        logger.warning("SharePoint folder check failed: %s", type(exc).__name__)
        return _folder_result(error=f"SharePoint check failed: {type(exc).__name__}")


def upload_files(sharepoint_url: str, files: list[dict], *, subfolder: str) -> list[dict]:
    """Upload each {"name", "data": bytes} into <folder>/<subfolder>/.
    Returns one {"name", "ok", "web_url", "error"} per file. Never raises."""
    try:
        entries = [_check_file(item) for item in list(files or [])]
    except Exception:
        return []
    results: list[dict | None] = [
        _upload_result(name, error=error) if error else None for name, _data, error in entries
    ]
    pending = [i for i, result in enumerate(results) if result is None]
    if not pending:
        return results  # type: ignore[return-value]

    def fail_pending(error: str) -> list[dict]:
        for i in pending:
            if results[i] is None:  # Keep results of files already uploaded.
                results[i] = _upload_result(entries[i][0], error=error)
        return results  # type: ignore[return-value]

    try:
        error = validate_url(sharepoint_url) or _check_name(subfolder, "subfolder name")
        if error:
            return fail_pending(error)
        token = _graph_token()
        folder = _resolve(sharepoint_url.strip(), token)
        folder_id = _ensure_subfolder(folder["drive_id"], folder["item_id"], subfolder, token)
        for i in pending:
            name, data, _error = entries[i]
            results[i] = _upload_one(folder["drive_id"], folder_id, name, data or b"", token)
    except _GraphError as exc:
        logger.info("SharePoint upload failed: %s", exc)
        return fail_pending(str(exc))
    except Exception as exc:  # Never raise to the caller; never echo a token.
        logger.warning("SharePoint upload failed: %s", type(exc).__name__)
        return fail_pending(f"upload failed: {type(exc).__name__}")

    done = sum(1 for r in results if r and r["ok"])
    logger.info("SharePoint upload into %s: %d ok, %d failed", subfolder, done, len(results) - done)
    return results  # type: ignore[return-value]
