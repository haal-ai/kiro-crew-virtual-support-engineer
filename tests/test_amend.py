"""Reviewer amendment: instructions reach the task; the result is a new draft, never posted."""
import asyncio
import json

from backend import answer, db


def test_task_carries_previous_draft_and_instructions():
    task = answer._build_task("kirocrew", "0.9.0", None, "How do I X?", [],
                              amend={"answer": "Old draft text.", "instruction": "Also say the job must be enabled."})
    assert "REVIEWER AMENDMENT" in task
    assert "Old draft text." in task and "Also say the job must be enabled." in task
    assert task.index("REVIEWER AMENDMENT") < task.index("PASSAGES (")
    assert "REVIEWER AMENDMENT" not in answer._build_task("kirocrew", "0.9.0", None, "q", [])


def _setup(tmp_path, monkeypatch, status="review"):
    path = tmp_path / "vse.db"
    db.init_db(path)
    monkeypatch.setattr(answer, "get_db", lambda: db.get_db(path))
    monkeypatch.setattr(answer, "_SCHEMA_READY", True)
    conn = db.get_db(path)
    conn.execute("INSERT INTO channels (id, product, mode) VALUES (1, 'kirocrew', 'review')")
    conn.execute("INSERT INTO questions (id, channel_id, text, status, version, product) "
                 "VALUES (5, 1, 'How do I X?', ?, '0.9.0', 'kirocrew')", (status,))
    conn.execute("INSERT INTO drafts (question_id, answer_text, citations, confidence, needs_human) "
                 "VALUES (5, 'Old draft.', '[]', 0.8, 0)")
    conn.commit()
    return path


def test_amend_stores_new_draft_and_logs_spawn(tmp_path, monkeypatch):
    path = _setup(tmp_path, monkeypatch)
    seen = {}

    async def fake_pipeline(question, product, version, ctx, **kw):
        seen.update(kw)
        await kw["on_spawned"]("sp1", "")
        return {"ok": True, "answer": "New draft with the extra step.", "citations": ["c1"],
                "confidence": 0.9, "needs_human": False, "spawn_id": "sp1", "model": "",
                "attachments": [], "dropped_attachments": []}

    monkeypatch.setattr(answer, "_pipeline", fake_pipeline)
    out = asyncio.run(answer.amend_question(5, ctx=object(), base_answer="My edited draft.",
                                            instruction="Add the enable step."))
    assert out["ok"] and out["answer"] == "New draft with the extra step."
    assert seen["amend"] == {"answer": "My edited draft.", "instruction": "Add the enable step."}
    conn = db.get_db(path)
    drafts = conn.execute("SELECT answer_text FROM drafts WHERE question_id = 5 ORDER BY id").fetchall()
    assert [d[0] for d in drafts] == ["Old draft.", "New draft with the extra step."]
    ev = conn.execute("SELECT payload FROM events WHERE kind = 'amended'").fetchone()
    assert json.loads(ev[0])["spawn_id"] == "sp1"
    assert conn.execute("SELECT status, posted_at FROM questions WHERE id = 5").fetchone()[:] == ("review", None)


def test_amend_refuses_posted_question_and_empty_instruction(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch, status="posted")
    assert asyncio.run(answer.amend_question(5, ctx=object(), base_answer="x", instruction=""))["ok"] is False
    out = asyncio.run(answer.amend_question(5, ctx=object(), base_answer="x", instruction="add y"))
    assert out["ok"] is False and "posted" in out["error"]
