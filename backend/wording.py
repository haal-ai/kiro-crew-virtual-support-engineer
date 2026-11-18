"""Field-only copy editing: no retrieval, draft writes, or posting."""
from __future__ import annotations

import asyncio
import json
import re
from collections import Counter

from .answer import _scrub, _wait_for_result

AGENT_NAME = "vse-wording"
MAX_TEXT_CHARS = 20000
TIMEOUT_SECS = 120
_BUSY = False

# Technical literals are immutable even if a model disregards its instructions.
_LITERAL = re.compile(
    r"```[\s\S]*?```|`[^`\n]+`|https?://[^\s<>\"']+|"
    r"(?<![\w/])(?:~?/|[A-Za-z]:\\)[^\s<>\"']+|\b[\w.-]*\d[\w.-]*\b"
)


def _literals(text):
    return Counter(m.group().rstrip(".,;:!?)") for m in _LITERAL.finditer(text))


async def improve_wording(text, ctx):
    """Return edited text, failing closed on invalid/incomplete output.

    Reuses the answer loop's off-thread result reader, not its answering prompt
    or storage/posting pipeline. Only one wording run is admitted at a time.
    """
    global _BUSY
    if not isinstance(text, str) or not text.strip() or len(text) > MAX_TEXT_CHARS:
        return {"ok": False, "error": "Enter between 1 and 20000 characters."}
    if _BUSY:
        return {"ok": False, "error": "Another wording improvement is running. Try again shortly."}
    if getattr(ctx, "spawn", None) is None:
        return {"ok": False, "error": "Wording improvement is unavailable."}
    _BUSY = True
    try:
        # JSON contains DATA only. All rewrite instructions live in the dedicated
        # agent's prompt; none are buried in an optimizer's context parameter.
        task = json.dumps({"text": text}, ensure_ascii=False)

        async def run():
            spawn_id = await ctx.spawn.run(task, AGENT_NAME, silent=True)
            return await _wait_for_result(ctx, spawn_id)

        raw, complete, timed_out = await asyncio.wait_for(run(), TIMEOUT_SECS)
        if timed_out or not complete:
            raise ValueError("incomplete result")
        if len(raw) > MAX_TEXT_CHARS * 6 + 1000:
            raise ValueError("oversized result")
        result = json.loads(raw)
        if not isinstance(result, dict) or set(result) != {"text"}:
            raise ValueError("invalid result")
        edited = result["text"]
        if not isinstance(edited, str) or not edited.strip() or len(edited) > MAX_TEXT_CHARS * 2:
            raise ValueError("invalid text")
        # Refuse redacted replacements rather than silently changing literals or
        # dropping sensitive text. Never return an unscreened model response.
        if _scrub(ctx, edited) != edited or _literals(edited) != _literals(text):
            raise ValueError("text preservation failed")
        return {"ok": True, "changed": edited != text, "text": edited}
    except Exception:
        # Neither model output nor input is included in error messages or logs.
        return {"ok": False, "error": "Could not safely improve wording. Your text is untouched."}
    finally:
        _BUSY = False
