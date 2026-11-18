"""Public "learn more" links for an answer: the docs it was built from, as web URLs.

A citation points at a knowledge item (``vse://<product>/docs@<v>#<item>`` or a FAQ
entry). When that item comes from a document readable on the web -- a public
GitHub file, a shareable Confluence page, a static docs site -- the answer can link
to it. Which documents are public is the product's decision, so a link is only
built from an explicit URL template; with no template there is no link, and a
local path never reaches Teams.

Template placeholders: ``{path}`` (file path in the pinned checkout), ``{path_noext}``,
``{commit}``, ``{version}``. ``#<heading anchor>`` is appended unless the template
already has a ``#``.
"""

from __future__ import annotations

import re
from pathlib import Path

#: Built-in templates for products whose docs are public. Overridden per version by
#: versions.doc_url_template (e.g. a Confluence space or a static docs site).
DEFAULT_DOC_URL_TEMPLATES = {
    "kirocrew": "https://github.com/kirodotdev/KiroCrew/blob/{commit}/{path}",
}

#: Only user-facing documents are linked (contributor RFCs and code are not).
PUBLIC_DOC_PREFIXES = {
    "kirocrew": ("src/kiro_crew/docs/", "README.md", "CHANGELOG.md"),
}

MAX_LINKS = 3
_FAQ_SOURCE_RE = re.compile(r"(?im)^\s*source:\s*(?P<src>.+?)\s*$")
_SAFE_PATH_RE = re.compile(r"^[A-Za-z0-9._/-]+$")


def github_anchor(heading: str) -> str:
    """GitHub's heading anchor: lowercase, punctuation dropped, spaces to hyphens."""
    s = heading.strip().lower()
    s = re.sub(r"[^\w\- ]", "", s, flags=re.UNICODE)
    return s.replace(" ", "-")


def _citation_id(hit: dict) -> str:
    item = hit.get("item_id")
    return f"{hit.get('uri')}#{item}" if item else str(hit.get("uri") or "")


def _doc_from_title(title: str) -> tuple[str, str]:
    """('src/kiro_crew/docs/x.md', 'Heading') from a docs item title 'path — A > B'."""
    title = re.sub(r"^\[[^\]]*\]\s*", "", str(title or ""))   # retrieval's "[kirocrew 0.9.0 docs] " label
    title = re.sub(r"\s+chunk \d+$", "", title)
    path, _, heading = title.partition(" — ")
    return path.strip(), heading.split(" > ")[-1].strip() if heading else ""


def _resolve_doc_name(name: str, worktree: str | None, prefixes: tuple[str, ...]) -> str | None:
    """A FAQ 'source: x.md' file name -> its path under the public doc prefixes."""
    name = name.strip().strip("`")
    if not name or not _SAFE_PATH_RE.match(name) or ".." in name:
        return None
    if any(name.startswith(p) for p in prefixes):
        return name
    if not worktree:
        return None
    root = Path(worktree)
    for prefix in prefixes:
        if prefix.endswith("/"):
            cand = root / prefix / name
            if cand.is_file():
                return f"{prefix}{name}"
        elif Path(prefix).name == name and (root / prefix).is_file():
            return prefix
    return None


def _template_for(product: str, override: str | None) -> str | None:
    t = (override or "").strip() or DEFAULT_DOC_URL_TEMPLATES.get(product)
    return t if t and t.startswith("https://") else None


def _url(template: str, path: str, anchor: str, *, commit: str, version: str) -> str:
    url = template.format(path=path, path_noext=path.rsplit(".", 1)[0],
                          commit=commit or version, version=version)
    if anchor and "#" not in template:
        url += f"#{anchor}"
    return url


def _label(path: str, heading: str) -> str:
    stem = Path(path).stem.replace("-", " ").replace("_", " ")
    stem = stem[:1].upper() + stem[1:]
    return f"{stem}: {heading}" if heading and heading.lower() != stem.lower() else stem


def answer_links(product: str, version: str, citations: list, hits: list[dict], *,
                 worktree: str | None = None, commit: str = "",
                 template: str | None = None, limit: int = MAX_LINKS) -> list[dict]:
    """[{title, url}] for the public docs among *citations*, in citation order, deduplicated."""
    tmpl = _template_for(product, template)
    if not tmpl:
        return []
    prefixes = PUBLIC_DOC_PREFIXES.get(product, ())
    by_id = {_citation_id(h): h for h in hits or [] if isinstance(h, dict)}
    links: list[dict] = []
    by_path: dict[str, int] = {}   # one link per document; a section anchor beats the bare file

    def add(path: str, heading: str) -> None:
        if not path or (prefixes and not any(path.startswith(p) for p in prefixes)):
            return
        link = {"title": _label(path, heading),
                "url": _url(tmpl, path, github_anchor(heading) if heading else "", commit=commit, version=version)}
        if path in by_path:
            if heading and "#" not in links[by_path[path]]["url"]:
                links[by_path[path]] = link
            return
        by_path[path] = len(links)
        links.append(link)

    for c in citations or []:
        if len(links) >= limit:
            break
        hit = by_id.get(str(c))
        if hit is None:
            continue
        source = hit.get("source")
        if source == "docs":
            path, heading = _doc_from_title(hit.get("title") or "")
            add(path, heading)
        elif source == "faq":
            m = _FAQ_SOURCE_RE.search(hit.get("text") or "")
            for name in (m.group("src").split(",") if m else []):
                resolved = _resolve_doc_name(name, worktree, prefixes)
                if resolved:
                    add(resolved, "")
    return links[:limit]


def links_section(links: list[dict] | None) -> str:
    """'\\n\\nLearn more:\\n- title: url' for the reply, '' when there is none."""
    good = [l for l in links or [] if isinstance(l, dict) and str(l.get("url") or "").startswith("https://")]
    if not good:
        return ""
    return "\n\nLearn more:\n" + "\n".join(f"- {l.get('title') or l['url']}: {l['url']}" for l in good)
