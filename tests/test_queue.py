"""Rejecting a draft keeps the question open; only closing ends it; a closed one can be reopened."""
import asyncio
import json
from types import SimpleNamespace

import pytest
from aiohttp.test_utils import make_mocked_request

from backend import routes
from backend.db import get_db, init_db


@pytest.fixture
def state(tmp_path, monkeypatch):
    path = tmp_path / "vse.db"
    init_db(path)
    monkeypatch.setattr(routes, "get_db", lambda: get_db(path))
    monkeypatch.setattr(routes, "_SCHEMA_READY", True)
    st = SimpleNamespace(path=path, body={})

    async def read_body(_request):
        return st.body
    monkeypatch.setattr(routes, "_read_json", read_body)
    c = get_db(path)
    c.execute("INSERT INTO channels (id, product, mode) VALUES (1, 'kirocrew', 'review')")
    c.execute("INSERT INTO questions (id, channel_id, text, status) VALUES (5, 1, 'q?', 'review')")
    c.execute("INSERT INTO drafts (id, question_id, answer_text, citations, confidence, needs_human) "
              "VALUES (9, 5, 'a', '[]', 0.8, 0)")
    c.commit()
    c.close()
    return st


def _call(st, handler, body=None):
    st.body = body or {}

    async def go():
        req = make_mocked_request("POST", "/x", match_info={"id": "5"})
        req["user"] = {"id": "tester"}
        resp = await handler(req, None)
        return resp.status, json.loads(resp.body)
    return asyncio.run(go())


def _row(st):
    c = get_db(st.path)
    try:
        q = c.execute("SELECT status FROM questions WHERE id = 5").fetchone()[0]
        verdicts = [r[0] for r in c.execute("SELECT verdict FROM reviews")]
        return q, verdicts
    finally:
        c.close()


def test_reject_draft_keeps_question_open_then_close_and_reopen(state):
    status, body = _call(state, routes.reject_question)
    assert status == 200 and body["status"] == "escalated" and not body["closed"]
    assert _row(state) == ("escalated", ["rejected"])

    status, body = _call(state, routes.reject_question, {"close": True, "reason": "duplicate"})
    assert status == 200 and body["closed"]
    assert _row(state) == ("rejected", ["rejected"])      # same draft not rejected twice

    status, body = _call(state, routes.reopen_question)
    assert status == 200 and _row(state)[0] == "escalated"
    status, _ = _call(state, routes.reopen_question)
    assert status == 409


def test_escalated_question_can_be_redrafted(state):
    _call(state, routes.reject_question)
    status, body = _call(state, routes.retry_question)
    assert status == 200 and body["status"] == "queued"


def test_save_draft_keeps_reviewer_text_and_history_lists_it(state):
    status, body = _call(state, routes.save_draft, {"answer_text": "My edited answer."})
    assert status == 200 and body["ok"] and not body.get("unchanged")
    status, body = _call(state, routes.save_draft, {"answer_text": "My edited answer."})
    assert body.get("unchanged") is True                      # same text twice = one version

    async def go():
        req = make_mocked_request("GET", "/x", match_info={"id": "5"})
        resp = await routes.list_drafts(req, None)
        return json.loads(resp.body)
    drafts = asyncio.run(go())["drafts"]
    assert [(d["answer_text"], d["origin"]) for d in drafts] == [("My edited answer.", "your edit"), ("a", "engineer")]
    status, _ = _call(state, routes.save_draft, {"answer_text": "  "})
    assert status == 400
