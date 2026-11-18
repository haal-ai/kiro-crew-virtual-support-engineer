"""External knowledge packs for the Kiro Crew 'virtual-support-engineer' app.

A **knowledge pack** is the product knowledge VSE answers from, kept in its OWN git
repo so one VSE can support several products (one pack each) and several versions of
each product (one git tag each). See the pack repo's README for the on-disk format.

This module reads a pack from a configured LOCATION. A location is, for now, a local
filesystem path to a checked-out pack repo. A pack's manifest is ``pack.json`` at the
repo root:

    {
      "format_version": 1,
      "pack_id": "kirocrew",
      "product": "kirocrew",
      "product_name": "Kiro Crew",
      "product_version": "0.9.0",
      "faq": {"seed": "faq/...", "parts": ["faq/parts/..."], "brief": "faq/parts/BRIEF.md"},
      "golden": "golden/kirocrew-0.9.0.json"
    }

Version model: a pack repo is checked out at the git tag for the product version
(``<pack_id>-<product_version>``), and the manifest AT THAT REF records the version and
its golden file. Two channels may point at the same pack at different versions by
checking the repo out at each tag into its own directory and registering each as a
location. The ingested store keys every document by ``pack_id`` + ``product_version``
(the ingest/retrieval layer already scopes docs/codemap by ``product`` + ``version``),
so answers for one version never mix with another.

GIT URL SEAM (not built): ``PackLocation`` carries ``path`` only today. A future
``git_url`` + ``ref`` would clone/checkout into a cache dir and set ``path`` to it;
``load_pack`` does not need to change, it reads from ``path``. Cloning is deliberately
NOT implemented here (the task says local path now, leave a clear seam).

Configuration of locations:

- PRIMARY: the app settings store (``db.pack_locations(conn)`` -> ``{pack_id: path}``),
  edited from the dashboard's "Knowledge packs" Settings card. ``configured_locations``
  takes it as the ``settings`` argument.
- FALLBACK: the ``VSE_PACKS`` env var (``pack_id=/abs/path`` entries separated by
  ``os.pathsep``), merged UNDER the settings so a pack id configured in Settings always
  wins. It exists only to keep a headless/env-driven install working; Settings is the
  source of truth.
- To register the same pack at two versions, use two ids, e.g.
  ``kirocrew-0.9.0=/packs/kirocrew-0.9.0`` and ``kirocrew-0.11.0=/packs/kirocrew-0.11.0``.
- A channel names its pack with ``channels.pack_id`` and its version with
  ``channels.default_version`` (already in the schema). ``pack_id`` is resolved against
  the configured locations, and is validated against the registered packs when a channel
  is created or edited.

If no pack is configured for a channel, the app FAILS with a clear message rather than
answering from nothing (see ``PackNotConfigured``).
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

FORMAT_VERSION = 1
MANIFEST_NAME = "pack.json"
_PACKS_ENV = "VSE_PACKS"

_SLUG_RE = re.compile(r"[^a-z0-9]+")


def _slug(text: str) -> str:
    """Lowercase, collapse non ``[a-z0-9]`` runs to a single dash, trim dashes.

    Used for the ingest product key; the result must match ``^[a-z0-9][a-z0-9-]{0,63}$``
    (enforced downstream by ingest's own ``_check_product``), so it is truncated to 64.
    """
    s = _SLUG_RE.sub("-", text.lower()).strip("-")
    return s[:64].rstrip("-")


class PackError(RuntimeError):
    """A pack location is misconfigured or its manifest is invalid."""


class PackNotConfigured(PackError):
    """No pack location is configured for the requested pack id/channel."""


@dataclass(frozen=True)
class PackLocation:
    """Where a pack lives. Today only a local ``path``; ``git_url``/``ref`` are the seam."""

    pack_id: str
    path: Path
    git_url: str | None = None
    ref: str | None = None


@dataclass(frozen=True)
class Pack:
    """A loaded pack manifest, with absolute paths resolved against the pack root."""

    pack_id: str
    product: str
    product_name: str
    product_version: str
    root: Path
    faq_files: list[Path]
    brief_file: Path | None
    golden_file: Path | None
    manifest: dict = field(default_factory=dict, repr=False)

    @property
    def store_product(self) -> str:
        """The ingest/retrieval ``product`` key: a slug of ``pack_id`` + ``product_version``.

        Every (pack, version) becomes its OWN store product, so FAQ and answers (which
        the ingest layer keeps product-wide, not per-version) are still kept apart by
        version: a 0.9.0 channel and a 0.11.0 channel of the same pack never share a
        FAQ document. Docs and codemap, already URI-scoped by version, stay separate
        too. The slug lowercases and replaces every run of non ``[a-z0-9]`` with ``-``
        so it satisfies ingest's product rule (``^[a-z0-9][a-z0-9-]{0,63}$``).
        """
        return _slug(f"{self.pack_id}-{self.product_version}")


def _require(manifest: dict, key: str, path: Path) -> str:
    value = manifest.get(key)
    if not isinstance(value, str) or not value.strip():
        raise PackError(f"{path}: manifest is missing a non-empty {key!r}")
    return value.strip()


def _resolve(root: Path, rel: str, what: str) -> Path:
    """Resolve a manifest-relative path and keep it inside the pack root."""
    if not isinstance(rel, str) or not rel.strip():
        raise PackError(f"{root}: {what} path is empty")
    p = (root / rel).resolve()
    try:
        p.relative_to(root.resolve())
    except ValueError:
        raise PackError(f"{root}: {what} path {rel!r} escapes the pack root") from None
    return p


def load_pack(path: str | os.PathLike) -> Pack:
    """Read ``pack.json`` at *path* (a checked-out pack repo) into a :class:`Pack`.

    Blocking (reads the manifest file). Call from a worker thread in async code.
    Raises :class:`PackError` when the location or manifest is invalid.
    """
    root = Path(path).expanduser()
    if not root.is_dir():
        raise PackError(f"pack path is not a directory: {root}")
    manifest_path = root / MANIFEST_NAME
    if not manifest_path.is_file():
        raise PackError(f"no {MANIFEST_NAME} at {root} (is this a knowledge pack repo?)")
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise PackError(f"{manifest_path}: cannot read manifest ({exc})") from exc
    if not isinstance(manifest, dict):
        raise PackError(f"{manifest_path}: manifest must be a JSON object")

    fmt = manifest.get("format_version")
    if fmt != FORMAT_VERSION:
        raise PackError(f"{manifest_path}: format_version {fmt!r} is not supported "
                        f"(this VSE understands {FORMAT_VERSION})")

    pack_id = _require(manifest, "pack_id", manifest_path)
    product = _require(manifest, "product", manifest_path)
    product_name = manifest.get("product_name") or product
    product_version = _require(manifest, "product_version", manifest_path)

    faq = manifest.get("faq") or {}
    if not isinstance(faq, dict):
        raise PackError(f"{manifest_path}: 'faq' must be an object")
    faq_files: list[Path] = []
    if faq.get("seed"):
        faq_files.append(_resolve(root, faq["seed"], "faq.seed"))
    for rel in faq.get("parts") or []:
        faq_files.append(_resolve(root, rel, "faq.parts entry"))
    if not faq_files:
        raise PackError(f"{manifest_path}: a pack needs at least one FAQ file (faq.seed or faq.parts)")

    brief_file = _resolve(root, faq["brief"], "faq.brief") if faq.get("brief") else None
    golden_file = _resolve(root, manifest["golden"], "golden") if manifest.get("golden") else None

    missing = [str(p) for p in [*faq_files, golden_file, brief_file]
               if p is not None and not p.is_file()]
    if missing:
        raise PackError(f"{manifest_path}: files listed in the manifest are missing: "
                        + ", ".join(missing))

    return Pack(
        pack_id=pack_id, product=product, product_name=str(product_name),
        product_version=product_version, root=root.resolve(),
        faq_files=faq_files, brief_file=brief_file, golden_file=golden_file,
        manifest=manifest,
    )


# ----------------------------------------------------------------- registry

def locations_from_mapping(mapping: dict | None) -> dict[str, PackLocation]:
    """Turn a ``{pack_id: path}`` mapping (e.g. from the app settings store) into
    ``{pack_id: PackLocation}``. Blank ids/paths are dropped."""
    out: dict[str, PackLocation] = {}
    for pack_id, path in (mapping or {}).items():
        pack_id, path = str(pack_id).strip(), str(path).strip()
        if pack_id and path:
            out[pack_id] = PackLocation(pack_id=pack_id, path=Path(path).expanduser())
    return out


def locations_from_env(env: dict | None = None) -> dict[str, PackLocation]:
    """Pack locations from the ``VSE_PACKS`` env var: ``pack_id=/abs/path`` entries
    separated by ``os.pathsep`` (``:`` on macOS/Linux). An entry with no ``=`` is ignored.
    This is the documented FALLBACK; the app settings store is the primary source."""
    raw = (env or os.environ).get(_PACKS_ENV, "").strip()
    out: dict[str, PackLocation] = {}
    if not raw:
        return out
    for entry in raw.split(os.pathsep):
        entry = entry.strip()
        if not entry or "=" not in entry:
            continue
        pack_id, _, path = entry.partition("=")
        pack_id, path = pack_id.strip(), path.strip()
        if pack_id and path:
            out[pack_id] = PackLocation(pack_id=pack_id, path=Path(path).expanduser())
    return out


def configured_locations(env: dict | None = None, *, settings: dict | None = None) -> dict[str, PackLocation]:
    """All known pack locations: the app settings registry FIRST, with ``VSE_PACKS``
    env entries as a fallback for ids the settings do not define.

    *settings* is a ``{pack_id: path}`` mapping (``db.pack_locations(conn)``). Env entries
    are merged under it, so a pack id configured in Settings always wins over the env.
    """
    merged = dict(locations_from_env(env))          # fallback first
    merged.update(locations_from_mapping(settings))  # settings override
    return merged


def resolve_pack(pack_id: str | None, *, env: dict | None = None, settings: dict | None = None,
                 locations: dict[str, PackLocation] | None = None) -> Pack:
    """Load the pack a channel points at. Raises :class:`PackNotConfigured` with a
    clear, actionable message when nothing is configured for *pack_id*.

    Resolution order for the location set: an explicit *locations* map if given, else the
    app settings registry (*settings*) merged over the ``VSE_PACKS`` env fallback.
    """
    if locations is None:
        locations = configured_locations(env, settings=settings)
    if not pack_id:
        raise PackNotConfigured(
            "this channel has no knowledge pack configured. Register a pack in Settings "
            "(Knowledge packs) and set the channel's pack_id to it.")
    loc = locations.get(pack_id)
    if loc is None:
        known = ", ".join(sorted(locations)) or "(none)"
        raise PackNotConfigured(
            f"no knowledge pack registered for pack_id {pack_id!r}. Configured packs: {known}. "
            "Register it in Settings (Knowledge packs) with its local checkout path.")
    return load_pack(loc.path)


# ----------------------------------------------------------------- health

def faq_count(pack: Pack) -> int:
    """Number of FAQ entries across the pack's FAQ files. Best-effort (0 on parse error)."""
    try:
        try:
            from .faq_loader import load_faq_files
        except ImportError:  # run directly
            from faq_loader import load_faq_files  # type: ignore
        return len(load_faq_files(pack.faq_files))
    except Exception:
        return 0


def inspect_location(pack_id: str, path: str | os.PathLike) -> dict:
    """A non-throwing health read of ONE registered pack, for the Settings card.

    Returns ``{pack_id, path, ok, product, product_name, product_version, faq_count,
    has_golden, error}``. Blocking (reads files): call through ``asyncio.to_thread``.
    """
    out = {"pack_id": pack_id, "path": str(path), "ok": False, "product": None,
           "product_name": None, "product_version": None, "faq_count": 0,
           "has_golden": False, "manifest_pack_id": None, "error": None}
    try:
        pack = load_pack(path)
    except PackError as exc:
        out["error"] = str(exc)
        return out
    # The registry id (how a channel refers to this checkout) MAY differ from the
    # manifest's own pack_id: that is how the same pack at two versions is registered
    # under version-suffixed ids (kirocrew-0.9.0, kirocrew-0.11.0). Report both; it is
    # not an error.
    out.update(ok=True, product=pack.product, product_name=pack.product_name,
               product_version=pack.product_version, faq_count=faq_count(pack),
               has_golden=pack.golden_file is not None, store_product=pack.store_product,
               manifest_pack_id=pack.pack_id)
    return out


def inspect_locations(settings: dict | None) -> list[dict]:
    """Health of every registered pack (settings mapping), sorted by pack id."""
    return [inspect_location(pid, path) for pid, path in sorted((settings or {}).items())]
