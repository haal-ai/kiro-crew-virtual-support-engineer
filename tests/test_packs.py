"""Tests for backend/packs.py: loading a pack, the registry, fail-closed resolution,
and that two versions of the same pack stay apart.

No network, no gateway: these only read the fixture packs under tests/fixtures/packs.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend import golden, packs  # noqa: E402

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "packs"
PACK_09 = FIXTURES / "demo-0.9.0"
PACK_011 = FIXTURES / "demo-0.11.0"


# ── loading ───────────────────────────────────────────────────────────────────

def test_load_pack_reads_manifest_and_resolves_files():
    pack = packs.load_pack(PACK_09)
    assert pack.pack_id == "demo"
    assert pack.product == "demo"
    assert pack.product_name == "Demo Product"
    assert pack.product_version == "0.9.0"
    assert pack.golden_file is not None and pack.golden_file.is_file()
    assert pack.brief_file is not None and pack.brief_file.is_file()
    assert [p.name for p in pack.faq_files] == ["a.md"]


def test_load_pack_missing_manifest(tmp_path):
    with pytest.raises(packs.PackError):
        packs.load_pack(tmp_path)


def test_load_pack_bad_format_version(tmp_path):
    (tmp_path / "pack.json").write_text('{"format_version": 999, "pack_id": "x"}', encoding="utf-8")
    with pytest.raises(packs.PackError):
        packs.load_pack(tmp_path)


def test_load_pack_path_escape_is_refused(tmp_path):
    (tmp_path / "pack.json").write_text(
        '{"format_version": 1, "pack_id": "x", "product": "x", "product_version": "1",'
        ' "faq": {"parts": ["../../etc/passwd"]}}',
        encoding="utf-8")
    with pytest.raises(packs.PackError):
        packs.load_pack(tmp_path)


# ── registry + fail-closed ──────────────────────────────────────────────────

def test_configured_locations_parses_env():
    env = {"VSE_PACKS": f"demo-0.9.0={PACK_09}:demo-0.11.0={PACK_011}"}
    locs = packs.configured_locations(env)
    assert set(locs) == {"demo-0.9.0", "demo-0.11.0"}
    assert locs["demo-0.9.0"].path == PACK_09


def test_resolve_pack_without_pack_id_fails_clearly():
    with pytest.raises(packs.PackNotConfigured) as e:
        packs.resolve_pack("", locations={})
    assert "no knowledge pack configured" in str(e.value)


def test_resolve_pack_unknown_pack_id_fails_clearly():
    locs = packs.configured_locations({"VSE_PACKS": f"demo-0.9.0={PACK_09}"})
    with pytest.raises(packs.PackNotConfigured) as e:
        packs.resolve_pack("nope", locations=locs)
    assert "nope" in str(e.value) and "demo-0.9.0" in str(e.value)


def test_resolve_pack_loads_the_right_version():
    locs = packs.configured_locations({"VSE_PACKS": f"demo-0.9.0={PACK_09}:demo-0.11.0={PACK_011}"})
    assert packs.resolve_pack("demo-0.9.0", locations=locs).product_version == "0.9.0"
    assert packs.resolve_pack("demo-0.11.0", locations=locs).product_version == "0.11.0"


# ── two versions stay apart ─────────────────────────────────────────────────

def test_two_versions_have_distinct_store_products():
    p09 = packs.load_pack(PACK_09)
    p011 = packs.load_pack(PACK_011)
    # Same pack id, different version -> different ingest/retrieval product key, so
    # FAQ and answers for one version can never land in the other's store.
    assert p09.pack_id == p011.pack_id == "demo"
    assert p09.store_product == "demo-0-9-0"
    assert p011.store_product == "demo-0-11-0"
    assert p09.store_product != p011.store_product


def test_each_version_has_its_own_golden_set():
    g09 = golden.load_golden(packs.load_pack(PACK_09).golden_file)
    g011 = golden.load_golden(packs.load_pack(PACK_011).golden_file)
    assert g09["version"] == "0.9.0" and g011["version"] == "0.11.0"
    # The same question expects a version-specific answer in each set.
    assert "--old" in g09["items"][0]["expected_points"]
    assert "--new" in g011["items"][0]["expected_points"]


def test_each_version_faq_is_version_specific():
    from backend.faq_loader import load_faq_files
    e09 = load_faq_files(packs.load_pack(PACK_09).faq_files)
    e011 = load_faq_files(packs.load_pack(PACK_011).faq_files)
    # Same slug, different answer text per version -> isolation is real.
    assert e09[0]["slug"] == e011[0]["slug"] == "demo-restart"
    assert "--old" in e09[0]["answer"] and "--new" not in e09[0]["answer"]
    assert "--new" in e011[0]["answer"] and "--old" not in e011[0]["answer"]
