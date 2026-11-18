"""First poll of a channel must not backfill messages older than the channel."""
import sqlite3
from backend import poller


def test_first_poll_starts_at_channel_created_at(monkeypatch):
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE questions (channel_id INTEGER, received_at TEXT, parent_question_id INTEGER)")
    seen = {}

    def fake_fetch(token, team_id, thread_id, since):
        seen["since"] = since
        return []

    monkeypatch.setattr(poller, "_fetch_new_messages", fake_fetch)
    channel = {"id": 1, "team_id": "t", "thread_id": "th", "created_at": "2026-10-03T21:39:02Z"}
    assert poller._poll_channel(conn, "tok", channel, lambda s: s) == 0
    assert seen["since"] == "2026-10-03T21:39:02Z"
