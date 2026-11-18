"""Parse the vse-answerer agent's reply into a validated answer dict.

The agent is told to reply with ONLY one JSON object, but a model may still wrap
it in prose, a ``` fence, or echo other JSON (tool arguments) before it. So the
parser takes the LAST balanced JSON object in the text that has the five answer
keys (plus, optionally, ``attachments``) with the right types, and ignores
everything else.

    {"answer": str, "citations": [str], "version": str,
     "confidence": number, "needs_human": bool,
     "attachments": [{"name": str, "path": str} | {"name": str, "content": str}]}

``attachments`` is optional. Each attachment is checked on its own (P3-CONTRACTS.md
"Attachment shape"); a bad one is dropped with a short reason, never failing the
whole answer. Whether a ``path`` really lies inside the version's worktree (and
its size) is checked by answer.py, which knows the worktree.

No Kiro Crew import: this module is pure and unit-tested on its own.
"""

from __future__ import annotations

import json
import math
import os
import re
from typing import Any

ANSWER_KEYS = frozenset({"answer", "citations", "version", "confidence", "needs_human"})
OPTIONAL_KEYS = frozenset({"attachments"})

MAX_ATTACHMENTS = 3
MAX_CONTENT_CHARS = 100_000
_NAME_RE = re.compile(r"[A-Za-z0-9._-]{1,80}")
_ATTACHMENT_KEYS = frozenset({"name", "path", "content"})

# Only the tail is searched: the answer object comes last, and a bound keeps the
# brace scan below cheap on a long streamed result. Large enough for an answer
# with MAX_ATTACHMENTS full-size content attachments, JSON-escaped (up to 2x).
MAX_SCAN_CHARS = 1_000_000

# strict=False tolerates raw newlines inside strings, a common model slip.
_DECODER = json.JSONDecoder(strict=False)


def valid_name(name: Any) -> bool:
    """A plain file name: [A-Za-z0-9._-], 1..80 chars, not '.' or '..'."""
    return isinstance(name, str) and bool(_NAME_RE.fullmatch(name)) and name.strip(".") != ""


def _check_attachment(item: Any, n: int) -> tuple[dict | None, str | None]:
    """(normalized attachment, None) or (None, short reason). *n* is 1-based."""
    if not isinstance(item, dict):
        return None, f"attachment {n}: not an object"
    if set(item) - _ATTACHMENT_KEYS:
        return None, f"attachment {n}: unknown keys"
    name = item.get("name")
    if not valid_name(name):
        return None, f"attachment {n}: invalid name"
    has_path, has_content = "path" in item, "content" in item
    if has_path and has_content:
        return None, f"{name}: both path and content"
    if has_path:
        path = item["path"]
        if not isinstance(path, str) or not path.strip() or "\x00" in path:
            return None, f"{name}: invalid path"
        if not os.path.isabs(path.strip()):
            return None, f"{name}: path is not absolute"
        return {"name": name, "path": path.strip()}, None
    if has_content:
        content = item["content"]
        if not isinstance(content, str) or "\x00" in content:
            return None, f"{name}: content is not text"
        if len(content) > MAX_CONTENT_CHARS:
            return None, f"{name}: content over {MAX_CONTENT_CHARS} characters"
        return {"name": name, "content": content}, None
    return None, f"{name}: no path or content"


def parse_attachments(value: Any) -> tuple[list[dict], list[str]]:
    """(kept attachments, dropped reasons). Keeps the first MAX_ATTACHMENTS valid ones."""
    if value is None:
        return [], []
    if not isinstance(value, list):
        return [], ["attachments is not a list"]
    kept: list[dict] = []
    dropped: list[str] = []
    names: set[str] = set()
    for n, item in enumerate(value, 1):
        att, reason = _check_attachment(item, n)
        if att is None:
            dropped.append(reason)
        elif att["name"] in names:
            dropped.append(f"{att['name']}: duplicate name")
        elif len(kept) >= MAX_ATTACHMENTS:
            dropped.append(f"{att['name']}: more than {MAX_ATTACHMENTS} attachments")
        else:
            names.add(att["name"])
            kept.append(att)
    return kept, dropped


def _validate(obj: Any) -> dict | None:
    """The normalized answer when *obj* is a valid answer object, else None."""
    if not isinstance(obj, dict):
        return None
    keys = set(obj)
    if not ANSWER_KEYS <= keys or keys - ANSWER_KEYS - OPTIONAL_KEYS:
        return None
    answer = obj["answer"]
    citations = obj["citations"]
    version = obj["version"]
    confidence = obj["confidence"]
    needs_human = obj["needs_human"]
    if not isinstance(answer, str) or not answer.strip():
        return None
    if not isinstance(citations, list) or not all(isinstance(c, str) for c in citations):
        return None
    if not isinstance(version, str):
        return None
    # bool is a subclass of int: True must not pass as confidence 1.0.
    if isinstance(confidence, bool) or not isinstance(confidence, (int, float)):
        return None
    if not math.isfinite(confidence):
        return None
    if not isinstance(needs_human, bool):
        return None
    attachments, dropped = parse_attachments(obj.get("attachments"))
    return {
        "answer": answer.strip(),
        "citations": list(citations),
        "version": version.strip(),
        "confidence": min(1.0, max(0.0, float(confidence))),
        "needs_human": needs_human,
        "attachments": attachments,
        "dropped_attachments": dropped,
    }


def parse_answer(raw: str) -> dict | None:
    """The last valid answer object found in *raw*, or None when there is none.

    Tries every ``{`` from the end backwards and decodes one JSON value from
    there, so prose before or after the object, a code fence around it, and
    other JSON objects earlier in the text are all ignored. Confidence is
    clamped to 0..1. ``attachments`` is always a list and ``dropped_attachments``
    lists a short reason per attachment that was dropped.
    """
    if not isinstance(raw, str) or "{" not in raw:
        return None
    text = raw[-MAX_SCAN_CHARS:]
    pos = len(text)
    while True:
        pos = text.rfind("{", 0, pos)
        if pos < 0:
            return None
        try:
            obj, _end = _DECODER.raw_decode(text, pos)
        except ValueError:
            continue
        parsed = _validate(obj)
        if parsed is not None:
            return parsed
