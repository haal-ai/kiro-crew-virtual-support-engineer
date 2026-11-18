---
inclusion: always
---

# Technology — virtual-support-engineer

> Orientation summary; verify facts against `app.json`, `scripts/install.sh`,
> `backend/vendor/requirements-teams-auth.txt` and the source. Facts are **declared**, not tested here.

## Stack

- **App:** `virtual-support-engineer` ("Virtual Support Engineer"), version `0.1.0`, author `maintainer`.
  No license key in `app.json`.
- **Backend:** Python, in-process external-app style. Hooks under `backend.hooks`:
  `routes = backend.routes:register_routes`, `on_startup` / `on_shutdown = backend.hooks:*`.
  Routes are relative to `/api/apps/virtual-support-engineer`.
- **Background work:** `hooks.on_startup` starts one loop that answers queued questions one at a
  time; cron `vse-poll` (every 60 s, silent, fresh session) runs `backend/poller.py:run_poll_cycle`.
- **UI:** `ui/index.mjs`, four pages: `/virtual-support-engineer`, `/review`, `/knowledge`, `/stats`.
- **Agents:** `agents/vse-answerer.json` (tools `fs_read`, `grep`, `glob`, `thinking`),
  `agents/vse-vision.json` (tools `fs_read`, `thinking`).
- **Storage:** SQLite `vse.db`; knowledge ingest writes to the Kiro Crew `workspace/knowledge/knowledge.db` (from `backend/ingest.py`).

## Key dependencies (declared in `backend/vendor/requirements-teams-auth.txt`)

- `playwright>=1.40,<2`: optional, imported lazily (Teams browser login).
- `requests>=2.31,<3`: required.
- `websockets>=12,<16`: tooling only.
- `scripts/install.sh` (`setup.onInstall`) pip-installs this file. Chromium binaries are a
  separate manual step: `python3 -m playwright install chromium`.

## External services

- **Microsoft Teams:** Graph to read channels; threaded replies via the internal chatsvc API
  (primary, per `backend/teams_post.py`). All writes go through `teams_post.post_reply`.
- **SharePoint (Graph v1.0):** answer-file uploads (`backend/sharepoint.py`).
- **Azure AD sign-in** via `backend/vendor/teams_auth.py` (browser capture, Playwright/Chromium).
- **Ollama on loopback** (`http://127.0.0.1:11434`) for the local verifier (`backend/verify.py`).
- Pinned Kiro Crew `0.9.0` worktree as the version source (path in `versions.worktree_path`).

## Permissions (from `app.json`)

- `network: true`, `storage: true`, `spawn: true`.
- `api`: own routes, plus `/api/file-read`, `/api/chat`, `/api/chat/*`. A broad surface for a PoC.

## Persistence

- Data dir `~/.kiro/crew/apps/virtual-support-engineer/data/`, `chmod 700` (by `install.sh`
  and `db.py`). It holds `vse.db` with **Teams message content** and the **Teams sign-in tokens**
  (token files `0600`). Virtual Product Animator also reads this sign-in. Do not commit or echo.
- Contract rule: never log a token; scrub Teams text with `ctx.scrub.outbound(...)` before storing.
- `data/` is git-ignored.

## Tests

- pytest, no network, no gateway (`tests/`, `conftest.py`). Contract command:
  `python3 -m pytest tests/<file> -q`. Not run for this document.
