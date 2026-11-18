"""'We have seen your question': posted in the thread, question stays queued, no AI sentence."""
import asyncio

from backend import answer, db, teams_post


def _setup(tmp_path, monkeypatch, mode="review"):
    path = tmp_path / "vse.db"
    db.init_db(path)
    monkeypatch.setattr(answer, "get_db", lambda: db.get_db(path))
    monkeypatch.setattr(answer, "_SCHEMA_READY", True)
    conn = db.get_db(path)
    conn.execute("INSERT INTO channels (id, product, mode, team_id, thread_id) VALUES (1, 'kirocrew', ?, 't', '19:x@thread.tacv2')", (mode,))
    conn.execute("INSERT INTO questions (id, channel_id, teams_message_id, text, status) VALUES (5, 1, '111', 'Hard one?', 'review')")
    conn.commit()
    calls = []

    def fake_post(channel, root, text, *, disclosure):
        calls.append((root, text, disclosure))
        return {"ok": True, "message_id": "222", "error": None}

    monkeypatch.setattr(teams_post, "post_reply", fake_post)
    return path, calls


def test_acknowledge_posts_once_and_keeps_question_queued(tmp_path, monkeypatch):
    path, calls = _setup(tmp_path, monkeypatch)
    out = asyncio.run(answer.acknowledge_question(5))
    assert out["ok"] and calls == [("111", answer.DEFAULT_ACK_TEXT, None)]
    row = db.get_db(path).execute("SELECT status, posted_message_id, ack_message_id, acknowledged_at FROM questions").fetchone()
    assert row["status"] == "review" and row["posted_message_id"] is None
    assert row["ack_message_id"] == "222" and row["acknowledged_at"]
    again = asyncio.run(answer.acknowledge_question(5))
    assert not again["ok"] and "already acknowledged" in again["error"] and len(calls) == 1


def test_acknowledge_refused_in_shadow_mode(tmp_path, monkeypatch):
    _path, calls = _setup(tmp_path, monkeypatch, mode="shadow")
    out = asyncio.run(answer.acknowledge_question(5, text="seen"))
    assert not out["ok"] and "shadow" in out["error"] and calls == []


def test_no_disclosure_line_when_none():
    assert teams_post.to_html("Seen.", None) == "<p>Seen.</p>"
    assert teams_post.to_html("A.", "AI").endswith("-- AI</i></p>")
