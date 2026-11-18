"""Self-contained Microsoft Teams bearer-token capture (browser-login auth).

Provenance
----------
Adapted from an earlier application integration for browser-login Teams auth.
The module remains self-contained: bearer capture, real-Chrome CDP support,
and the intentionally unused cookie-database stub need no source-project import.
Tenant selection comes from private runtime configuration. The Microsoft Teams
web client identifier is public application metadata, not a tenant identifier.

Capture order (``TeamsBearerProvider.get_credential``)
------------------------------------------------------
1. Saved token file in ``storage_dir``.
2. Chrome cookie DB (stubbed: always misses).
3. Fast Azure AD ``prompt=none`` acquisition from saved SSO cookies (~3 s).
4. Silent headless renewal, then interactive capture: real Chrome via CDP,
   then headed Playwright Chromium.  ``Authorization: Bearer`` request headers
   are intercepted.

SECURITY HARDENING vs source
----------------------------
The source wrote the bearer-token file and the Microsoft SSO-session cookie
file as plain JSON with default permissions (typically 0644, readable by
every local user).  Here every token / SSO-session write goes through
``_write_secret_file``, which creates the file 0600 and calls
``os.chmod(path, 0o600)`` right after the write.  New storage directories
are created 0700.

Other changes vs source
-----------------------
- ``launch_cdp_chrome``: an exception raised by the caller inside the
  ``with`` block while attached to an existing CDP Chrome no longer triggers
  a second Chrome launch (the source's generator yielded twice).
- Attaching to an already-running CDP Chrome opens a new tab instead of
  navigating the user's first tab away.
- ``_wait_for_graph_token``: an expired / rejected Graph token is dropped so
  the next fresh one can be captured (the source kept the first one forever).
- Debug logs no longer include the Azure AD redirect URL fragment, which
  carries the access token.

Runtime notes
-------------
- Playwright is OPTIONAL: importing this module never requires it; every
  capture path returns ``None`` when it is missing.  ``requests`` is required.
- Playwright's sync API cannot run on an asyncio event-loop thread: call
  these methods from a worker thread (e.g. ``asyncio.to_thread``).
- ``CDP_PORT_ENV`` (``TEAMS_AUTH_CDP_PORT``, falling back to the source's
  legacy compatibility variable) names a preferred existing CDP Chrome port to attach to.
"""

from __future__ import annotations

import base64
import importlib.util
import json
import logging
import os
import platform
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import unquote, urlsplit

import requests

logger = logging.getLogger(__name__)

# ── Runtime tenant configuration ─────────────────────────────────────────


def _configured_tenant_id() -> str:
    """Read a tenant from a deployment override; never assume an organization."""
    value = os.environ.get("M365_TENANT_ID", "").strip()
    if not value:
        configured_path = os.environ.get("KIRO_CREW_PRIVATE_CONFIG")
        config = (Path(configured_path).expanduser() if configured_path else
                  Path.home() / ".config/kiro-crew/private-integrations.json")
        try:
            data = json.loads(config.read_text(encoding="utf-8"))
            account = data.get("m365", {}) if isinstance(data, dict) else {}
            value = account.get("tenant_id", "") if isinstance(account, dict) else ""
        except (OSError, ValueError):
            value = ""
    value = value.strip() if isinstance(value, str) else ""
    # A tenant GUID, verified domain, or explicitly configured Microsoft alias
    # is one URL path segment. Reject URL/path injection rather than guessing.
    return value if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]{0,252}", value) else ""


DEFAULT_TENANT_ID = _configured_tenant_id()


def _require_tenant_id() -> str:
    if not DEFAULT_TENANT_ID:
        raise RuntimeError("Configure M365_TENANT_ID or private m365.tenant_id before acquiring new Teams credentials.")
    return DEFAULT_TENANT_ID


# Teams Web Client client_id: a public Microsoft client_id with Graph
# permissions. No app registration needed.
TEAMS_WEB_CLIENT_ID = "5e3ce6c0-2b1f-4285-8d4b-75ee78787346"

SERVICE_NAME = "teams"
TEAMS_LOGIN_URL = "https://teams.microsoft.com/_#/apps"
TOKEN_DOMAINS: dict[str, str] = {
    "graph": "graph.microsoft.com",
    "teams": "teams.microsoft.com",
    "teams_live": "teams.live.com",
}
VALIDITY_PROBE = "GET https://graph.microsoft.com/v1.0/me"

# Azure AD resources requested by the fast prompt=none path.
TEAMS_RESOURCES: tuple[tuple[str, str], ...] = (
    ("graph", "https://graph.microsoft.com"),
    ("teams", "https://api.spaces.skype.com"),
    # chatsvc (internal Teams messaging) wants the ic3 audience, not spaces.skype.
    ("chatsvc", "https://ic3.teams.office.com"),
)

CDP_PORT_ENV = "TEAMS_AUTH_CDP_PORT"
_LEGACY_CDP_PORT_ENV = "HAAL_CDP_PORT"

_GRAPH_ME_URL = "https://graph.microsoft.com/v1.0/me"
_WINDOWS_CHROME_PATH = r"C:\Program Files\Google\Chrome\Application\chrome.exe"
_TOKEN_FILE = "teams_bearer.json"
_SSO_SESSION_FILE = "microsoft_sso_session.json"
_SSO_DOMAINS = ("login.microsoftonline.com", "login.live.com", "login.windows.net")
_SSO_SESSION_MAX_AGE_DAYS = 90
_DEFAULT_COOLDOWN_S = 300
_MAX_COOLDOWN_S = 3600
_DEFAULT_CDP_PORTS = (9222, 9223, 9224, 9225, 9226, 9230, 9333, 9340)
_HIDE_WEBDRIVER_JS = "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})"

# Auth cooldown state (prevents rapid re-auth loops), keyed by storage dir.
_last_auth_time: dict[str, datetime] = {}
_auth_cooldown: dict[str, int] = {}


def _user(msg: str) -> None:
    """Print to stderr so interactive login is visible without logging config."""
    print(f"[teams-auth] {msg}", file=sys.stderr, flush=True)
    logger.info(msg)


# ── Secret file writes (0600 hardening) ───────────────────────────────────


def _write_secret_file(path: Path, text: str) -> None:
    """Write ``text`` to ``path`` readable by the owner only.

    SECURITY HARDENING vs source: the earlier integration used
    ``Path.write_text`` with default permissions, leaving bearer tokens and
    SSO cookies world-readable.  The file is created 0600, its mode is reset
    to 0600 BEFORE the content lands (covers a pre-existing 0644 file), and
    ``os.chmod(path, 0o600)`` runs right after the write.
    """
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        if hasattr(os, "fchmod"):  # POSIX only
            os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fd = -1  # now owned by fh
            fh.write(text)
    finally:
        if fd != -1:
            os.close(fd)
    os.chmod(path, 0o600)  # hardening: owner read/write only


def _make_private_dir(path: Path) -> None:
    """Create ``path`` (0700 when newly created; existing dirs are untouched)."""
    path.mkdir(mode=0o700, parents=True, exist_ok=True)


# ── JWT / Graph helpers ───────────────────────────────────────────────────


def _decode_jwt_expiration(token: str) -> int:
    """Return the JWT ``exp`` claim (Unix seconds), or 0 if undecodable."""
    try:
        parts = token.split(".")
        if len(parts) != 3:
            return 0
        payload = parts[1]
        payload += "=" * (-len(payload) % 4)
        claims = json.loads(base64.urlsafe_b64decode(payload))
        return int(claims.get("exp", 0) or 0)
    except Exception:
        return 0


def _is_jwt_expired(token: str) -> bool:
    """True if the JWT is expired or cannot be decoded (no HTTP call)."""
    exp = _decode_jwt_expiration(token)
    if not exp:
        return True
    return time.time() >= exp


def _test_graph_token(token: str) -> bool:
    """True if the token is accepted by Graph ``/me``."""
    try:
        r = requests.get(
            _GRAPH_ME_URL,
            headers={"Authorization": f"Bearer {token}"},
            timeout=15,
        )
        return r.status_code == 200
    except Exception:
        return False


def _utc_now_naive() -> datetime:
    """UTC now as a naive datetime (matches stored ``expires_at`` format)."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _parse_fragment_or_query(url: str) -> dict[str, str]:
    if "#" in url:
        part = url.split("#", 1)[1]
    elif "?" in url:
        part = url.split("?", 1)[1]
    else:
        return {}
    return dict(p.split("=", 1) for p in part.split("&") if "=" in p)


# ── Chrome cookie DB compatibility stub ───────────────────────────────


def read_chrome_cookies(
    domains: list[str],
    *,
    cookie_db_path: Path | str | None = None,
) -> dict[str, str]:
    """STUB: always returns ``{}``.

    The source decrypted Chrome's SQLite cookie DB (macOS Keychain, Windows
    DPAPI, Linux libsecret + ``cryptography``).  Teams bearer tokens are not
    stored there (they live in the SPA's session/local storage and network
    headers), so for Teams this step only ever missed; porting it would add a
    Keychain prompt and a ``cryptography`` dependency for no token.  Tokens
    come from CDP / SSO network capture instead.  Signature kept so a real
    implementation can be dropped in later.
    """
    return {}


# ── Real Chrome via CDP ───────────────────────────────────────────────


class CdpChromeError(RuntimeError):
    """Raised when real Chrome cannot be launched or CDP attach fails."""


def find_chrome_executable() -> Path | None:
    """Locate a system Chrome/Chromium/Edge binary suitable for CDP launch."""
    system = platform.system()

    if system == "Darwin":
        for path in (
            Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
            Path("/Applications/Chromium.app/Contents/MacOS/Chromium"),
            Path.home() / "Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        ):
            if path.exists():
                return path
        return None

    if system == "Windows":
        local = os.environ.get("LOCALAPPDATA", "")
        program_files = os.environ.get("PROGRAMFILES", r"C:\Program Files")
        program_files_x86 = os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)")
        candidates = [
            Path(program_files) / "Google/Chrome/Application/chrome.exe",
            Path(program_files_x86) / "Google/Chrome/Application/chrome.exe",
            Path(local) / "Google/Chrome/Application/chrome.exe" if local else None,
            Path(program_files) / "Microsoft/Edge/Application/msedge.exe",
            Path(program_files_x86) / "Microsoft/Edge/Application/msedge.exe",
        ]
        for path in candidates:
            if path and path.exists():
                return path
        return None

    for name in (
        "google-chrome",
        "google-chrome-stable",
        "chromium-browser",
        "chromium",
        "microsoft-edge",
    ):
        found = shutil.which(name)
        if found:
            return Path(found)
    return None


def _port_is_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind(("127.0.0.1", port))
        except OSError:
            return False
    return True


def _pick_port(preferred: int | None = None) -> int:
    if preferred is not None and _port_is_free(preferred):
        return preferred
    for port in _DEFAULT_CDP_PORTS:
        if port != preferred and _port_is_free(port):
            return port
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _cdp_version(port: int, timeout_s: float = 1.0) -> dict | None:
    url = f"http://127.0.0.1:{port}/json/version"
    try:
        with urllib.request.urlopen(url, timeout=timeout_s) as resp:
            if resp.status == 200:
                return json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return None
    return None


def discover_cdp_ports(ports: tuple[int, ...] | None = None) -> list[int]:
    """Return local ports already exposing a (non-headless) Chrome CDP endpoint."""
    found: list[int] = []
    for port in ports or _DEFAULT_CDP_PORTS:
        info = _cdp_version(port)
        if not info:
            continue
        if "headless_shell" in str(info.get("Browser", "")).lower():
            logger.debug("Skipping headless CDP on port %s", port)
            continue
        found.append(port)
    return found


def bring_chrome_to_front() -> None:
    """Best-effort: raise Google Chrome on macOS so the user sees the SSO window."""
    if platform.system() != "Darwin":
        return
    try:
        subprocess.run(
            ["osascript", "-e", 'tell application "Google Chrome" to activate'],
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
        )
    except Exception as exc:
        logger.debug("Could not activate Chrome: %s", exc)


def _wait_for_cdp(port: int, timeout_s: float = 30.0) -> None:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        if _cdp_version(port):
            return
        time.sleep(0.25)
    raise CdpChromeError(f"Chrome CDP endpoint did not become ready on port {port}")


# ── raw CDP (no Playwright) ──────────────────────────────────────────────
#
# The gateway venv has no Playwright. Like the Confluence Publisher app, this
# path drives a real Chrome over the DevTools protocol with plain HTTP +
# ``websockets``: a dedicated Chrome profile keeps the Microsoft SSO session,
# and the Azure AD implicit-flow redirect (``#access_token=...``) is read from
# the tab's navigation events. The token never leaves this process.

_RAW_CDP_PORT = 9341


def _raw_cdp_port() -> int:
    raw = os.environ.get(CDP_PORT_ENV, "").strip()
    return int(raw) if raw.isdigit() else _RAW_CDP_PORT


def _authorize_url(resource: str, *, interactive: bool) -> str:
    url = (
        f"https://login.microsoftonline.com/{_require_tenant_id()}/oauth2/authorize"
        f"?client_id={TEAMS_WEB_CLIENT_ID}"
        f"&response_type=token"
        f"&resource={resource}"
        f"&redirect_uri=https://teams.microsoft.com/"
    )
    return url if interactive else url + "&prompt=none"


def _cdp_json(port: int, path: str, method: str = "GET", timeout: float = 5.0) -> Any:
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        body = resp.read().decode("utf-8")
    try:
        return json.loads(body)
    except ValueError:
        return body


def _launch_raw_cdp_chrome(port: int, profile_dir: Path, *, headless: bool) -> subprocess.Popen:
    chrome = find_chrome_executable()
    if chrome is None:
        raise CdpChromeError("no Google Chrome / Chromium / Edge found on this machine")
    _make_private_dir(profile_dir)
    args = [
        str(chrome),
        f"--remote-debugging-port={port}",
        f"--user-data-dir={profile_dir}",
        "--no-first-run",
        "--no-default-browser-check",
    ]
    if headless:
        args.append("--headless=new")
    args.append("about:blank")
    proc = subprocess.Popen(
        args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True
    )
    _wait_for_cdp(port, timeout_s=30.0)
    return proc


#: Why the last raw-CDP authorize attempt gave no token, for the status page and
#: the poll summary. Holds an Azure AD error code / AADSTS line or "timeout" plus
#: the host+path of the last page, never a token or a query string.
LAST_CDP_FAILURE: dict[str, str] = {}


def _safe_page(url: str) -> str:
    try:
        parts = urlsplit(url)
        return f"{parts.netloc}{parts.path}"[:120]
    except Exception:
        return ""


def _raw_cdp_grab_token(port: int, url: str, timeout_s: float) -> str | None:
    """Open ``url`` in a new tab and return the access_token from its redirect.

    Returns None on an Azure AD ``error=`` redirect (e.g. login_required for
    prompt=none) or when the deadline passes. The tab is always closed.
    """
    import asyncio

    import websockets  # present in the gateway venv; only needed here

    target = _cdp_json(port, "/json/new?about:blank", method="PUT")
    if not isinstance(target, dict) or "webSocketDebuggerUrl" not in target:
        raise CdpChromeError("Chrome did not open a new tab over CDP")

    async def _go() -> str | None:
        async with websockets.connect(target["webSocketDebuggerUrl"], max_size=16 * 1024 * 1024) as ws:
            await ws.send(json.dumps({"id": 1, "method": "Page.enable"}))
            await ws.send(json.dumps({"id": 2, "method": "Page.navigate", "params": {"url": url}}))
            deadline = time.time() + timeout_s
            last_page = ""
            while time.time() < deadline:
                try:
                    raw = await asyncio.wait_for(ws.recv(), timeout=1.0)
                except asyncio.TimeoutError:
                    continue
                msg = json.loads(raw)
                method = msg.get("method")
                if method == "Page.frameNavigated":
                    frame = msg.get("params", {}).get("frame", {})
                    if frame.get("parentId"):
                        continue
                    page_url = frame.get("url", "")
                    frag = frame.get("urlFragment", "") or ""
                    full = page_url + (frag if frag.startswith("#") or not frag else "#" + frag)
                elif method == "Page.navigatedWithinDocument":
                    full = msg.get("params", {}).get("url", "")
                else:
                    continue
                if not full.startswith("https://teams.microsoft.com"):
                    last_page = _safe_page(full) or last_page
                    continue
                params = _parse_fragment_or_query(full)
                tok = params.get("access_token")
                if tok:
                    return unquote(tok)
                if "error" in params:
                    desc = unquote(str(params.get("error_description") or "")).replace("+", " ")
                    LAST_CDP_FAILURE.clear()
                    LAST_CDP_FAILURE.update(error=str(params.get("error"))[:60],
                                            description=desc.split("\r")[0].split("\n")[0][:200])
                    logger.warning("teams auth: Azure AD refused the silent sign-in: %s %s",
                                   LAST_CDP_FAILURE["error"], LAST_CDP_FAILURE["description"])
                    return None
        LAST_CDP_FAILURE.clear()
        LAST_CDP_FAILURE.update(error="timeout",
                                description=f"no token within {int(timeout_s)} s; last page {last_page or 'none'}")
        logger.warning("teams auth: silent sign-in timed out (last page %s)", last_page or "none")
        return None

    try:
        return asyncio.run(_go())
    finally:
        try:
            _cdp_json(port, f"/json/close/{target.get('id', '')}")
        except Exception:
            pass


@dataclass
class CdpChromeSession:
    """Live CDP session attached to Chrome (launched by us or pre-existing)."""

    browser: Any
    context: Any
    page: Any
    port: int
    chrome_path: Path | None
    user_data_dir: Path | None
    _playwright: Any
    _proc: subprocess.Popen | None
    owns_process: bool = True

    def close(self) -> None:
        """Detach Playwright; terminate Chrome only if we launched it."""
        try:
            self.browser.close()  # over CDP this disconnects, it does not quit Chrome
        except Exception:
            pass
        try:
            self._playwright.stop()
        except Exception:
            pass
        if self.owns_process and self._proc is not None and self._proc.poll() is None:
            self._proc.terminate()
            try:
                self._proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self._proc.kill()
                try:
                    self._proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    pass


def _open_session(
    *,
    port: int,
    url: str,
    playwright: Any,
    chrome_path: Path | None,
    user_data_dir: Path | None,
    proc: subprocess.Popen | None,
    owns_process: bool,
) -> CdpChromeSession:
    browser = playwright.chromium.connect_over_cdp(f"http://127.0.0.1:{port}")
    if not browser.contexts:
        raise CdpChromeError("Chrome CDP connected but no browser contexts are available")
    context = browser.contexts[0]
    # A Chrome we did not launch is the user's: open a new tab rather than
    # navigating their first tab away (source reused pages[0] in both cases).
    if owns_process and context.pages:
        page = context.pages[0]
    else:
        page = context.new_page()
    try:
        page.add_init_script(_HIDE_WEBDRIVER_JS)
    except Exception:
        pass
    try:
        page.goto(url, wait_until="commit", timeout=60_000)
    except Exception as exc:
        logger.debug("CDP goto warning: %s", exc)
    bring_chrome_to_front()
    return CdpChromeSession(
        browser=browser,
        context=context,
        page=page,
        port=port,
        chrome_path=chrome_path,
        user_data_dir=user_data_dir,
        _playwright=playwright,
        _proc=proc,
        owns_process=owns_process,
    )


@contextmanager
def connect_cdp_chrome(*, url: str, port: int | None = None) -> Iterator[CdpChromeSession]:
    """Attach to an already-running Chrome with remote debugging (never kills it)."""
    from playwright.sync_api import sync_playwright  # optional dependency

    ports = [port] if port is not None else discover_cdp_ports()
    if not ports:
        raise CdpChromeError(
            "No existing Chrome CDP endpoint found. Launch Chrome with "
            "--remote-debugging-port=9222 or use launch_cdp_chrome()."
        )
    chosen = ports[0]
    info = _cdp_version(chosen) or {}
    _user(
        f"Attaching to existing Chrome CDP on port {chosen} "
        f"({info.get('Browser', 'Chrome')}). Complete SSO in that window if prompted."
    )
    bring_chrome_to_front()

    playwright = sync_playwright().start()
    session: CdpChromeSession | None = None
    try:
        session = _open_session(
            port=chosen,
            url=url,
            playwright=playwright,
            chrome_path=None,
            user_data_dir=None,
            proc=None,
            owns_process=False,
        )
        yield session
    finally:
        if session is not None:
            session.close()
        else:
            try:
                playwright.stop()
            except Exception:
                pass


def _preferred_cdp_port_from_env() -> int | None:
    raw = os.environ.get(CDP_PORT_ENV) or os.environ.get(_LEGACY_CDP_PORT_ENV) or ""
    return int(raw) if raw.isdigit() else None


@contextmanager
def launch_cdp_chrome(
    *,
    url: str,
    user_data_dir: str | Path,
    port: int | None = None,
    chrome_path: str | Path | None = None,
    extra_args: list[str] | None = None,
    prefer_existing: bool = True,
) -> Iterator[CdpChromeSession]:
    """Launch system Chrome with remote debugging and yield a Playwright session.

    Args:
        url: Initial URL opened in Chrome (SSO / app login page).
        user_data_dir: Dedicated profile directory (never the user's everyday
            Chrome profile, which would require quitting Chrome).
        port: Preferred remote-debugging port; a free port is chosen if busy.
        chrome_path: Explicit Chrome binary; auto-detected otherwise.
        extra_args: Extra Chrome CLI flags.
        prefer_existing: Attach to an already-open CDP Chrome first.

    Raises:
        CdpChromeError: Chrome missing, failed to start, or CDP attach failed.
        ImportError: Playwright is not installed.
    """
    from playwright.sync_api import sync_playwright  # optional dependency

    # 1) Reuse an existing visible CDP Chrome when possible.  Only the ATTACH
    # is guarded: an exception from the caller's block must propagate, not
    # fall through to a second launch (source bug: generator yielded twice).
    if prefer_existing:
        try_ports = discover_cdp_ports()
        env_port = _preferred_cdp_port_from_env()
        if env_port is not None:
            try_ports = [env_port] + [p for p in try_ports if p != env_port]
        if try_ports:
            stack = ExitStack()
            try:
                attached = stack.enter_context(connect_cdp_chrome(url=url, port=try_ports[0]))
            except Exception as exc:
                stack.close()
                logger.info("Could not attach to existing CDP (%s), launching a new Chrome", exc)
            else:
                with stack:
                    yield attached
                return

    # 2) Launch a dedicated, visible Chrome.
    resolved_chrome = Path(chrome_path) if chrome_path else find_chrome_executable()
    if not resolved_chrome or not resolved_chrome.exists():
        raise CdpChromeError(
            "Google Chrome not found. Install Chrome or pass chrome_path "
            "to use CDP-based corporate SSO login."
        )

    profile_dir = Path(user_data_dir)
    _make_private_dir(profile_dir)
    chosen_port = _pick_port(port)
    if port is not None and chosen_port != port:
        _user(f"Preferred CDP port {port} is busy, launching Chrome on free port {chosen_port}.")

    args = [
        str(resolved_chrome),
        f"--remote-debugging-port={chosen_port}",
        f"--user-data-dir={profile_dir}",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-blink-features=AutomationControlled",
        "--start-maximized",
        *(extra_args or []),
        url,
    ]
    _user(
        f"Launching visible Google Chrome for SSO (port={chosen_port}). "
        "Complete Touch ID / authenticator in that window."
    )
    proc = subprocess.Popen(
        args,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )

    session: CdpChromeSession | None = None
    try:
        _wait_for_cdp(chosen_port)
        bring_chrome_to_front()
        playwright = sync_playwright().start()
        try:
            session = _open_session(
                port=chosen_port,
                url=url,
                playwright=playwright,
                chrome_path=resolved_chrome,
                user_data_dir=profile_dir,
                proc=proc,
                owns_process=True,
            )
        except Exception:
            try:
                playwright.stop()
            except Exception:
                pass
            raise
        yield session
    finally:
        if session is not None:
            session.close()
        elif proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()


# ── Provider ──────────────────────────────────────────────────────────────


class TeamsBearerProvider:
    """Teams / Microsoft Graph bearer-token provider.

    Credential shape::

        {"token": "<graph bearer>", "tokens": {"graph": ..., "teams": ...},
         "source": "...", "retrieved_at": "<local iso>", "expires_at": "<utc iso>"}

    ``token`` is always the Graph token when one was captured (consumers call
    Graph endpoints).  Files in ``storage_dir``: ``teams_bearer.json``,
    ``microsoft_sso_session.json`` (both 0600), ``chrome_cdp_profile/`` and
    ``browser_profile/``.
    """

    service_name = SERVICE_NAME

    def __init__(self, storage_dir: str | Path) -> None:
        self._storage_dir = Path(storage_dir).expanduser()
        _make_private_dir(self._storage_dir)
        self._cooldown_key = str(self._storage_dir.resolve())

    # ── paths ────────────────────────────────────────────────────────────

    @property
    def _token_file(self) -> Path:
        return self._storage_dir / _TOKEN_FILE

    @property
    def _sso_session_file(self) -> Path:
        return self._storage_dir / _SSO_SESSION_FILE

    @property
    def _browser_profile_dir(self) -> Path:
        """Persistent profile for silent renewal (caches Teams JS bundles)."""
        return self._storage_dir / "browser_profile"

    @property
    def _cdp_profile_dir(self) -> Path:
        """Dedicated Chrome profile for CDP interactive SSO (not the user's)."""
        return self._storage_dir / "chrome_cdp_profile"

    # ── public API ───────────────────────────────────────────────────────

    def get_credential(self, *, interactive: bool = False) -> dict:
        """Return a valid Teams bearer credential.

        Order: saved file -> Chrome cookie DB (stub) -> fast Azure AD
        prompt=none -> browser capture (silent, then CDP Chrome, then headed
        Chromium).  An auth cooldown with exponential backoff (5 min to 1 h)
        prevents rapid re-auth loops.

        Raises:
            RuntimeError: no valid token could be obtained.
        """
        key = self._cooldown_key
        last_auth = _last_auth_time.get(key)
        cooldown = _auth_cooldown.get(key, _DEFAULT_COOLDOWN_S)
        if last_auth:
            elapsed = (datetime.now() - last_auth).total_seconds()
            if elapsed < cooldown:
                logger.debug(
                    "%s: in auth cooldown (%d s remaining), using cached token",
                    self.service_name,
                    int(cooldown - elapsed),
                )
                cached = self._load_saved()
                if cached:
                    return cached

        # Step 1: saved file
        cred = self._load_saved()
        if cred and self.probe_validity(cred):
            logger.debug("%s: saved token is valid", self.service_name)
            _auth_cooldown[key] = _DEFAULT_COOLDOWN_S
            return cred

        # New acquisition requires an explicit deployment tenant. A valid saved
        # credential above remains usable without changing its existing scope.
        _require_tenant_id()

        # Step 2: Chrome cookie DB (stubbed, kept for parity with the source)
        cred = self._load_from_chrome()
        if cred and self.probe_validity(cred):
            logger.info("%s: token from Chrome is valid", self.service_name)
            self._save(cred)
            _auth_cooldown[key] = _DEFAULT_COOLDOWN_S
            return cred

        # Step 3: fast Azure AD direct acquisition from saved SSO cookies
        cred = self._try_fast_token_acquisition()
        if cred and self.probe_validity(cred):
            logger.info("%s: token via fast Azure AD direct", self.service_name)
            self._save(cred)
            _last_auth_time[key] = datetime.now()
            _auth_cooldown[key] = _DEFAULT_COOLDOWN_S
            return cred

        # Step 3b: raw CDP Chrome, no Playwright (silent first, then visible sign-in)
        for attempt_interactive in ((False, True) if interactive else (False,)):
            cred = self._capture_via_raw_cdp(interactive=attempt_interactive)
            if cred and self.probe_validity(cred):
                logger.info("%s: token via raw CDP Chrome (%s)", self.service_name, cred.get("source"))
                self._save(cred)
                _last_auth_time[key] = datetime.now()
                _auth_cooldown[key] = _DEFAULT_COOLDOWN_S
                return cred

        # Step 4: browser capture (silent -> CDP Chrome -> headed Chromium)
        cred = self._capture_via_playwright() if interactive else None
        if cred and self.probe_validity(cred):
            logger.info("%s: token captured via browser (%s)", self.service_name, cred.get("source"))
            self._save(cred)
            _last_auth_time[key] = datetime.now()
            _auth_cooldown[key] = min(cooldown * 2, _MAX_COOLDOWN_S)
            return cred

        raise RuntimeError(
            f"Could not obtain a valid bearer token for '{self.service_name}'. "
            + ("All fallback methods exhausted." if interactive
               else "The saved sign-in expired and the silent renewal failed: "
                    "use Sign in to Teams on the Channels page.")
            + (f" Last reason: {LAST_CDP_FAILURE.get('error')}: {LAST_CDP_FAILURE.get('description')}"
               if LAST_CDP_FAILURE else "")
        )

    def probe_validity(self, credential: dict) -> bool:
        """True if the credential's Graph token still works.

        Checks ``expires_at`` first (expired or expiring within 1 min ->
        False), then ``VALIDITY_PROBE``.  401 -> False; other statuses,
        timeouts and network errors are treated as transient -> True.
        """
        token = self._get_probe_token_from_credential(credential)
        if not token:
            return False

        expires_at = credential.get("expires_at")
        if expires_at:
            try:
                exp_time = datetime.fromisoformat(expires_at)  # stored in UTC
                now = _utc_now_naive()
                if now >= exp_time:
                    logger.debug("%s: token expired at %s", self.service_name, expires_at)
                    return False
                if now >= exp_time - timedelta(minutes=1):
                    logger.debug("%s: token expiring soon (%s)", self.service_name, expires_at)
                    return False
            except Exception:
                logger.debug("%s: failed to parse expires_at %s", self.service_name, expires_at)

        method, _, probe_url = VALIDITY_PROBE.partition(" ")
        if not probe_url:
            method, probe_url = "GET", VALIDITY_PROBE
        try:
            resp = requests.request(
                method,
                probe_url,
                headers={"Authorization": f"Bearer {token}"},
                timeout=15,
            )
        except requests.Timeout:
            logger.debug("%s: probe timed out, assuming valid (transient)", self.service_name)
            return True
        except requests.RequestException as exc:
            logger.debug("%s: probe failed: %s, assuming valid (transient)", self.service_name, exc)
            return True
        if resp.status_code == 200:
            return True
        if resp.status_code == 401:
            logger.debug("%s: token rejected by server (401)", self.service_name)
            return False
        logger.debug(
            "%s: probe returned %s, assuming valid (transient)", self.service_name, resp.status_code
        )
        return True

    def refresh(self) -> dict:
        """Force-refresh: drop the saved token and run a VISIBLE interactive capture.

        Skips silent headless renewal (that path left users with no window).

        Raises:
            RuntimeError: no valid token could be obtained.
        """
        _require_tenant_id()  # Keep an existing saved credential if configuration is missing.
        self._delete_saved()

        cred = self._load_from_chrome()
        if cred and self.probe_validity(cred):
            self._save(cred)
            return cred

        cred = self._capture_via_playwright(_force_interactive=True)
        if cred and self.probe_validity(cred):
            self._save(cred)
            return cred

        raise RuntimeError(f"Could not refresh bearer token for '{self.service_name}'.")

    # ── token file ───────────────────────────────────────────────────────

    def _load_saved(self) -> dict | None:
        path = self._token_file
        if not path.exists():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and self._get_token_from_credential(data):
                return data
        except Exception as exc:
            logger.debug("%s: failed to load saved token: %s", self.service_name, exc)
        return None

    def _save(self, credential: dict) -> None:
        """Persist the credential with ``expires_at`` decoded from the JWT (0600)."""
        credential.setdefault("retrieved_at", time.strftime("%Y-%m-%dT%H:%M:%S"))
        token = credential.get("token")
        if token:
            exp = _decode_jwt_expiration(token)
            if exp:
                credential["expires_at"] = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(exp))
        # SECURITY HARDENING: _write_secret_file chmods the token file 0600.
        _write_secret_file(self._token_file, json.dumps(credential, indent=2))

    def _delete_saved(self) -> None:
        self._token_file.unlink(missing_ok=True)

    def _load_from_chrome(self) -> dict | None:
        """Best-effort token from the Chrome cookie DB (stub always misses)."""
        try:
            cookies = read_chrome_cookies(list(TOKEN_DOMAINS.values()))
        except Exception as exc:
            logger.debug("%s: Chrome token extraction failed: %s", self.service_name, exc)
            return None
        for name in ("access_token", "token", "auth_token", "bearer_token"):
            if name in cookies:
                return {"token": cookies[name], "source": "chrome"}
        return None

    # ── SSO session persistence ──────────────────────────────────────────

    def _save_sso_session(self, context: Any) -> int:
        """Save Microsoft SSO cookies from a browser context for silent renewal."""
        try:
            all_cookies = context.cookies()
        except Exception:
            return 0
        sso_cookies = [
            c for c in all_cookies if any(d in c.get("domain", "") for d in _SSO_DOMAINS)
        ]
        if not sso_cookies:
            return 0
        payload = {"cookies": sso_cookies, "saved_at": time.strftime("%Y-%m-%dT%H:%M:%S")}
        # SECURITY HARDENING: _write_secret_file chmods the SSO-session file 0600.
        _write_secret_file(self._sso_session_file, json.dumps(payload, indent=2))
        return len(sso_cookies)

    def _load_sso_session(self) -> list:
        """Saved SSO cookies, or ``[]`` when missing / older than 90 days."""
        if not self._sso_session_file.exists():
            return []
        try:
            data = json.loads(self._sso_session_file.read_text(encoding="utf-8"))
            saved_at = data.get("saved_at", "")
            if saved_at:
                age_days = (datetime.now() - datetime.fromisoformat(saved_at)).days
                if age_days > _SSO_SESSION_MAX_AGE_DAYS:
                    logger.info("%s: SSO session expired (>90 days)", self.service_name)
                    self._sso_session_file.unlink(missing_ok=True)
                    return []
            return data.get("cookies", [])
        except Exception:
            return []

    # ── fast Azure AD direct acquisition ─────────────────────────────────

    def _try_fast_token_acquisition(self) -> dict | None:
        """Get Graph + Teams tokens straight from Azure AD with ``prompt=none``.

        Uses saved SSO cookies in a headless browser instead of loading the
        heavy Teams SPA (~3 s instead of 60+ s).  Returns ``None`` when there
        are no SSO cookies, Playwright is missing, or Azure AD refuses.
        """
        sso_cookies = self._load_sso_session()
        if not sso_cookies:
            return None

        try:
            from playwright.sync_api import sync_playwright  # optional dependency
        except ImportError:
            return None

        try:
            logger.info("%s: trying fast Azure AD direct token acquisition...", self.service_name)
            captured: dict[str, str] = {}
            with sync_playwright() as p:
                launch_kwargs: dict[str, Any] = {
                    "headless": True,
                    "args": ["--disable-blink-features=AutomationControlled"],
                }
                if os.path.exists(_WINDOWS_CHROME_PATH):
                    launch_kwargs["executable_path"] = _WINDOWS_CHROME_PATH

                browser = p.chromium.launch(**launch_kwargs)
                context = browser.new_context()
                try:
                    context.add_cookies(sso_cookies)
                except Exception as exc:
                    logger.debug("%s: SSO cookie load warning: %s", self.service_name, exc)
                page = context.new_page()

                for key, resource in TEAMS_RESOURCES:
                    authorize_url = (
                        f"https://login.microsoftonline.com/{_require_tenant_id()}/oauth2/authorize"
                        f"?client_id={TEAMS_WEB_CLIENT_ID}"
                        f"&response_type=token"
                        f"&resource={resource}"
                        f"&prompt=none"
                        f"&redirect_uri=https://teams.microsoft.com/"
                    )
                    try:
                        page.goto(authorize_url, wait_until="domcontentloaded", timeout=15_000)
                    except Exception:
                        pass  # the redirect can time out; the URL is still readable

                    final_url = page.url
                    # Hardening: never log the fragment, it carries the access token.
                    logger.debug(
                        "%s: Azure AD redirect for %s: %s",
                        self.service_name,
                        key,
                        final_url.split("#", 1)[0][:100],
                    )
                    token = None
                    if "#" in final_url:
                        token = _parse_fragment_or_query(final_url).get("access_token")
                        if token:
                            token = unquote(token)

                    if token and not _is_jwt_expired(token):
                        captured[key] = token
                        logger.info("%s: acquired %s token via Azure AD direct", self.service_name, key)
                    elif "error=" in final_url:
                        error = _parse_fragment_or_query(final_url).get("error", "unknown")
                        logger.debug("%s: fast acquisition error for %s: %s", self.service_name, key, error)

                context.close()
                browser.close()
        except Exception as exc:
            logger.debug("%s: fast token acquisition exception: %s", self.service_name, exc)
            return None

        if "graph" not in captured:
            logger.info("%s: fast acquisition failed, falling back to page load", self.service_name)
            return None

        # The Teams (skype) token also serves the csa/chatsvc/mt APIs.
        teams_tok = captured.get("teams")
        if teams_tok:
            for k in ("csa", "chatsvc", "mt"):
                captured.setdefault(k, teams_tok)

        graph_token = captured["graph"]
        result: dict[str, Any] = {
            "token": graph_token,
            "tokens": captured,
            "source": "azure_ad_direct",
            "retrieved_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        }
        exp = _decode_jwt_expiration(graph_token)
        if exp:
            result["expires_at"] = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(exp))
        logger.info(
            "%s: fast Azure AD acquisition succeeded (tokens: %s)",
            self.service_name,
            list(captured.keys()),
        )
        return result

    # ── browser capture ──────────────────────────────────────────────────

    @staticmethod
    def _make_token_request_handler(captured: dict[str, str]) -> Any:
        """Playwright ``request`` listener that fills ``captured`` from Bearer headers."""
        # Teams serves several bearer tokens from teams.microsoft.com,
        # differentiated only by path: match those first so they do not all
        # collapse into the "teams" key.
        teams_path_keys = {
            "/api/chatsvc/": "chatsvc",
            "/api/csa/": "csa",
            "/api/mt/": "mt",
        }

        def on_request(request: Any) -> None:
            auth_header = request.headers.get("authorization", "")
            if not auth_header.startswith("Bearer "):
                return
            tok = auth_header[7:]
            url = request.url
            if "teams.microsoft.com" in url:
                for path_prefix, key in teams_path_keys.items():
                    if path_prefix in url and key not in captured:
                        captured[key] = tok
                        return
            for key, domain in TOKEN_DOMAINS.items():
                if domain in url and key not in captured:
                    captured[key] = tok

        return on_request

    def _wait_for_graph_token(
        self,
        page: Any,
        captured: dict[str, str],
        *,
        silent_renewal: bool,
        max_wait_s: int | None = None,
    ) -> bool:
        """Poll (1 s steps) until a Graph token is captured AND accepted by Graph.

        An expired or rejected Graph token is dropped from ``captured`` so the
        request listener can capture the next fresh one; each distinct token
        is HTTP-tested at most once.
        """
        if max_wait_s is None:
            # Silent headless must fail fast so a visible Chrome can open.
            max_wait_s = 20 if silent_renewal else 180
        logger.info(
            "%s: waiting for token capture (up to %d s, %s)...",
            self.service_name,
            max_wait_s,
            "silent/headless" if silent_renewal else "interactive",
        )
        rejected: set[str] = set()
        for _ in range(max_wait_s):
            tok = captured.get("graph")
            if tok and tok not in rejected:
                if _is_jwt_expired(tok):
                    logger.debug("%s: graph JWT expired, waiting for a fresh one", self.service_name)
                    rejected.add(tok)
                elif _test_graph_token(tok):
                    logger.info("%s: graph token captured and validated", self.service_name)
                    return True
                else:
                    logger.debug("%s: graph token rejected, waiting for a fresh one", self.service_name)
                    rejected.add(tok)
            if tok and tok in rejected:
                captured.pop("graph", None)
            page.wait_for_timeout(1_000)

        if "graph" in captured:
            return False
        if silent_renewal:
            logger.info("%s: silent renewal failed, SSO session may have expired", self.service_name)
            return False
        logger.info("%s: trying browser storage fallback...", self.service_name)
        storage_token = self._extract_token_from_browser_storage(page)
        if storage_token and storage_token not in rejected and _test_graph_token(storage_token):
            captured["graph"] = storage_token
            logger.info("%s: found valid token in browser storage", self.service_name)
            return True
        return False

    def _capture_via_raw_cdp(self, *, interactive: bool) -> dict | None:
        """Graph + Teams tokens through a real Chrome over raw CDP (no Playwright).

        Silent: reuse the running sign-in Chrome, or start it headless on the
        saved profile, and ask Azure AD with ``prompt=none``. Interactive: open
        a visible Chrome on the sign-in page and wait up to 3 minutes; that
        window stays open so later renewals stay silent.
        """
        if importlib.util.find_spec("websockets") is None:
            logger.warning("%s: websockets not installed, cannot use raw CDP", self.service_name)
            return None
        port = _raw_cdp_port()
        proc: subprocess.Popen | None = None
        launched_headless = False
        try:
            if not _cdp_version(port):
                if not interactive:
                    if not (self._cdp_profile_dir / "Default").exists():
                        return None  # never signed in: nothing to renew silently
                    proc = _launch_raw_cdp_chrome(port, self._cdp_profile_dir, headless=True)
                    launched_headless = True
                else:
                    _user(
                        f"{self.service_name}: opening a Google Chrome window for the "
                        "Microsoft sign-in. The token is captured once you are signed in."
                    )
                    proc = _launch_raw_cdp_chrome(port, self._cdp_profile_dir, headless=False)
            if interactive:
                bring_chrome_to_front()

            captured: dict[str, str] = {}
            for i, (key, resource) in enumerate(TEAMS_RESOURCES):
                first_interactive = interactive and i == 0
                tok = _raw_cdp_grab_token(
                    port,
                    _authorize_url(resource, interactive=first_interactive),
                    timeout_s=180 if first_interactive else 20,
                )
                if tok and not _is_jwt_expired(tok):
                    captured[key] = tok
                elif key == "graph":
                    return None
        except CdpChromeError as exc:
            logger.info("%s: raw CDP unavailable: %s", self.service_name, exc)
            return None
        except Exception as exc:
            logger.warning("%s: raw CDP capture failed: %s", self.service_name, type(exc).__name__)
            return None
        finally:
            if launched_headless and proc is not None and proc.poll() is None:
                proc.terminate()

        teams_tok = captured.get("teams")
        if teams_tok:
            for k in ("csa", "chatsvc", "mt"):
                captured.setdefault(k, teams_tok)
        graph_token = captured["graph"]
        result: dict[str, Any] = {
            "token": graph_token,
            "tokens": captured,
            "source": "cdp_chrome_raw" + ("" if interactive else "_silent"),
            "retrieved_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        }
        exp = _decode_jwt_expiration(graph_token)
        if exp:
            result["expires_at"] = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(exp))
        return result

    def _capture_via_cdp(self, login_url: str) -> dict | None:
        """Interactive capture via real Chrome + CDP (Touch ID / WebAuthn SSO)."""
        if importlib.util.find_spec("playwright") is None:
            logger.warning("%s: playwright not installed, cannot capture via CDP", self.service_name)
            return None
        captured: dict[str, str] = {}
        on_request = self._make_token_request_handler(captured)
        try:
            _user(
                f"{self.service_name}: opening/attaching a visible Google Chrome window "
                "for SSO. Tokens are captured automatically once you are signed in."
            )
            with launch_cdp_chrome(
                url=login_url,
                user_data_dir=self._cdp_profile_dir,
                prefer_existing=True,
            ) as session:
                # Re-goto after attaching the listener so subsequent API
                # traffic is observed even if Chrome already loaded the URL.
                session.page.on("request", on_request)
                try:
                    session.page.goto(login_url, wait_until="commit", timeout=60_000)
                except Exception as exc:
                    logger.debug("%s: CDP goto warning: %s", self.service_name, exc)

                self._wait_for_graph_token(
                    session.page, captured, silent_renewal=False, max_wait_s=180
                )
                if captured:
                    n = self._save_sso_session(session.context)
                    if n:
                        logger.info("%s: saved %d SSO session cookies", self.service_name, n)
        except CdpChromeError as exc:
            logger.info("%s: CDP Chrome unavailable (%s), falling back to Chromium", self.service_name, exc)
            return None
        except ImportError:
            logger.warning("%s: playwright not installed, cannot capture via CDP", self.service_name)
            return None
        except Exception as exc:
            logger.warning("%s: CDP token capture failed: %s, falling back", self.service_name, exc)
            return None

        if not captured:
            return None
        return {"token": self._select_token(captured), "tokens": captured, "source": "cdp_chrome"}

    def _capture_via_playwright(
        self,
        _silent_retry: bool = False,
        _force_interactive: bool = False,
    ) -> dict | None:
        """Capture bearer tokens from browser network requests.

        1. Unless ``_force_interactive``, a short silent headless renewal
           (only when saved SSO cookies exist).
        2. Interactive: real Chrome via CDP (attach existing or launch visible).
        3. Last resort: HEADED Playwright Chromium (never headless interactive).
        """
        login_url = TEAMS_LOGIN_URL
        sso_cookies = self._load_sso_session()
        silent_renewal = bool(sso_cookies) and not _silent_retry and not _force_interactive

        if not silent_renewal:
            cdp_cred = self._capture_via_cdp(login_url)
            if cdp_cred:
                return cdp_cred

        try:
            from playwright.sync_api import sync_playwright  # optional dependency
        except ImportError:
            logger.warning("%s: playwright not installed, cannot capture via browser", self.service_name)
            return None

        captured: dict[str, str] = {}
        on_request = self._make_token_request_handler(captured)
        try:
            if silent_renewal:
                logger.info("%s: attempting silent token renewal (headless, ~20 s)...", self.service_name)
            else:
                _user(
                    f"{self.service_name}: opening a visible Chromium window for SSO "
                    "(CDP Chrome was unavailable)."
                )

            with sync_playwright() as p:
                launch_kwargs: dict[str, Any] = {
                    "headless": bool(silent_renewal),
                    "args": [
                        "--start-maximized",
                        "--disable-blink-features=AutomationControlled",
                    ],
                }
                if os.path.exists(_WINDOWS_CHROME_PATH):
                    launch_kwargs["executable_path"] = _WINDOWS_CHROME_PATH

                browser = None
                if silent_renewal:
                    _make_private_dir(self._browser_profile_dir)
                    context = p.chromium.launch_persistent_context(
                        user_data_dir=str(self._browser_profile_dir),
                        **launch_kwargs,
                    )
                    try:
                        context.add_cookies(sso_cookies)
                        logger.info("%s: loaded %d SSO session cookies", self.service_name, len(sso_cookies))
                    except Exception as exc:
                        logger.debug("%s: SSO cookie load warning: %s", self.service_name, exc)
                else:
                    browser = p.chromium.launch(**launch_kwargs)
                    context = browser.new_context(no_viewport=True)

                page = context.new_page()
                page.add_init_script(_HIDE_WEBDRIVER_JS)
                page.on("request", on_request)
                page.goto(login_url, wait_until="commit")

                self._wait_for_graph_token(page, captured, silent_renewal=silent_renewal)

                if not silent_renewal and captured:
                    n = self._save_sso_session(context)
                    if n:
                        logger.info("%s: saved %d SSO session cookies", self.service_name, n)

                context.close()
                if browser:
                    browser.close()
        except Exception as exc:
            logger.error("%s: browser token capture failed: %s", self.service_name, exc)
            return None

        if not captured:
            if silent_renewal:
                logger.info("%s: silent renewal failed, switching to interactive capture", self.service_name)
                return self._capture_via_playwright(_force_interactive=True)
            return None

        return {
            "token": self._select_token(captured),
            "tokens": captured,
            "source": "playwright_silent" if silent_renewal else "playwright",
        }

    def _extract_token_from_browser_storage(self, page: Any) -> str | None:
        """Bearer token from the page's sessionStorage / localStorage, if any."""
        try:
            raw = page.evaluate(
                """() => {
                for (let i = 0; i < sessionStorage.length; i++) {
                    const val = sessionStorage.getItem(sessionStorage.key(i));
                    if (val && val.includes('eyJ') && val.length > 100) return val;
                }
                for (let i = 0; i < localStorage.length; i++) {
                    const key = localStorage.key(i);
                    if (key.includes('accessToken') || key.includes('token')) {
                        const val = localStorage.getItem(key);
                        if (val && val.length > 100) return val;
                    }
                }
                return null;
            }"""
            )
        except Exception as exc:
            logger.debug("%s: browser storage extraction failed: %s", self.service_name, exc)
            return None
        if not raw:
            return None
        try:
            parsed = json.loads(raw)
            raw = parsed.get("secret") or parsed.get("accessToken") or raw
        except (json.JSONDecodeError, AttributeError, TypeError):
            pass
        if isinstance(raw, str) and raw.startswith("eyJ") and len(raw) > 100:
            return raw
        return None

    # ── token selection ──────────────────────────────────────────────────

    def _get_token_from_credential(self, credential: dict) -> str | None:
        # Prefer the labelled tokens dict; the raw "token" may be stale.
        tokens = credential.get("tokens")
        if isinstance(tokens, dict):
            selected = self._select_token(tokens)
            if selected:
                return selected
        return credential.get("token") or None

    def _get_probe_token_from_credential(self, credential: dict) -> str | None:
        tokens = credential.get("tokens")
        if isinstance(tokens, dict) and tokens.get("graph"):
            return tokens["graph"]
        return self._get_token_from_credential(credential)

    @staticmethod
    def _select_token(tokens: dict[str, str]) -> str | None:
        """Graph token first (consumers call Graph), else the first captured one."""
        return tokens.get("graph") or next(iter(tokens.values()), None)


__all__ = [
    "CDP_PORT_ENV",
    "CdpChromeError",
    "CdpChromeSession",
    "DEFAULT_TENANT_ID",
    "TEAMS_LOGIN_URL",
    "TEAMS_WEB_CLIENT_ID",
    "TOKEN_DOMAINS",
    "TeamsBearerProvider",
    "VALIDITY_PROBE",
    "connect_cdp_chrome",
    "discover_cdp_ports",
    "find_chrome_executable",
    "launch_cdp_chrome",
    "read_chrome_cookies",
]
