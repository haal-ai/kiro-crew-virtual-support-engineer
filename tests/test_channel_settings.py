"""Tests for the channel settings in backend/routes.py: the Teams link parser, the
field validators, GET /models (fake kiro-cli process), the channel create/edit
routes, check-sharepoint (fake sharepoint module) and the approve route posting
through answer.post_answer (fake module). No network, no gateway."""

from __future__ import annotations

import asyncio
import json
import sys
import time
import types
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from aiohttp.test_utils import make_mocked_request  # noqa: E402

from backend import routes  # noqa: E402
from backend.db import get_db, init_db  # noqa: E402

VSE_TEST_LINK = (
    "https://teams.microsoft.com/l/channel/19%3Aexample-channel-identifier%40thread.tacv2"
    "/vse-test?groupId=22222222-2222-4222-8222-222222222222&tenantId=11111111-1111-4111-8111-111111111111"
    "&ngc=true&allowXTenantAccess=true"
)
VSE_TEST = {
    "team_id": "22222222-2222-4222-8222-222222222222",
    "thread_id": "19:example-channel-identifier@thread.tacv2",
    "name": "vse-test",
}
SP_URL = "https://contoso.sharepoint.com/sites/support/Shared%20Documents/vse"
MODELS_JSON = json.dumps({
    "models": [
        {"model_name": "auto", "model_id": "auto", "rate_multiplier": 1.0},
        {"model_name": "claude-sonnet-5", "model_id": "claude-sonnet-5", "rate_multiplier": 1.3},
        {"model_name": "claude-opus-5", "model_id": "claude-opus-5", "rate_multiplier": 2.2},
        {"model_name": "broken"},
    ],
    "default_model": "auto",
})


# ── parse_teams_link ──────────────────────────────────────────────────────────

def test_parse_real_vse_test_link():
    assert routes.parse_teams_link(VSE_TEST_LINK) == VSE_TEST


def test_parse_link_tolerates_spaces_and_trailing_slash():
    link = VSE_TEST_LINK.replace("/vse-test?", "/vse-test/?")
    assert routes.parse_teams_link(f"  {link}\n") == VSE_TEST


@pytest.mark.parametrize("url", [
    VSE_TEST_LINK.replace("teams.microsoft.com", "teams.evil.example"),
    VSE_TEST_LINK.replace("teams.microsoft.com", "teams.microsoft.com.evil.example"),
    VSE_TEST_LINK.replace("https://", "http://"),
])
def test_parse_link_rejects_other_hosts(url):
    with pytest.raises(ValueError, match="not a Teams channel link"):
        routes.parse_teams_link(url)


def test_parse_link_requires_group_id():
    link = VSE_TEST_LINK.replace("groupId=22222222-2222-4222-8222-222222222222&", "")
    with pytest.raises(ValueError, match="groupId"):
        routes.parse_teams_link(link)


@pytest.mark.parametrize("url, message", [
    ("", "empty"),
    (VSE_TEST_LINK.replace("/l/channel/", "/l/chat/"), "expected /l/channel/"),
    (VSE_TEST_LINK.replace("/vse-test?", "?"), "expected /l/channel/"),
    (VSE_TEST_LINK.replace("%40thread.tacv2", "%40thread.v2"), "valid channel id"),
    (VSE_TEST_LINK.replace("19%3A", "20%3A"), "valid channel id"),
    (VSE_TEST_LINK.replace("groupId=22222222-2222-4222-8222-222222222222", "groupId=not-a-guid"), "GUID"),
])
def test_parse_link_rejects_bad_shapes(url, message):
    with pytest.raises(ValueError, match=message):
        routes.parse_teams_link(url)


# ── validators ────────────────────────────────────────────────────────────────

def test_validate_model():
    ids = {"auto", "claude-sonnet-5"}
    assert routes.validate_model("", ids) is None
    assert routes.validate_model(None, ids) is None
    assert routes.validate_model(" claude-sonnet-5 ", ids) == "claude-sonnet-5"
    with pytest.raises(ValueError, match="unknown model"):
        routes.validate_model("gpt-9", ids)
    with pytest.raises(ValueError, match="model list is not available"):
        routes.validate_model("auto", set())


def test_validate_sharepoint_url():
    assert routes.validate_sharepoint_url("") is None
    assert routes.validate_sharepoint_url(None) is None
    assert routes.validate_sharepoint_url(f" {SP_URL} ") == SP_URL
    for bad in ("http://contoso.sharepoint.com/sites/x",
                "https://contoso.sharepoint.com.evil.example/sites/x",
                "https://evil.example/contoso.sharepoint.com",
                "https://sharepoint.com/sites/x",
                "https://user:pw@contoso.sharepoint.com/sites/x",
                "https://contoso.sharepoint.com:8443/sites/x",
                "ftp://contoso.sharepoint.com/x"):
        with pytest.raises(ValueError, match="sharepoint.com"):
            routes.validate_sharepoint_url(bad)
    with pytest.raises(ValueError, match="no spaces"):
        routes.validate_sharepoint_url("https://contoso.sharepoint.com/sites/x/Shared Documents")


def test_validate_disclosure():
    assert routes.validate_disclosure("") is None
    assert routes.validate_disclosure("  ") is None
    assert routes.validate_disclosure(" Support bot (AI) ") == "Support bot (AI)"
    assert routes.validate_disclosure("x" * 200) == "x" * 200
    with pytest.raises(ValueError, match="maximum is 200"):
        routes.validate_disclosure("x" * 201)
    with pytest.raises(ValueError, match="single line"):
        routes.validate_disclosure("line one\nline two")
    with pytest.raises(ValueError, match="text"):
        routes.validate_disclosure(["a list"])


def test_validate_auto_threshold():
    assert routes.validate_auto_threshold("") is None
    assert routes.validate_auto_threshold(None) is None
    assert routes.validate_auto_threshold(0.5) == 0.5
    assert routes.validate_auto_threshold(1) == 1.0
    assert routes.validate_auto_threshold("0.9") == 0.9
    for bad in (0.49, 1.01, "abc", True, float("nan"), [0.8]):
        with pytest.raises(ValueError, match="auto_threshold"):
            routes.validate_auto_threshold(bad)


# ── clean_channel_fields ──────────────────────────────────────────────────────

def test_clean_fields_from_link_with_empty_strings_as_null():
    values = routes.clean_channel_fields({
        "teams_link": VSE_TEST_LINK, "name": "", "product": "kirocrew", "mode": "draft",
        "supported_versions": ["0.9.0", " "], "default_version": "0.9.0", "model": "",
        "disclosure": "", "sharepoint_url": "", "auto_threshold": "",
        "id": 99, "created_at; DROP TABLE channels": "x",   # not columns: ignored
    }, creating=True)
    assert values == {**VSE_TEST, "product": "kirocrew", "mode": "shadow",
                      "supported_versions": '["0.9.0"]', "default_version": "0.9.0", "model": None,
                      "disclosure": None, "sharepoint_url": None, "auto_threshold": None}


def test_clean_fields_accepts_pack_id():
    values = routes.clean_channel_fields({"team_id": "t", "thread_id": "19:x@thread.tacv2",
                                          "product": "kirocrew", "pack_id": "kirocrew-0.11.0"},
                                         creating=True)
    assert values["pack_id"] == "kirocrew-0.11.0"
    # empty string stores NULL (no pack configured)
    cleared = routes.clean_channel_fields({"pack_id": ""}, creating=False)
    assert cleared == {"pack_id": None}


def test_clean_fields_explicit_name_and_ids():
    values = routes.clean_channel_fields({"teams_link": VSE_TEST_LINK, "name": "VSE test",
                                          "team_id": VSE_TEST["team_id"], "product": "kirocrew"},
                                         creating=True)
    assert values["name"] == "VSE test" and values["mode"] == "review"
    values = routes.clean_channel_fields({"team_id": "t", "thread_id": "19:x@thread.tacv2",
                                          "product": "kirocrew"}, creating=True)
    assert values["team_id"] == "t" and "name" not in values
    with pytest.raises(ValueError, match="does not match the Teams channel link"):
        routes.clean_channel_fields({"teams_link": VSE_TEST_LINK, "thread_id": "19:other@thread.tacv2",
                                     "product": "kirocrew"}, creating=True)


def test_clean_fields_required_and_mode():
    with pytest.raises(ValueError, match="missing required fields: team_id, thread_id.*Teams channel link"):
        routes.clean_channel_fields({"product": "kirocrew"}, creating=True)
    with pytest.raises(ValueError, match="mode must be one of"):
        routes.clean_channel_fields({"teams_link": VSE_TEST_LINK, "product": "p", "mode": "loud"}, creating=True)
    with pytest.raises(ValueError, match="product cannot be empty"):
        routes.clean_channel_fields({"product": " "}, creating=False)
    with pytest.raises(ValueError, match="mode must be one of"):
        routes.clean_channel_fields({"mode": ""}, creating=False)
    assert routes.clean_channel_fields({"sharepoint_url": "", "name": "n"}, creating=False) == {
        "sharepoint_url": None, "name": "n"}
    assert routes.clean_channel_fields({}, creating=False) == {}


# ── GET /models ───────────────────────────────────────────────────────────────

def test_parse_models_json():
    listing = routes.parse_models_json(MODELS_JSON)
    assert listing == {"models": [{"id": "auto", "rate_multiplier": 1.0},
                                  {"id": "claude-sonnet-5", "rate_multiplier": 1.3},
                                  {"id": "claude-opus-5", "rate_multiplier": 2.2}],
                       "default_model": "auto"}
    for bad in ("not json", "{}", '{"models": []}'):
        with pytest.raises(ValueError):
            routes.parse_models_json(bad)


class FakeProc:
    def __init__(self, out=b"", returncode=0, hang=False):
        self._out, self._rc, self._hang = out, returncode, hang
        self.returncode = None
        self.killed = False

    async def communicate(self):
        if self._hang:
            await asyncio.sleep(10)
        self.returncode = self._rc
        return self._out, None

    def kill(self):
        self.killed = True
        self.returncode = -9

    async def wait(self):
        return self.returncode


@pytest.fixture
def kiro_cli(monkeypatch):
    """A fake kiro-cli: set .procs to the processes the next runs return."""
    state = SimpleNamespace(procs=[], calls=[])

    async def fake_exec(*args, **kwargs):
        state.calls.append(args)
        assert "shell" not in kwargs
        return state.procs.pop(0)

    monkeypatch.setattr(routes, "_MODELS_CACHE", None)
    monkeypatch.setattr(routes, "_kiro_cli", lambda: "/fake/kiro-cli")
    monkeypatch.setattr(routes.asyncio, "create_subprocess_exec", fake_exec)
    return state


def test_models_runs_kiro_cli_once_then_caches(kiro_cli):
    kiro_cli.procs = [FakeProc(MODELS_JSON.encode())]
    first = asyncio.run(routes.load_models())
    assert [m["id"] for m in first["models"]] == ["auto", "claude-sonnet-5", "claude-opus-5"]
    assert first["default_model"] == "auto" and "error" not in first
    assert kiro_cli.calls == [("/fake/kiro-cli", "chat", "--list-models", "--format", "json")]
    assert asyncio.run(routes.load_models()) == first
    assert len(kiro_cli.calls) == 1   # served from the cache


def test_models_failure_returns_last_cache_with_error(kiro_cli):
    kiro_cli.procs = [FakeProc(MODELS_JSON.encode()), FakeProc(b"", returncode=1)]
    good = asyncio.run(routes.load_models())
    routes._MODELS_CACHE["at"] = time.monotonic() - routes.MODELS_CACHE_SECS - 1   # expire it
    stale = asyncio.run(routes.load_models())
    assert stale["models"] == good["models"] and stale["stale"] is True
    assert "exited with status 1" in stale["error"]


def test_models_failure_without_cache_and_timeout(kiro_cli, monkeypatch):
    monkeypatch.setattr(routes, "MODELS_TIMEOUT_SECS", 0.05)
    hung = FakeProc(hang=True)
    kiro_cli.procs = [hung]
    listing = asyncio.run(routes.load_models())
    assert listing["models"] == [] and "timed out" in listing["error"] and hung.killed

    async def go():
        resp = await routes.get_models(make_mocked_request("GET", "/models"), None)
        return resp.status, json.loads(resp.body)

    kiro_cli.procs = [FakeProc(b"garbage")]
    status, body = asyncio.run(go())
    assert status == 200 and body["ok"] is False and body["models"] == [] and body["error"]


# ── channel routes ────────────────────────────────────────────────────────────

CTX = SimpleNamespace(scrub=SimpleNamespace(outbound=lambda t: SimpleNamespace(text=t.replace("SECRET", "[redacted]"))))


@pytest.fixture
def app(tmp_path, monkeypatch):
    """routes wired to a temp DB, a request body you set, and a fixed model list."""
    db_path = tmp_path / "vse.db"
    init_db(db_path)
    monkeypatch.setattr(routes, "get_db", lambda: get_db(db_path))
    monkeypatch.setattr(routes, "_SCHEMA_READY", True)
    state = SimpleNamespace(db_path=db_path, body={})

    async def read_body(_request):
        return state.body

    async def models():
        return routes.parse_models_json(MODELS_JSON)

    monkeypatch.setattr(routes, "_read_json", read_body)
    monkeypatch.setattr(routes, "load_models", models)
    return state


def _call(handler, method, path, body=None, match_info=None, app_state=None):
    if app_state is not None:
        app_state.body = body or {}

    async def go():
        req = make_mocked_request(method, path, match_info=match_info or {})
        req["user"] = {"id": "tester"}
        resp = await handler(req, CTX)
        return resp.status, json.loads(resp.body)
    return asyncio.run(go())


def _channel_row(db_path, cid):
    c = get_db(db_path)
    try:
        return dict(c.execute("SELECT * FROM channels WHERE id = ?", (cid,)).fetchone())
    finally:
        c.close()


def test_create_channel_from_link_then_edit(app):
    status, body = _call(routes.create_channel, "POST", "/channels", {
        "teams_link": VSE_TEST_LINK, "name": "", "product": "kirocrew", "mode": "review",
        "supported_versions": ["0.9.0"], "default_version": "0.9.0", "model": "claude-sonnet-5",
        "disclosure": "", "sharepoint_url": SP_URL, "auto_threshold": 0.9}, app_state=app)
    assert status == 201, body
    ch = body["channel"]
    assert (ch["team_id"], ch["thread_id"], ch["name"]) == (VSE_TEST["team_id"], VSE_TEST["thread_id"], "vse-test")
    assert ch["model"] == "claude-sonnet-5" and ch["sharepoint_url"] == SP_URL and ch["auto_threshold"] == 0.9
    assert ch["disclosure"] is None and ch["supported_versions"] == ["0.9.0"]

    status, body = _call(routes.update_channel, "PATCH", "/channels/1", {
        "name": "VSE test", "model": "", "sharepoint_url": "", "disclosure": "Bot (AI)", "auto_threshold": ""},
        match_info={"id": "1"}, app_state=app)
    assert status == 200, body
    row = _channel_row(app.db_path, 1)
    assert row["name"] == "VSE test" and row["model"] is None and row["sharepoint_url"] is None
    assert row["disclosure"] == "Bot (AI)" and row["auto_threshold"] is None
    assert row["thread_id"] == VSE_TEST["thread_id"]   # kept


def test_channel_routes_reject_bad_fields(app):
    for bad, message in (({"model": "gpt-9"}, "unknown model"),
                         ({"sharepoint_url": "https://evil.example/x"}, "sharepoint.com"),
                         ({"disclosure": "x" * 201}, "maximum is 200"),
                         ({"auto_threshold": 0.2}, "auto_threshold"),
                         ({"teams_link": "https://example.com/l/channel/a/b"}, "not a Teams channel link")):
        status, body = _call(routes.create_channel, "POST", "/channels",
                             {"teams_link": VSE_TEST_LINK, "product": "kirocrew", **bad}, app_state=app)
        assert status == 400 and message in body["error"], (bad, body)
    status, body = _call(routes.update_channel, "PATCH", "/channels/7", {"name": "x"},
                         match_info={"id": "7"}, app_state=app)
    assert status == 404
    status, body = _call(routes.update_channel, "PATCH", "/channels/7", {"unknown": 1},
                         match_info={"id": "7"}, app_state=app)
    assert status == 400 and "nothing to update" in body["error"]


def _seed_channel(db_path, mode="review", sharepoint_url=SP_URL):
    c = get_db(db_path)
    c.execute("INSERT INTO channels (id, team_id, thread_id, name, product, mode, default_version, "
              "created_at, sharepoint_url) VALUES (1, ?, ?, 'vse-test', 'kirocrew', ?, '0.9.0', "
              "'2026-10-03T12:00:00Z', ?)", (VSE_TEST["team_id"], VSE_TEST["thread_id"], mode, sharepoint_url))
    c.commit()
    c.close()


@pytest.fixture
def fake_sharepoint(monkeypatch):
    calls = []

    def check_folder(url):
        calls.append(url)
        return {"ok": True, "drive_id": "d1", "item_id": "i1", "web_url": url, "error": None}

    module = types.ModuleType("backend.sharepoint")
    module.check_folder = check_folder
    monkeypatch.setitem(sys.modules, "backend.sharepoint", module)
    return calls


def test_check_sharepoint_stored_and_typed_url(app, fake_sharepoint):
    _seed_channel(app.db_path)
    status, body = _call(routes.check_channel_sharepoint, "POST", "/channels/1/check-sharepoint", {},
                         match_info={"id": "1"}, app_state=app)
    assert status == 200 and body["ok"] is True and body["drive_id"] == "d1"
    other = "https://contoso.sharepoint.com/sites/other"
    status, body = _call(routes.check_channel_sharepoint, "POST", "/channels/1/check-sharepoint",
                         {"sharepoint_url": other}, match_info={"id": "1"}, app_state=app)
    assert status == 200 and body["web_url"] == other
    status, body = _call(routes.check_sharepoint_url, "POST", "/sharepoint/check",
                         {"sharepoint_url": "http://contoso.sharepoint.com/x"}, app_state=app)
    assert status == 400
    assert fake_sharepoint == [SP_URL, other]   # the invalid URL never reached check_folder


def test_check_sharepoint_errors(app, fake_sharepoint, monkeypatch):
    _seed_channel(app.db_path, sharepoint_url=None)
    status, body = _call(routes.check_channel_sharepoint, "POST", "/channels/1/check-sharepoint", {},
                         match_info={"id": "1"}, app_state=app)
    assert status == 400 and "no SharePoint folder" in body["error"]
    status, _ = _call(routes.check_channel_sharepoint, "POST", "/channels/9/check-sharepoint", {},
                      match_info={"id": "9"}, app_state=app)
    assert status == 404
    monkeypatch.setitem(sys.modules, "backend.sharepoint", None)   # import fails
    status, body = _call(routes.check_sharepoint_url, "POST", "/sharepoint/check",
                         {"sharepoint_url": SP_URL}, app_state=app)
    assert status == 503 and "not available" in body["error"]
    assert fake_sharepoint == []


# ── approve posts through answer.post_answer ──────────────────────────────────

ATTACHMENTS = [{"name": "fix-steps.md", "content": "1. restart"}]


@pytest.fixture
def fake_answer(app, monkeypatch):
    """A fake answer module (post_answer) and a fake knowledge write."""
    state = SimpleNamespace(calls=[], results=[])

    async def post_answer(channel, question, text, attachments, *, ctx=None, links=None):
        state.calls.append({"channel": channel, "question": question, "text": text,
                            "attachments": attachments, "ctx": ctx})
        return state.results.pop(0)

    module = types.ModuleType("backend.answer")
    module.post_answer = post_answer
    monkeypatch.setitem(sys.modules, "backend.answer", module)

    async def fake_write_answer(**kw):
        return {"key": "k"}

    import backend.ingest
    monkeypatch.setattr(backend.ingest, "write_answer", fake_write_answer)
    return state


def _seed_question(db_path, mode="review"):
    _seed_channel(db_path, mode=mode)
    c = get_db(db_path)
    c.execute("INSERT INTO questions (id, channel_id, teams_message_id, author, text, received_at, product, "
              "version, status) VALUES (1, 1, 'root-1', 'asker', 'how?', '2026-10-03T12:00:00Z', 'kirocrew', "
              "'0.9.0', 'review')")
    c.execute("INSERT INTO drafts (id, question_id, answer_text, citations, confidence, needs_human, version, "
              "created_at, attachments) VALUES (1, 1, 'Answer with SECRET', '[]', 0.9, 0, '0.9.0', "
              "'2026-10-03T12:01:00Z', ?)", (json.dumps(ATTACHMENTS),))
    c.commit()
    c.close()


def test_approve_posts_with_attachments_and_returns_uploads(app, fake_answer):
    _seed_question(app.db_path)
    upload = {"name": "fix-steps.md", "ok": True, "web_url": f"{SP_URL}/question-1/fix-steps.md", "error": None}
    fake_answer.results = [{"ok": True, "message_id": "m1", "error": None, "uploads": [upload]}]
    status, body = _call(routes.approve_question, "POST", "/questions/1/approve", {},
                         match_info={"id": "1"}, app_state=app)
    assert status == 200 and body["posting"] == "posted" and body["status"] == "posted"
    assert body["uploads"] == [upload]
    call = fake_answer.calls[0]
    assert call["text"] == "Answer with [redacted]" and call["attachments"] == ATTACHMENTS
    assert call["question"]["id"] == 1 and call["question"]["teams_message_id"] == "root-1"
    assert call["channel"]["sharepoint_url"] == SP_URL and call["ctx"] is CTX
    c = get_db(app.db_path)
    posted = json.loads(c.execute("SELECT payload FROM events WHERE kind = 'posted'").fetchone()[0])
    c.close()
    assert posted == {"message_id": "m1", "uploads": [{"name": "fix-steps.md", "ok": True}]}

    status, _ = _call(routes.approve_question, "POST", "/questions/1/approve", {},
                      match_info={"id": "1"}, app_state=app)
    assert status == 409 and len(fake_answer.calls) == 1   # never posted twice


def test_approve_post_failure_then_resume_keeps_attachments(app, fake_answer):
    _seed_question(app.db_path, mode="auto")
    fake_answer.results = [{"ok": False, "message_id": None, "error": "HTTP 503 SECRET", "uploads": []},
                           {"ok": True, "message_id": "m2", "error": None, "uploads": []}]
    status, body = _call(routes.approve_question, "POST", "/questions/1/approve", {},
                         match_info={"id": "1"}, app_state=app)
    assert status == 200 and body["posting"] == "failed" and body["posting_error"] == "HTTP 503 [redacted]"
    assert body["status"] == "approved" and body["uploads"] == []
    status, body = _call(routes.approve_question, "POST", "/questions/1/approve", {},
                         match_info={"id": "1"}, app_state=app)
    assert status == 200 and body["resumed"] is True and body["posting"] == "posted"
    assert fake_answer.calls[1]["attachments"] == ATTACHMENTS


def test_approve_in_shadow_mode_never_calls_post_answer(app, fake_answer):
    _seed_question(app.db_path, mode="shadow")
    status, body = _call(routes.approve_question, "POST", "/questions/1/approve", {},
                         match_info={"id": "1"}, app_state=app)
    assert status == 200 and body["posting"] == "shadow" and fake_answer.calls == []


# ── registration ──────────────────────────────────────────────────────────────

def test_new_routes_registered_without_reserved_names():
    reserved = {"config", "dev", "disable", "enable", "manifest", "migrate-cleanup", "open", "token",
                "uninstall", "update"}
    table = {(r.method, r.path) for r in routes.register_routes(None)}
    assert {("GET", "/models"), ("POST", "/channels/{id}/check-sharepoint"),
            ("POST", "/sharepoint/check")} <= table
    assert not {path.strip("/").split("/")[0] for _, path in table} & reserved
