"""Load FAQ entries from the reviewed markdown files under knowledge/.

Format (one entry):

    ### slug: <slug>
    **Q: <question>**
    A: <answer, may span several lines>
    source: <doc file name(s)>

    ---

Returns ``[{"slug", "question", "answer", "source"}]`` for
``ingest.ingest_faq_source``. The source line is kept in the answer text as a
"Source:" line so the answering agent can cite it.
"""

from __future__ import annotations

import re
from pathlib import Path

_ENTRY_RE = re.compile(
    r"^###\s+slug:\s*(?P<slug>[a-z0-9][a-z0-9._-]*)\s*\n"
    r"\*\*Q:\s*(?P<q>.+?)\*\*\s*\n"
    r"A:\s*(?P<a>.+?)"
    r"(?:\n\s*source:\s*(?P<src>[^\n]+))?"
    r"\s*(?=\n---|\n###\s+slug:|\Z)",
    re.MULTILINE | re.DOTALL,
)


def parse_faq_markdown(text: str) -> list[dict]:
    entries = []
    for m in _ENTRY_RE.finditer(text):
        answer = " ".join(line.strip() for line in m.group("a").strip().splitlines() if line.strip())
        src = (m.group("src") or "").strip()
        if src:
            answer = f"{answer}\nSource: {src}"
        entries.append({
            "slug": m.group("slug").strip(),
            "question": m.group("q").strip(),
            "answer": answer,
            "source": src,
        })
    return entries


def load_faq_files(paths: list[str | Path]) -> list[dict]:
    """Parse several files; raises ValueError on a duplicate slug across files."""
    out: list[dict] = []
    seen: dict[str, str] = {}
    for p in paths:
        p = Path(p)
        for e in parse_faq_markdown(p.read_text(encoding="utf-8")):
            if e["slug"] in seen:
                raise ValueError(f"duplicate slug {e['slug']!r} in {p.name} and {seen[e['slug']]}")
            seen[e["slug"]] = p.name
            out.append(e)
    return out


if __name__ == "__main__":
    import sys

    files = sys.argv[1:]
    if not files:
        print("usage: python3 backend/faq_loader.py <faq.md> [more.md ...]")
        raise SystemExit(2)
    entries = load_faq_files(files)
    print(f"{len(entries)} entries")
    for e in entries:
        print(f"  {e['slug']}: {e['question'][:70]}")
