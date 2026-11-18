"""Tests for the poller's question intake and learning signals (no network)."""

from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend import poller  # noqa: E402
from backend.db import get_db, init_db  # noqa: E402

TOKEN = "test-graph-token"


def _iso(delta: timedelta) -> str:
    return (datetime.now(timezone.utc) + delta).isoformat()


def _graph_ts(delta: timedelta) -> str:
    """Graph-style timestamp: milliseconds and a Z suffix."""
    ts = datetime.now(timezone.utc) + delta
    return ts.strftime("%Y-%m-%dT%H:%M:%S.") + f"{ts.microsecond // 1000:03d}Z"


def _user(name: str) -> dict:
    return {"user": {"id": f"id-{name}", "displayName": name}, "application": None}


def _msg(msg_id: str, text: str, sender: dict, *, created: str | None = None, **extra) -> dict:
    msg = {
        "id": msg_id,
        "messageType": "message",
        "createdDateTime": created or _graph_ts(timedelta(0)),
        "from": sender,
        "body": {"contentType": "html", "content": text},
    }
    msg.update(extra)
    return msg


class FakeResponse:
    def __init__(self, payload: dict | None, status: int = 200):
        self._payload = payload or {}
        self.status_code = status

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code} Client Error")

    def json(self) -> dict:
        return self._payload


class FakeGraph:
    """Routes requests.get by URL: channel messages by thread id, replies by root id."""

    def __init__(self):
        self.messages: dict[str, list[dict]] = {}
        self.replies: dict[str, list[dict]] = {}
        self.failing: set[str] = set()
        self.calls: list[str] = []

    def get(self, url, headers=None, timeout=None):
        assert headers["Authorization"] == f"Bearer {TOKEN}"
        self.calls.append(url)
        for key in self.failing:
            if key in url:
                return FakeResponse(None, status=500)
        if "/replies" in url:
            root = url.split("/messages/")[1].split("/replies")[0]
            return FakeResponse({"value": self.replies.get(root, [])})
        thread = url.split("/channels/")[1].split("/messages")[0]
        return FakeResponse({"value": self.messages.get(thread, [])})


class FakeProvider:
    def __init__(self, storage_dir=None):
        self.storage_dir = storage_dir

    def get_credential(self) -> dict:
        return {"token": TOKEN, "tokens": {"graph": TOKEN, "teams": "other"}}


@pytest.fixture
def env(tmp_path, monkeypatch):
    db_path = tmp_path / "vse.db"
    init_db(db_path)
    graph = FakeGraph()
    monkeypatch.setattr(poller, "DB_PATH", db_path)
    monkeypatch.setattr(poller, "TeamsBearerProvider", FakeProvider)
    monkeypatch.setattr(requests, "get", graph.get)
    conn = get_db(db_path)
    yield conn, graph
    conn.close()


def _add_channel(conn, thread_id: str) -> int:
    cur = conn.execute(
        "INSERT INTO channels (team_id, thread_id, product, mode, default_version, created_at) "
        "VALUES ('team-1', ?, 'kirocrew', 'shadow', '0.9.0', ?)",
        (thread_id, _iso(timedelta(0))),
    )
    conn.commit()
    return cur.lastrowid


def _add_posted_question(conn, channel_id: int, root_id: str, *, author: str = "Alice",
                         posted: timedelta = timedelta(hours=-1)) -> int:
    cur = conn.execute(
        "INSERT INTO questions (channel_id, teams_message_id, author, text, received_at, "
        "product, version, status, posted_at, posted_message_id) "
        "VALUES (?, ?, ?, 'How?', ?, 'kirocrew', '0.9.0', 'posted', ?, ?)",
        (channel_id, root_id, author, _iso(posted - timedelta(minutes=5)), _iso(posted),
         f"ours-{root_id}"),
    )
    conn.commit()
    return cur.lastrowid


def _cycle() -> str:
    """Run one cycle; return the Report text, or '' when the tick was skipped."""
    with pytest.raises((poller.Report, poller.Skip)) as info:
        poller.run_poll_cycle(None)
    return str(info.value) if isinstance(info.value, poller.Report) else ""


def test_bot_system_and_empty_messages_skipped_and_html_stripped(env):
    conn, graph = env
    _add_channel(conn, "chan-1")
    graph.messages["chan-1"] = [
        _msg("m-human", "<p>How do I set up&nbsp;<b>cron</b> &amp; jobs?</p>", _user("Alice")),
        _msg("m-app", "<p>I am a bot</p>",
             {"user": None, "application": {"id": "app", "displayName": "Bot"}}),
        _msg("m-noname", "<p>chatsvc bot</p>", {"user": {"id": "x", "displayName": None}}),
        _msg("m-system", "<systemEventMessage/>", _user("Alice"), messageType="systemEventMessage"),
        _msg("m-empty", "<p>&nbsp;</p><div></div>", _user("Bob")),
        _msg("m-reply", "<p>a reply</p>", _user("Bob"), replyToId="m-human"),
    ]

    report = _cycle()

    rows = conn.execute("SELECT teams_message_id, author, text, status FROM questions").fetchall()
    assert [tuple(r) for r in rows] == [("m-human", "Alice", "How do I set up cron & jobs?", "queued")]
    assert "1 new question" in report
    assert TOKEN not in report


def test_expert_reply_becomes_candidate_once(env):
    conn, graph = env
    channel_id = _add_channel(conn, "chan-1")
    qid = _add_posted_question(conn, channel_id, "root-1")
    graph.replies["root-1"] = [
        _msg("r-expert", "<p>Use <code>kirocrew cron add</code></p>", _user("Carol"),
             created=_graph_ts(timedelta(minutes=-10))),
        _msg("r-early", "<p>before our answer</p>", _user("Dave"),
             created=_graph_ts(timedelta(hours=-3))),
        _msg("r-bot", "<p>bot</p>", {"application": {"id": "app"}},
             created=_graph_ts(timedelta(minutes=-5))),
        _msg("ours-root-1", "<p>our answer</p>", _user("Maintainer"),
             created=_graph_ts(timedelta(minutes=-59))),
    ]

    _cycle()
    _cycle()

    rows = conn.execute(
        "SELECT question_id, kind, author, text, teams_message_id, status FROM candidates"
    ).fetchall()
    assert [tuple(r) for r in rows] == [
        (qid, "expert_reply", "Carol", "Use kirocrew cron add", "r-expert", "open")
    ]


def test_author_reply_becomes_followup_once(env):
    conn, graph = env
    channel_id = _add_channel(conn, "chan-1")
    qid = _add_posted_question(conn, channel_id, "root-1", author="Alice")
    graph.replies["root-1"] = [
        _msg("r-follow", "<p>Thanks, but what about &lt;Windows&gt;?</p>", _user("Alice"),
             created=_graph_ts(timedelta(minutes=-10))),
    ]

    _cycle()
    _cycle()

    events = conn.execute("SELECT question_id, kind, payload FROM events").fetchall()
    assert len(events) == 1
    assert events[0]["question_id"] == qid and events[0]["kind"] == "followup"
    payload = poller.json.loads(events[0]["payload"])
    assert payload == {"message_id": "r-follow", "author": "Alice",
                       "text": "Thanks, but what about <Windows>?", "kind": "question"}
    assert conn.execute("SELECT COUNT(*) FROM candidates").fetchone()[0] == 0
    # ...and it became ONE follow-up question in the same thread, answered next.
    rows = conn.execute("SELECT teams_message_id, status, parent_question_id, followup_kind "
                        "FROM questions WHERE parent_question_id IS NOT NULL").fetchall()
    assert [tuple(r) for r in rows] == [("root-1", "queued", qid, "question")]


def test_reaction_on_our_reply_recorded_once(env):
    conn, graph = env
    channel_id = _add_channel(conn, "chan-1")
    qid = _add_posted_question(conn, channel_id, "root-1")
    reactions = [
        {"reactionType": "like", "user": {"user": {"id": "id-bob", "displayName": "Bob"}}},
        {"reactionType": "like", "user": {"user": {"id": "id-bob", "displayName": "Bob"}}},
        {"reactionType": "dislike", "user": {"user": {"id": "id-eve", "displayName": None}}},
    ]
    graph.replies["root-1"] = [
        _msg("ours-root-1", "<p>our answer</p>", _user("Maintainer"),
             created=_graph_ts(timedelta(minutes=-59)), reactions=reactions),
    ]

    _cycle()
    _cycle()

    rows = conn.execute(
        "SELECT question_id, kind, payload FROM events ORDER BY id"
    ).fetchall()
    assert [(r["question_id"], r["kind"]) for r in rows] == [(qid, "reaction"), (qid, "reaction")]
    payloads = [poller.json.loads(r["payload"]) for r in rows]
    assert [(p["emoji"], p["user"]) for p in payloads] == [("like", "Bob"), ("dislike", "id-eve")]


def test_failing_channel_does_not_stop_the_next(env):
    conn, graph = env
    _add_channel(conn, "chan-bad")
    _add_channel(conn, "chan-good")
    graph.failing.add("/channels/chan-bad/")
    graph.messages["chan-good"] = [_msg("m-1", "<p>Question?</p>", _user("Alice"))]

    report = _cycle()

    ids = [r[0] for r in conn.execute("SELECT teams_message_id FROM questions")]
    assert ids == ["m-1"]
    assert "Failures: channel 1" in report


def test_failing_thread_does_not_stop_the_next(env):
    conn, graph = env
    channel_id = _add_channel(conn, "chan-1")
    _add_posted_question(conn, channel_id, "root-bad", posted=timedelta(hours=-1))
    qid = _add_posted_question(conn, channel_id, "root-good", posted=timedelta(hours=-2))
    graph.failing.add("/messages/root-bad/replies")
    graph.replies["root-good"] = [
        _msg("r-expert", "<p>Answer</p>", _user("Carol"), created=_graph_ts(timedelta(minutes=-1))),
    ]

    report = _cycle()

    rows = conn.execute("SELECT question_id FROM candidates").fetchall()
    assert [r[0] for r in rows] == [qid]
    assert "Failures: question" in report


def test_thread_scan_window_and_fetch_cap(env, monkeypatch):
    conn, graph = env
    channel_id = _add_channel(conn, "chan-1")
    _add_posted_question(conn, channel_id, "root-old", posted=timedelta(days=-8))
    _add_posted_question(conn, channel_id, "root-new", posted=timedelta(hours=-1))
    _add_posted_question(conn, channel_id, "root-mid", posted=timedelta(days=-2))
    monkeypatch.setattr(poller, "MAX_THREAD_FETCHES", 1)

    _cycle()

    reply_calls = [u for u in graph.calls if "/replies" in u]
    assert len(reply_calls) == 1 and "/messages/root-new/replies" in reply_calls[0]


def test_no_token_reports_without_leaking(env, monkeypatch):
    class NoGraph(FakeProvider):
        def get_credential(self):
            return {"token": TOKEN, "tokens": {"teams": TOKEN}}

    monkeypatch.setattr(poller, "TeamsBearerProvider", NoGraph)
    report = _cycle()
    assert "no Teams token" in report and TOKEN not in report
