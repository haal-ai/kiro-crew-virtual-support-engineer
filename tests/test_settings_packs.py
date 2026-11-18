"""Settings-based knowledge-pack configuration: the db settings store, packs resolving
settings-first with VSE_PACKS as fallback, and the /settings and /packs routes
(including channel pack_id validation against the registered packs).

No network, no gateway: temp DB, fixture packs under tests/fixtures/packs.
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from aiohttp.test_utils import make_mocked_request  # noqa: E402

from backend import packs, routes  # noqa: E402
from backend.db import get_db, init_db, pack_locations, set_pack_locations, get_setting  # noqa: E402

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "packs"
PACK_09 = str(FIXTURES / "demo-0.9.0")
PACK_011 = str(FIXTURES / "demo-0.11.0")
CTX = SimpleNamespace()


# ── db settings store ─────────────────────────────────────────────────────────

def test_pack_locations_round_trip(tmp_path):
    db = tmp_path / "vse.db"
    init_db(db)
    conn = get_db(db)
    try:
        assert pack_locations(conn) == {}
        set_pack_locations(conn, {"demo-0.9.0": PACK_09, "  ": "ignored", "x": "  "})
        conn.commit()
        assert pack_locations(conn) == {"demo-0.9.0": PACK_09}
        # stored as JSON under the documented key
        assert isinstance(get_setting(conn, "pack_locations"), dict)
    finally:
        conn.close()


# ── settings-first resolution with env fallback ───────────────────────────────

def test_resolve_prefers_settings_over_env():
    env = {"VSE_PACKS": f"demo-0.9.0={PACK_011}"}        # env points the id at 0.11.0
    settings = {"demo-0.9.0": PACK_09}                    # settings point it at 0.9.0
    pack = packs.resolve_pack("demo-0.9.0", env=env, settings=settings)
    assert pack.product_version == "0.9.0"               # settings win


def test_env_is_fallback_for_ids_not_in_settings():
    env = {"VSE_PACKS": f"demo-0.11.0={PACK_011}"}
    settings = {"demo-0.9.0": PACK_09}
    locs = packs.configured_locations(env, settings=settings)
    assert set(locs) == {"demo-0.9.0", "demo-0.11.0"}
    assert packs.resolve_pack("demo-0.11.0", env=env, settings=settings).product_version == "0.11.0"


def test_inspect_locations_reports_health():
    rows = packs.inspect_locations({"demo-0.9.0": PACK_09, "broken": str(FIXTURES)})
    by_id = {r["pack_id"]: r for r in rows}
    assert by_id["demo-0.9.0"]["ok"] and by_id["demo-0.9.0"]["product_version"] == "0.9.0"
    assert by_id["demo-0.9.0"]["faq_count"] == 1 and by_id["demo-0.9.0"]["has_golden"]
    assert not by_id["broken"]["ok"] and by_id["broken"]["error"]


def test_inspect_location_alias_id_is_ok():
    # the manifest's pack_id is 'demo'; registering it under a version-suffixed alias is fine
    r = packs.inspect_location("demo-0.9.0", PACK_09)
    assert r["ok"] and r["error"] is None
    assert r["manifest_pack_id"] == "demo" and r["pack_id"] == "demo-0.9.0"


# ── routes ─────────────────────────────────────────────────────────────────────

@pytest.fixture
def app(tmp_path, monkeypatch):
    db_path = tmp_path / "vse.db"
    init_db(db_path)
    monkeypatch.setattr(routes, "get_db", lambda: get_db(db_path))
    monkeypatch.setattr(routes, "_SCHEMA_READY", True)
    state = SimpleNamespace(db_path=db_path, body={})

    async def read_body(_request):
        return state.body

    monkeypatch.setattr(routes, "_read_json", read_body)
    return state


def _call(handler, method, path, body=None, app_state=None):
    if app_state is not None and body is not None:
        app_state.body = body

    async def go():
        req = make_mocked_request(method, path)
        req["user"] = {"id": "tester"}
        resp = await handler(req, CTX)
        return resp.status, json.loads(resp.body)
    return asyncio.run(go())


def test_get_settings_empty_then_save(app):
    status, body = _call(routes.get_settings, "GET", "/settings")
    assert status == 200 and body["settings"]["packs"] == {}

    status, body = _call(routes.save_pack_settings, "PUT", "/settings/packs",
                         {"packs": {"demo-0.9.0": PACK_09, "demo-0.11.0": PACK_011}}, app_state=app)
    assert status == 200, body
    assert body["settings"]["packs"] == {"demo-0.9.0": PACK_09, "demo-0.11.0": PACK_011}

    status, body = _call(routes.get_settings, "GET", "/settings")
    assert body["settings"]["packs"]["demo-0.11.0"] == PACK_011


def test_save_pack_settings_rejects_bad_id(app):
    status, body = _call(routes.save_pack_settings, "PUT", "/settings/packs",
                         {"packs": {"Bad Id!": PACK_09}}, app_state=app)
    assert status == 400 and "invalid pack_id" in body["error"]

    status, body = _call(routes.save_pack_settings, "PUT", "/settings/packs",
                         {"packs": {"demo": ""}}, app_state=app)
    assert status == 400 and "path is required" in body["error"]


def test_packs_health_and_list(app):
    _call(routes.save_pack_settings, "PUT", "/settings/packs",
          {"packs": {"demo-0.9.0": PACK_09, "demo-0.11.0": PACK_011}}, app_state=app)

    status, body = _call(routes.packs_health, "GET", "/packs/health")
    assert status == 200 and body["ok"] and body["configured"]
    vers = {p["pack_id"]: p["product_version"] for p in body["packs"]}
    assert vers == {"demo-0.9.0": "0.9.0", "demo-0.11.0": "0.11.0"}

    status, body = _call(routes.list_packs, "GET", "/packs")
    assert status == 200 and {p["pack_id"] for p in body["packs"]} == {"demo-0.9.0", "demo-0.11.0"}


def test_channel_pack_id_validated_against_registry(app):
    # no pack registered yet -> a channel pointing at one is refused
    with pytest.raises(ValueError, match="unknown pack_id"):
        asyncio.run(routes._channel_values(
            {"team_id": "t", "thread_id": "19:x@thread.tacv2", "product": "demo",
             "pack_id": "demo-0.9.0"}, creating=True))

    _call(routes.save_pack_settings, "PUT", "/settings/packs",
          {"packs": {"demo-0.9.0": PACK_09}}, app_state=app)
    values = asyncio.run(routes._channel_values(
        {"team_id": "t", "thread_id": "19:x@thread.tacv2", "product": "demo",
         "pack_id": "demo-0.9.0"}, creating=True))
    assert values["pack_id"] == "demo-0.9.0"


# ── Load knowledge route + health ingest status ───────────────────────────────

def _call_match(handler, method, path, match_info, body=None, app_state=None):
    if app_state is not None and body is not None:
        app_state.body = body

    async def go():
        req = make_mocked_request(method, path)
        req["user"] = {"id": "tester"}
        req.match_info.update(match_info)
        resp = await handler(req, CTX)
        return resp.status, json.loads(resp.body)
    return asyncio.run(go())


def test_ingest_route_unknown_pack_is_404(app):
    status, body = _call_match(routes.ingest_pack_route, "POST", "/packs/nope/ingest",
                               {"id": "nope"})
    assert status == 404 and "unknown pack_id" in body["error"]


def test_ingest_route_runs_and_reports(app, monkeypatch):
    _call(routes.save_pack_settings, "PUT", "/settings/packs",
          {"packs": {"demo-0.9.0": PACK_09}}, app_state=app)

    captured = {}

    async def fake_ingest(ctx, *, force=False, only_store_product=None):
        captured["force"] = force
        captured["only"] = only_store_product
        return [{"store_product": "demo-0-9-0", "pack_id": "demo-0.9.0",
                 "product_version": "0.9.0", "content_hash": "h",
                 "counts": {"faq": 1, "docs": 0, "codemap": 0}, "skipped": [], "errors": [],
                 "last_ingest_at": "2026-10-21T00:00:00Z"}]

    from backend import pack_ingest
    monkeypatch.setattr(pack_ingest, "ingest_registered_packs", fake_ingest)

    status, body = _call_match(routes.ingest_pack_route, "POST", "/packs/demo-0.9.0/ingest",
                               {"id": "demo-0.9.0"})
    assert status == 200 and body["ok"]
    assert body["ingest"]["counts"]["faq"] == 1
    # The route forces a re-ingest, scoped to the one pack-version.
    assert captured["force"] is True and captured["only"] == "demo-0-9-0"


def test_packs_health_shows_ingest_state(app):
    _call(routes.save_pack_settings, "PUT", "/settings/packs",
          {"packs": {"demo-0.9.0": PACK_09}}, app_state=app)
    # Before any ingest: health reports the pack but no ingest record.
    status, body = _call(routes.packs_health, "GET", "/packs/health")
    p = body["packs"][0]
    assert p["ingest"] is None and p["ingested"] is False

    # Record an ingest, then health reflects it.
    from backend.db import get_db, set_pack_ingest
    conn = get_db(app.db_path)
    set_pack_ingest(conn, "demo-0-9-0", {"content_hash": "h", "counts": {"faq": 1},
                                         "last_ingest_at": "2026-10-21T00:00:00Z", "errors": []})
    conn.commit()
    conn.close()
    status, body = _call(routes.packs_health, "GET", "/packs/health")
    p = body["packs"][0]
    assert p["ingested"] is True and p["ingest"]["counts"]["faq"] == 1
