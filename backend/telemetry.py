"""Credits the app's agent runs used, read from Kiro Crew's own usage telemetry.

Kiro Crew writes one row per agent turn to ``<data home>/usage/tokens/YYYY-MM-DD.jsonl``
(``kiro_crew.dashboard.handlers.usage.persist_token_record_async``). A spawned
agent's rows carry ``slot = "subagent:<spawn id>"`` and ``app = "virtual-support-engineer"``,
with the billed ``credits`` (kiro-cli bills in credits; ``cost`` in USD stays 0).

INTERNAL API, pinned to Kiro Crew 0.9.0: the app SDK returns only a spawn id, not
its usage, so this reads the same shard files the Telemetry page reads. Read-only,
blocking file I/O: call it from a worker thread.
"""

from __future__ import annotations

import datetime as _dt
import json
import logging
import os
from pathlib import Path

logger = logging.getLogger(__name__)

APP_NAME = "virtual-support-engineer"
_SLOT_PREFIX = "subagent:"


def usage_dir() -> Path:
    """The host's token-usage shard folder."""
    try:
        from kiro_crew.dashboard.handlers.usage import _token_usage_dir  # internal, 0.9.0
        return Path(_token_usage_dir())
    except Exception:  # noqa: BLE001 — fall back to the documented default layout
        home = os.environ.get("KIROCREW_HOME") or str(Path.home() / ".kiro" / "crew")
        return Path(home) / "usage" / "tokens"


def _days(since: _dt.datetime, until: _dt.datetime) -> list[str]:
    """Local-date shard names covering [since, until], one day of margin each side."""
    start = since.astimezone().date() - _dt.timedelta(days=1)
    end = until.astimezone().date() + _dt.timedelta(days=1)
    out, d = [], start
    while d <= end:
        out.append(d.strftime("%Y-%m-%d"))
        d += _dt.timedelta(days=1)
    return out


def _credits(row: dict) -> float:
    try:
        val = float(row.get("credits") or 0.0)
    except (TypeError, ValueError):
        return 0.0
    return val if val > 0 and val == val and val != float("inf") else 0.0


def app_credits(since: _dt.datetime, until: _dt.datetime | None = None,
                *, directory: Path | None = None) -> dict:
    """Credits this app's agent runs used between `since` and `until`.

    Returns ``{"by_spawn": {spawn_id: credits}, "total": credits, "rows": n,
    "available": bool}``. ``available`` is False when no shard could be read, so a
    caller can tell "no usage recorded" from "0 credits".
    """
    until = until or _dt.datetime.now(_dt.timezone.utc)
    directory = directory or usage_dir()
    by_spawn: dict[str, float] = {}
    total, rows, read_any = 0.0, 0, False
    for day in _days(since, until):
        path = directory / f"{day}.jsonl"
        try:
            fh = path.open(encoding="utf-8")
        except FileNotFoundError:
            continue
        except OSError as exc:
            logger.warning("vse telemetry: cannot read %s: %s", path.name, exc)
            continue
        read_any = True
        with fh:
            for line in fh:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(row, dict) or row.get("app") != APP_NAME:
                    continue
                try:
                    ts = _dt.datetime.fromisoformat(str(row.get("ts")))
                except ValueError:
                    continue
                if ts.tzinfo is None:
                    ts = ts.replace(tzinfo=_dt.timezone.utc)
                if ts < since or ts > until:
                    continue
                c = _credits(row)
                rows += 1
                total += c
                slot = str(row.get("slot") or "")
                if slot.startswith(_SLOT_PREFIX):
                    sid = slot[len(_SLOT_PREFIX):]
                    by_spawn[sid] = by_spawn.get(sid, 0.0) + c
    return {"by_spawn": by_spawn, "total": total, "rows": rows, "available": read_any}
