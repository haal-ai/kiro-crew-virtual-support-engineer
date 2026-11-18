"""Tests for answer.post_answer and the P3 answer pipeline (model, attachments).

No network, no gateway: teams_post.post_reply and sharepoint.upload_files are
replaced by fakes, the spawn is a fake ctx.spawn, and the database is a temp file.
"""

from __future__ import annotations

import asyncio
import json
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import backend  # noqa: E402
from backend import answer, teams_post  # noqa: E402
from backend.db import get_db as real_get_db, init_db as real_init_db  # noqa: E402

SP_URL = "https://contoso.sharepoint.com/sites/support/Shared%20Documents/vse"
CHANNEL = {
    "id": 1,
    "team_id": "11111111-2222-3333-4444-555555555555",
    "thread_id": "19:abcDEF-_123@thread.tacv2",
    "product": "kirocrew",
    "disclosure": "Acme Support Bot (AI)",
    "sharepoint_url": SP_URL,
}
QUESTION = {"id": 7, "teams_message_id": "1712345678901", "product": "kirocrew", "version": "0.9.0"}
CONTENT_ATT = {"name": "fix-steps.md", "content": "1. Stop.\n2. Start.\n"}


# ── fixtures ──────────────────────────────────────────────────────────────────

@pytest.fixture
def db(tmp_path, monkeypatch):
    path = tmp_path / "vse.db"
    monkeypatch.setattr(answer, "get_db", lambda: real_get_db(path))
    monkeypatch.setattr(answer, "init_db", lambda: real_init_db(path))
    monkeypatch.setattr(answer, "_SCHEMA_READY", False)
    real_init_db(path)
    return path


@pytest.fixture
def worktree(tmp_path, db):
    wt = tmp_path / "wt"
    (wt / "docs").mkdir(parents=True)
    (wt / "docs" / "example-config.json").write_bytes(b'{"mode": "auto"}\n')
    conn = real_get_db(db)
    # Two rows point at the same worktree: 'kirocrew' for the direct run_answer/post_answer
    # tests, and 'demo-0-9-0' (the fixture pack's store_product) for the pipeline tests,
    # which resolve the worktree by the pack's store_product.
    conn.execute(
        "INSERT INTO versions (product, version, commit_sha, is_default, created_at, worktree_path) "
        "VALUES ('kirocrew', '0.9.0', 'abc123', 1, '2026-10-03T00:00:00Z', ?)", (str(wt),))
    conn.execute(
        "INSERT INTO versions (product, version, commit_sha, is_default, created_at, worktree_path) "
        "VALUES ('demo-0-9-0', '0.9.0', 'abc123', 1, '2026-10-03T00:00:00Z', ?)", (str(wt),))
    conn.commit()
    conn.close()
    return wt


@pytest.fixture
def teams(monkeypatch):
    calls = []

    def post_reply(channel, root_message_id, text, *, disclosure):
        calls.append({"channel": channel, "root": root_message_id, "text": text,
                      "disclosure": disclosure})
        return {"ok": True, "message_id": "msg-1", "error": None}

    monkeypatch.setattr(teams_post, "post_reply", post_reply)
    return calls


def _sharepoint(monkeypatch, *, fail=(), raises=None):
    """Install a fake backend.sharepoint. Files named in *fail* fail to upload."""
    calls = []

    def upload_files(sharepoint_url, files, *, subfolder):
        calls.append({"url": sharepoint_url, "files": files, "subfolder": subfolder})
        if raises is not None:
            raise raises
        return [{"name": f["name"], "ok": f["name"] not in fail,
                 "web_url": None if f["name"] in fail else f"https://sp.example/{subfolder}/{f['name']}",
                 "error": "HTTP 403: Forbidden" if f["name"] in fail else None} for f in files]

    mod = types.ModuleType("backend.sharepoint")
    mod.upload_files = upload_files
    monkeypatch.setitem(sys.modules, "backend.sharepoint", mod)
    monkeypatch.setattr(backend, "sharepoint", mod, raising=False)
    return calls


def _post(channel=CHANNEL, question=QUESTION, text="Restart it. Applies to kirocrew 0.9.0",
          attachments=()):
    return asyncio.run(answer.post_answer(channel, question, text, list(attachments)))


# ── post_answer ───────────────────────────────────────────────────────────────

def test_links_appended_and_channel_disclosure_used(worktree, teams, monkeypatch):
    sp = _sharepoint(monkeypatch)
    path_att = {"name": "example-config.json", "path": str(worktree / "docs" / "example-config.json")}

    result = _post(attachments=[path_att, CONTENT_ATT])

    assert result["ok"] is True and result["message_id"] == "msg-1" and result["error"] is None
    assert [u["ok"] for u in result["uploads"]] == [True, True]
    assert len(sp) == 1
    assert sp[0]["url"] == SP_URL and sp[0]["subfolder"] == "question-7"
    assert sp[0]["files"] == [
        {"name": "example-config.json", "data": b'{"mode": "auto"}\n'},
        {"name": "fix-steps.md", "data": CONTENT_ATT["content"].encode("utf-8")},
    ]
    assert len(teams) == 1
    assert teams[0]["root"] == "1712345678901"
    assert teams[0]["disclosure"] == "Acme Support Bot (AI)"
    assert teams[0]["text"] == (
        "Restart it. Applies to kirocrew 0.9.0\n\nFiles:\n"
        "- example-config.json: https://sp.example/question-7/example-config.json\n"
        "- fix-steps.md: https://sp.example/question-7/fix-steps.md")


def test_failed_upload_named_only(worktree, teams, monkeypatch):
    _sharepoint(monkeypatch, fail={"broken.md"})
    atts = [CONTENT_ATT, {"name": "broken.md", "content": "x"}]

    result = _post(attachments=atts)

    assert result["ok"] is True
    assert result["uploads"][1] == {"name": "broken.md", "ok": False, "web_url": None,
                                    "error": "HTTP 403: Forbidden"}
    text = teams[0]["text"]
    assert text.endswith("\n\nFiles:\n- fix-steps.md: https://sp.example/question-7/fix-steps.md"
                         "\nCould not upload: broken.md")
    assert "403" not in text


def test_all_uploads_fail_answer_still_posted(worktree, teams, monkeypatch):
    _sharepoint(monkeypatch, raises=RuntimeError("boom"))

    result = _post(text="Answer.", attachments=[CONTENT_ATT])

    assert result["ok"] is True
    assert result["uploads"][0]["ok"] is False
    assert teams[0]["text"] == "Answer.\n\nCould not upload: fix-steps.md"


def test_no_sharepoint_url_means_no_upload(worktree, teams, monkeypatch):
    sp = _sharepoint(monkeypatch)
    for url in (None, "", "  "):
        result = _post(channel={**CHANNEL, "sharepoint_url": url}, text="Answer.",
                       attachments=[CONTENT_ATT])
        assert result["ok"] is True and result["uploads"] == []
    assert sp == []
    assert [c["text"] for c in teams] == ["Answer."] * 3


def test_no_attachments_means_no_upload(worktree, teams, monkeypatch):
    sp = _sharepoint(monkeypatch)
    _post(text="Answer.")
    assert sp == [] and teams[0]["text"] == "Answer."


def test_default_disclosure_when_channel_has_none(worktree, teams, monkeypatch):
    _sharepoint(monkeypatch)
    _post(channel={**CHANNEL, "disclosure": None})
    _post(channel={**CHANNEL, "disclosure": ""})
    assert [c["disclosure"] for c in teams] == [answer.DEFAULT_DISCLOSURE] * 2


def test_path_outside_worktree_not_uploaded(worktree, tmp_path, teams, monkeypatch):
    sp = _sharepoint(monkeypatch)
    outside = tmp_path / "secret.txt"
    outside.write_text("do not upload")
    link = worktree / "docs" / "link.txt"
    link.symlink_to(outside)
    atts = [{"name": "secret.txt", "path": str(outside)},
            {"name": "link.txt", "path": str(link)},
            {"name": "dotdot.txt", "path": str(worktree / "docs" / ".." / ".." / "secret.txt")},
            CONTENT_ATT]

    result = _post(text="Answer.", attachments=atts)

    assert [f["name"] for f in sp[0]["files"]] == ["fix-steps.md"]
    assert [u["error"] for u in result["uploads"][:3]] == ["path outside the worktree"] * 3
    assert teams[0]["text"].endswith("Could not upload: secret.txt, link.txt, dotdot.txt")
    assert "do not upload" not in teams[0]["text"]


def test_post_failure_reported(worktree, monkeypatch):
    monkeypatch.setattr(teams_post, "post_reply",
                        lambda *a, **k: {"ok": False, "message_id": None, "error": "HTTP 401"})
    result = _post()
    assert result == {"ok": False, "message_id": None, "error": "HTTP 401", "uploads": []}


def test_never_raises(worktree, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("down")

    monkeypatch.setattr(teams_post, "post_reply", boom)
    result = _post()
    assert result["ok"] is False and "RuntimeError" in result["error"]
    # A broken channel object does not raise either.
    assert asyncio.run(answer.post_answer(None, None, "x", [CONTENT_ATT]))["ok"] is False


# ── answer_question / run_answer: model and attachments ───────────────────────

class _FakeSpawn:
    def __init__(self):
        self.models = []

    async def run(self, task, agent, *, silent, model):
        self.models.append(model)
        return f"sp-{len(self.models)}"

    def is_done(self, spawn_id):
        return True


def _agent_reply(worktree, tmp_path, confidence=0.9):
    outside = tmp_path / "outside.txt"
    outside.write_text("x")
    return json.dumps({
        "answer": "Run kirocrew restart. Applies to kirocrew 0.9.0",
        "citations": ["docs/restart.md:1-4"],
        "version": "0.9.0",
        "confidence": confidence,
        "needs_human": False,
        "attachments": [
            {"name": "example-config.json", "path": str(worktree / "docs" / "example-config.json")},
            {"name": "outside.txt", "path": str(outside)},
            {"name": "bad/name.md", "content": "x"},
            CONTENT_ATT,
        ],
    })


@pytest.fixture
def pipeline(worktree, tmp_path, db, monkeypatch):
    """Fake retrieval + spawn result; returns (ctx, spawn, seed(mode, model) -> question id)."""
    async def no_hits(product, version, query, ctx):
        return []

    reply = _agent_reply(worktree, tmp_path)
    monkeypatch.setattr(answer, "_retrieve", no_hits)
    monkeypatch.setattr(answer, "read_spawn_result", lambda spawn_id: (reply, True))
    # Register the fixture pack 'demo' @ 0.9.0 so the channel's pack resolves.
    pack_dir = Path(__file__).resolve().parent / "fixtures" / "packs" / "demo-0.9.0"
    monkeypatch.setenv("VSE_PACKS", f"demo-0.9.0={pack_dir}")
    spawn = _FakeSpawn()
    ctx = types.SimpleNamespace(spawn=spawn, config={"answer_model": "cfg-model"})

    def seed(mode, model):
        conn = real_get_db(db)
        cur = conn.execute(
            "INSERT INTO channels (team_id, thread_id, product, mode, supported_versions, "
            "default_version, created_at, disclosure, model, sharepoint_url, pack_id) "
            "VALUES (?, ?, 'kirocrew', ?, '[\"0.9.0\"]', '0.9.0', 'now', 'Acme Support Bot (AI)', ?, ?, 'demo-0.9.0')",
            (CHANNEL["team_id"], CHANNEL["thread_id"], mode, model, SP_URL))
        qcur = conn.execute(
            "INSERT INTO questions (channel_id, teams_message_id, author, text, received_at, product, status) "
            "VALUES (?, '1712345678901', 'asker', 'How do I restart the gateway?', 'now', 'kirocrew', 'queued')",
            (cur.lastrowid,))
        conn.commit()
        conn.close()
        return qcur.lastrowid

    return ctx, spawn, seed


def _rows(db, sql, *args):
    conn = real_get_db(db)
    try:
        return [dict(r) for r in conn.execute(sql, args)]
    finally:
        conn.close()


def test_auto_mode_posts_through_post_answer(pipeline, db, worktree, teams, monkeypatch):
    ctx, spawn, seed = pipeline
    sp = _sharepoint(monkeypatch)
    qid = seed("auto", "claude-channel")

    result = asyncio.run(answer.answer_question(qid, ctx=ctx))

    assert result["status"] == "posted" and result["posted"] is True, result
    assert spawn.models == ["claude-channel"]
    spawned = _rows(db, "SELECT payload FROM events WHERE question_id = ? AND kind = 'spawned'", qid)
    assert json.loads(spawned[0]["payload"]) == {"spawn_id": "sp-1", "model": "claude-channel"}
    drafted = _rows(db, "SELECT model FROM events WHERE question_id = ? AND kind = 'drafted'", qid)
    assert drafted == [{"model": "claude-channel"}]

    draft = _rows(db, "SELECT attachments FROM drafts WHERE question_id = ?", qid)[0]
    stored = json.loads(draft["attachments"])
    assert stored == [
        {"name": "example-config.json",
         "path": str((worktree / "docs" / "example-config.json").resolve())},
        CONTENT_ATT,
    ]
    dropped = _rows(db, "SELECT payload FROM events WHERE question_id = ? "
                        "AND kind = 'attachment_dropped' ORDER BY id", qid)
    assert [json.loads(r["payload"])["reason"] for r in dropped] == [
        "attachment 3: invalid name", "outside.txt: path outside the worktree"]

    assert sp[0]["subfolder"] == f"question-{qid}"
    assert [f["name"] for f in sp[0]["files"]] == ["example-config.json", "fix-steps.md"]
    assert teams[0]["disclosure"] == "Acme Support Bot (AI)"
    assert "\n\nFiles:\n- example-config.json: https://sp.example/" in teams[0]["text"]
    posted = _rows(db, "SELECT payload FROM events WHERE question_id = ? AND kind = 'posted'", qid)
    assert [u["ok"] for u in json.loads(posted[0]["payload"])["uploads"]] == [True, True]


def test_channel_without_model_uses_config_fallback(pipeline, db, teams, monkeypatch):
    ctx, spawn, seed = pipeline
    sp = _sharepoint(monkeypatch)
    qid = seed("shadow", None)

    result = asyncio.run(answer.answer_question(qid, ctx=ctx))

    assert result["status"] == "drafted" and result["posted"] is False
    assert spawn.models == ["cfg-model"]
    assert _rows(db, "SELECT model FROM events WHERE question_id = ? AND kind = 'drafted'", qid) \
        == [{"model": "cfg-model"}]
    assert sp == [] and teams == []  # shadow: nothing uploaded, nothing posted


def test_run_answer_model_argument(pipeline):
    ctx, spawn, _seed = pipeline
    first = asyncio.run(answer.run_answer("How?", "kirocrew", "0.9.0", ctx=ctx, model="golden-model"))
    second = asyncio.run(answer.run_answer("How?", "kirocrew", "0.9.0", ctx=ctx))
    ctx.config = None
    third = asyncio.run(answer.run_answer("How?", "kirocrew", "0.9.0", ctx=ctx))
    assert spawn.models == ["golden-model", "cfg-model", ""]
    assert [r["model"] for r in (first, second, third)] == ["golden-model", "cfg-model", ""]
    assert first["ok"] and [a["name"] for a in first["attachments"]] == \
        ["example-config.json", "fix-steps.md"]
    assert len(first["dropped_attachments"]) == 2
