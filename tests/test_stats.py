"""Tests for backend/routes.py: compute_stats on a seeded temp DB, plus the approve
posting flow and the retry route against a fake teams_post (no network, no gateway)."""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import sys
import types
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from aiohttp.test_utils import make_mocked_request  # noqa: E402

from backend import routes  # noqa: E402
from backend.db import get_db, init_db  # noqa: E402

NOW = dt.datetime(2026, 10, 3, 12, 0, tzinfo=dt.timezone.utc)


def _iso(ts: dt.datetime) -> str:
    return ts.strftime("%Y-%m-%dT%H:%M:%SZ")


@pytest.fixture
def db_path(tmp_path):
    path = tmp_path / "vse.db"
    init_db(path)
    return path


@pytest.fixture
def conn(db_path):
    c = get_db(db_path)
    yield c
    c.close()


def _channel(conn, cid, mode, product="kirocrew", disclosure=None):
    conn.execute(
        "INSERT INTO channels (id, team_id, thread_id, product, mode, default_version, created_at, disclosure) "
        "VALUES (?, ?, ?, ?, ?, '0.9.0', ?, ?)",
        (cid, f"team-{cid}", f"19:thread-{cid}@thread.tacv2", product, mode, _iso(NOW), disclosure))


def _question(conn, qid, cid, status, received, posted_after_min=None, text=None):
    posted_at = _iso(received + dt.timedelta(minutes=posted_after_min)) if posted_after_min is not None else None
    conn.execute(
        "INSERT INTO questions (id, channel_id, teams_message_id, author, text, received_at, product, version, "
        "status, posted_at) VALUES (?, ?, ?, 'asker', ?, ?, 'kirocrew', '0.9.0', ?, ?)",
        (qid, cid, f"root-{qid}", text or f"question {qid}", _iso(received), status, posted_at))


def _draft(conn, did, qid, needs_human=0, text="draft answer"):
    conn.execute(
        "INSERT INTO drafts (id, question_id, answer_text, citations, confidence, needs_human, version, created_at) "
        "VALUES (?, ?, ?, '[]', 0.8, ?, '0.9.0', ?)", (did, qid, text, needs_human, _iso(NOW)))


def _review(conn, did, verdict):
    conn.execute("INSERT INTO reviews (draft_id, verdict, reviewer, created_at) VALUES (?, ?, 'rev', ?)",
                 (did, verdict, _iso(NOW)))


def _event(conn, qid, kind, payload=None, cost=None):
    conn.execute("INSERT INTO events (question_id, kind, payload, cost_usd, created_at) VALUES (?, ?, ?, ?, ?)",
                 (qid, kind, json.dumps(payload or {}), cost, _iso(NOW)))


def _retrieved(conn, qid, top, sources):
    hits = [{"source": s, "uri": f"vse://kirocrew/{s}", "score": top, "rank": i + 1} for i, s in enumerate(sources)]
    _event(conn, qid, "retrieved", {"hits": hits, "top_score": top})


@pytest.fixture
def seeded(conn):
    h = dt.timedelta(hours=1)
    _channel(conn, 1, "review")
    _channel(conn, 2, "auto")
    # q1: reviewed post after 10 min, like, two cost events.
    _question(conn, 1, 1, "posted", NOW - 2 * h, posted_after_min=10)
    _draft(conn, 1, 1)
    _review(conn, 1, "approved")
    _retrieved(conn, 1, 0.03, ["docs", "faq"])
    _event(conn, 1, "drafted", cost=0.01)
    _event(conn, 1, "classified", cost=0.02)
    _event(conn, 1, "reaction", {"emoji": "like", "user": "u"})
    # q2: edited then posted after 30 min, dislike.
    _question(conn, 2, 1, "posted", NOW - 24 * h, posted_after_min=30)
    _draft(conn, 2, 2)
    _review(conn, 2, "edited")
    _retrieved(conn, 2, 0.02, ["answers"])
    _event(conn, 2, "drafted", cost=0.03)
    _event(conn, 2, "reaction", {"emoji": "dislike", "user": "u"})
    # q3: rejected, weak retrieval -> knowledge gap.
    _question(conn, 3, 1, "rejected", NOW - 72 * h)
    _draft(conn, 3, 3)
    _review(conn, 3, "rejected")
    _retrieved(conn, 3, 0.01, [])
    # q4: auto post after 2 min, no review.
    _question(conn, 4, 2, "posted", NOW - 1 * h, posted_after_min=2)
    _draft(conn, 4, 4)
    _retrieved(conn, 4, 0.05, ["docs"])
    _event(conn, 4, "drafted", cost=0.04)
    # q5: draft needs a human -> escalation and gap.
    _question(conn, 5, 2, "review", NOW - 5 * h)
    _draft(conn, 5, 5, needs_human=1)
    _retrieved(conn, 5, 0.04, ["faq"])
    # q6: answerer reply without JSON.
    _question(conn, 6, 2, "unparsed", NOW - 6 * h)
    _event(conn, 6, "unparsed", {"raw": "prose"})
    # q7: outside the 7-day window, inside 30 days.
    _question(conn, 7, 1, "approved", NOW - 20 * 24 * h)
    _draft(conn, 7, 7)
    _review(conn, 7, "approved")
    conn.commit()
    return conn


# ── compute_stats ─────────────────────────────────────────────────────────────

def test_summary_over_seven_days(seeded):
    s = routes.compute_stats(seeded, None, 7, now=NOW)["summary"]
    assert s["volume"] == 6
    assert s["answered"] == 3 and s["answered_rate"] == 0.5
    assert (s["posts"], s["auto_posts"], s["reviewed_posts"]) == (3, 1, 2)
    assert s["median_minutes_to_post"] == 10.0          # median of 10, 30, 2
    assert s["reviews"] == 3
    assert s["approval_rate"] == round(2 / 3, 4)         # approved + edited over all reviews
    assert s["edit_rate"] == 0.5                         # edited over approved + edited
    assert (s["likes"], s["dislikes"]) == (1, 1)
    assert s["escalations"] == 1 and s["unparsed"] == 1


def test_cost_and_source_usage(seeded):
    s = routes.compute_stats(seeded, None, 7, now=NOW)["summary"]
    assert s["cost_usd"] == pytest.approx(0.10)
    assert s["cost_per_question_usd"] == pytest.approx(0.10 / 6, abs=1e-6)
    assert s["cost_per_answered_usd"] == pytest.approx(0.10 / 3, abs=1e-6)
    assert s["source_usage"] == {"docs": 2, "faq": 2, "answers": 1}


def test_groups_per_channel_and_product(seeded):
    groups = {g["channel_id"]: g for g in routes.compute_stats(seeded, None, 7, now=NOW)["groups"]}
    assert set(groups) == {1, 2}
    g1, g2 = groups[1], groups[2]
    assert (g1["product"], g1["mode"], g1["volume"]) == ("kirocrew", "review", 3)
    assert g1["median_minutes_to_post"] == 20.0         # even count: mean of 10 and 30
    assert (g1["auto_posts"], g1["reviewed_posts"]) == (0, 2)
    assert (g2["auto_posts"], g2["reviewed_posts"], g2["median_minutes_to_post"]) == (1, 0, 2.0)
    assert g2["escalations"] == 1 and g2["unparsed"] == 1
    assert g2["cost_usd"] == pytest.approx(0.04)
    assert g2["approval_rate"] is None                   # no review in channel 2


def test_knowledge_gaps_newest_first(seeded):
    gaps = routes.compute_stats(seeded, None, 7, now=NOW)["knowledge_gaps"]
    assert [g["question_id"] for g in gaps] == [5, 3]
    assert gaps[0]["reason"] == "needs human"
    assert gaps[1]["reason"] == "low retrieval score" and gaps[1]["top_score"] == 0.01


def test_gaps_capped_at_ten(conn):
    _channel(conn, 1, "review")
    for i in range(1, 13):
        _question(conn, i, 1, "review", NOW - dt.timedelta(minutes=i))
        _draft(conn, i, i, needs_human=1)
    conn.commit()
    gaps = routes.compute_stats(conn, None, 7, now=NOW)["knowledge_gaps"]
    assert [g["question_id"] for g in gaps] == list(range(1, 11))


def test_window_and_channel_filter(seeded):
    month = routes.compute_stats(seeded, None, 30, now=NOW)
    assert month["summary"]["volume"] == 7 and month["summary"]["answered"] == 4
    only2 = routes.compute_stats(seeded, 2, 7, now=NOW)
    assert only2["summary"]["volume"] == 3 and [g["channel_id"] for g in only2["groups"]] == [2]
    assert only2["summary"]["cost_usd"] == pytest.approx(0.04)


def test_all_time_fields_kept(seeded):
    out = routes.compute_stats(seeded, None, 7, now=NOW)
    assert out["totals"] == {"channels": 2, "questions": 7, "drafts": 6, "reviews": 4}
    assert out["questions_by_status"]["posted"] == 3
    assert out["review_verdicts"] == {"approved": 2, "edited": 1, "rejected": 1}
    for key in ("questions_by_channel", "drafts", "usage"):
        assert key in out


def test_empty_db(conn):
    s = routes.compute_stats(conn, None, 7, now=NOW)["summary"]
    assert s["volume"] == 0
    assert s["answered_rate"] is None and s["median_minutes_to_post"] is None
    assert s["cost_per_question_usd"] is None and s["source_usage"] == {}


# ── approve posting / retry (handlers, fake teams_post) ──────────────────────

class FakeTeams:
    def __init__(self, results):
        self.results = list(results)
        self.calls = []

    def post_reply(self, channel, root_message_id, text, *, disclosure):
        self.calls.append({"channel": channel, "root": root_message_id, "text": text, "disclosure": disclosure})
        return self.results.pop(0)


@pytest.fixture
def app(db_path, monkeypatch):
    """routes wired to the temp DB, a fake knowledge write and a fake Teams client."""
    monkeypatch.setattr(routes, "get_db", lambda: get_db(db_path))
    monkeypatch.setattr(routes, "_SCHEMA_READY", True)
    writes = []

    async def fake_write_answer(**kw):
        writes.append(kw)
        return {"key": "k"}

    import backend.ingest
    monkeypatch.setattr(backend.ingest, "write_answer", fake_write_answer)

    async def empty_body(_request):
        return {}

    monkeypatch.setattr(routes, "_read_json", empty_body)

    def install(results):
        fake = FakeTeams(results)
        module = types.ModuleType("backend.teams_post")
        module.post_reply = fake.post_reply
        monkeypatch.setitem(sys.modules, "backend.teams_post", module)
        return fake

    return SimpleNamespace(db_path=db_path, writes=writes, install=install)


CTX = SimpleNamespace(scrub=SimpleNamespace(outbound=lambda t: SimpleNamespace(text=t.replace("SECRET", "[redacted]"))))


def _call(handler, path, qid):
    async def go():
        req = make_mocked_request("POST", path, match_info={"id": str(qid)})
        req["user"] = {"id": "tester"}
        resp = await handler(req, CTX)
        return resp.status, json.loads(resp.body)
    return asyncio.run(go())


def _seed_question(db_path, mode, status="review", disclosure=None):
    c = get_db(db_path)
    _channel(c, 1, mode, disclosure=disclosure)
    _question(c, 1, 1, status, NOW)
    _draft(c, 1, 1, text="Answer with SECRET")
    c.commit()
    c.close()


def _row(db_path, sql, *args):
    c = get_db(db_path)
    try:
        return c.execute(sql, args).fetchall()
    finally:
        c.close()


def test_approve_posts_once_in_review_mode(app):
    _seed_question(app.db_path, "review")
    teams = app.install([{"ok": True, "message_id": "m1", "error": None}])
    status, body = _call(routes.approve_question, "/questions/1/approve", 1)
    assert status == 200 and body["posting"] == "posted" and body["status"] == "posted"
    assert len(teams.calls) == 1
    call = teams.calls[0]
    assert call["root"] == "root-1" and call["text"] == "Answer with [redacted]"
    assert call["channel"]["thread_id"] == "19:thread-1@thread.tacv2"
    assert call["disclosure"] == routes.DEFAULT_DISCLOSURE
    q = _row(app.db_path, "SELECT status, posted_message_id, posted_at FROM questions WHERE id = 1")[0]
    assert q["status"] == "posted" and q["posted_message_id"] == "m1" and q["posted_at"]
    kinds = [r["kind"] for r in _row(app.db_path, "SELECT kind FROM events ORDER BY id")]
    assert kinds == ["review_approved", "posted"]
    assert len(app.writes) == 1

    status, _ = _call(routes.approve_question, "/questions/1/approve", 1)
    assert status == 409 and len(teams.calls) == 1   # never posted twice


def test_post_failure_keeps_approval_then_resumes(app):
    _seed_question(app.db_path, "auto", disclosure="Custom bot")
    teams = app.install([{"ok": False, "message_id": None, "error": "HTTP 503"},
                         {"ok": True, "message_id": "m2", "error": None}])
    status, body = _call(routes.approve_question, "/questions/1/approve", 1)
    assert status == 200 and body["posting"] == "failed" and body["status"] == "approved"
    assert body["posting_error"] == "HTTP 503"
    assert _row(app.db_path, "SELECT status FROM questions WHERE id = 1")[0]["status"] == "approved"
    assert [r["kind"] for r in _row(app.db_path, "SELECT kind FROM events ORDER BY id")] == ["review_approved", "post_failed"]

    status, body = _call(routes.approve_question, "/questions/1/approve", 1)
    assert status == 200 and body["resumed"] is True and body["posting"] == "posted"
    assert teams.calls[1]["disclosure"] == "Custom bot"
    assert len(_row(app.db_path, "SELECT id FROM reviews")) == 1   # no second review
    assert _row(app.db_path, "SELECT posted_message_id FROM questions WHERE id = 1")[0][0] == "m2"


def test_shadow_mode_never_posts(app):
    _seed_question(app.db_path, "shadow")
    teams = app.install([])
    status, body = _call(routes.approve_question, "/questions/1/approve", 1)
    assert status == 200 and body["posting"] == "shadow" and body["status"] == "approved"
    assert teams.calls == []
    assert _row(app.db_path, "SELECT posted_message_id FROM questions WHERE id = 1")[0][0] is None


def test_retry_requeues_only_allowed_statuses(app):
    _seed_question(app.db_path, "review", status="unparsed")
    status, body = _call(routes.retry_question, "/questions/1/retry", 1)
    assert status == 200 and body["status"] == "queued" and body["previous_status"] == "unparsed"
    assert _row(app.db_path, "SELECT status FROM questions WHERE id = 1")[0][0] == "queued"
    status, _ = _call(routes.retry_question, "/questions/1/retry", 1)
    assert status == 409   # queued is not retryable


# ── credits from Kiro Crew usage telemetry ────────────────────────────────────

def test_app_credits_reads_only_this_app_in_window(tmp_path):
    import json
    from backend import telemetry
    rows = [
        {"ts": "2026-10-03T13:00:00+02:00", "slot": "subagent:aaa", "app": "virtual-support-engineer", "credits": 0.5},
        {"ts": "2026-10-03T13:01:00+02:00", "slot": "subagent:aaa", "app": "virtual-support-engineer", "credits": 0.25},
        {"ts": "2026-10-03T13:02:00+02:00", "slot": "subagent:bbb", "app": "virtual-support-engineer", "credits": 1.0},
        {"ts": "2026-10-03T13:03:00+02:00", "slot": "subagent:ccc", "app": "other-app", "credits": 9.0},
        {"ts": "2026-09-01T13:00:00+02:00", "slot": "subagent:old", "app": "virtual-support-engineer", "credits": 9.0},
        {"ts": "2026-10-03T13:04:00+02:00", "slot": "subagent:bad", "app": "virtual-support-engineer", "credits": "nan"},
    ]
    (tmp_path / "2026-10-03.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\nnot json\n")
    u = telemetry.app_credits(NOW - dt.timedelta(days=7), NOW, directory=tmp_path)
    assert u["available"] is True
    assert u["by_spawn"]["aaa"] == 0.75 and u["by_spawn"]["bbb"] == 1.0
    assert "ccc" not in u["by_spawn"] and "old" not in u["by_spawn"]
    assert u["total"] == 1.75


def test_app_credits_unavailable_when_no_shard(tmp_path):
    from backend import telemetry
    u = telemetry.app_credits(NOW - dt.timedelta(days=1), NOW, directory=tmp_path / "missing")
    assert u["available"] is False and u["total"] == 0.0


def test_stats_attributes_credits_by_spawn_id(seeded):
    _event(seeded, 1, "spawned", {"spawn_id": "aaa"})
    _event(seeded, 1, "drafted", {"spawn_id": "aaa"})        # same spawn counted once
    _event(seeded, 1, "vision", {"ok": True, "spawn_id": "vvv"})
    _event(seeded, 2, "spawned", {"spawn_id": "bbb"})
    usage = {"by_spawn": {"aaa": 0.75, "vvv": 0.25, "bbb": 1.0, "golden": 2.0}, "total": 4.0, "available": True}
    st = routes.compute_stats(seeded, None, 7, now=NOW, usage=usage)
    assert st["summary"]["credits"] == 2.0
    assert st["credits_total"] == 4.0 and st["credits_other"] == 2.0
    assert st["credits_available"] is True
