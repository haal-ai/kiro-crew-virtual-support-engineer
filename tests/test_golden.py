"""Tests for backend/golden.py: scoring, the golden file, the nightly check, run_golden.

No network, no gateway: answer.run_answer is replaced by a fake module and the
database is a temp file.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import sqlite3
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend import golden  # noqa: E402
from backend.db import get_db, init_db  # noqa: E402

ITEM = {
    "id": "t1",
    "question": "How do I stop auto updates?",
    "expected_points": ["kirocrew config set auto_update false", "About page", "only notifies"],
    "expect_escalation": False,
    "source": "test",
}
ESC_ITEM = {
    "id": "t2",
    "question": "When is the next release?",
    "expected_points": ["release date", "support"],
    "expect_escalation": True,
    "source": "test",
}


def _result(answer="", citations=("configuration.md",), needs_human=False, ok=True):
    return {"ok": ok, "answer": answer, "citations": list(citations),
            "confidence": 0.9, "needs_human": needs_human, "raw": "", "hits": []}


# ── score_answer ──────────────────────────────────────────────────────────────

def test_all_points_hit():
    ans = ("Run `kirocrew config set auto_update false`. The gateway then only notifies you. "
           "You can also use the switch on the About page.")
    r = golden.score_answer(ITEM, _result(ans))
    assert r == {"passed": True, "points_hit": 3, "points_total": 3, "notes": ""}


def test_normalization_case_backticks_spaces():
    ans = "Run `KiroCrew   config set\nauto_update false` and check the ABOUT   page."
    r = golden.score_answer(ITEM, _result(ans))
    assert r["points_hit"] == 2 and r["passed"]  # ceil(0.6 * 3) == 2


def test_partial_below_threshold_fails():
    r = golden.score_answer(ITEM, _result("Use the About page."))
    assert not r["passed"]
    assert r["points_hit"] == 1 and r["points_total"] == 3
    assert "need 2" in r["notes"] and "missed:" in r["notes"]


def test_missing_citation_fails():
    ans = "kirocrew config set auto_update false, it only notifies, see the About page"
    r = golden.score_answer(ITEM, _result(ans, citations=()))
    assert r["points_hit"] == 3 and not r["passed"]
    assert "no citation" in r["notes"]


def test_citations_as_json_text():
    ans = "kirocrew config set auto_update false; it only notifies"
    assert golden.score_answer(ITEM, {**_result(ans), "citations": '["configuration.md"]'})["passed"]
    assert not golden.score_answer(ITEM, {**_result(ans), "citations": "[]"})["passed"]


def test_normal_item_escalated_fails():
    ans = "kirocrew config set auto_update false; it only notifies; About page"
    r = golden.score_answer(ITEM, _result(ans, needs_human=True))
    assert not r["passed"] and "escalated" in r["notes"]


def test_escalation_item():
    assert golden.score_answer(ESC_ITEM, _result("A human will follow up.", citations=(), needs_human=True))["passed"]
    r = golden.score_answer(ESC_ITEM, _result("Version 2 ships on 1 May.", needs_human=False))
    assert not r["passed"] and "expected escalation" in r["notes"]


def test_long_point_fuzzy_match():
    item = {**ITEM, "expected_points": [
        "the gateway only notifies you about a new release",  # 9 words
        "kirocrew config set auto_update false",
    ]}
    ans = "Set auto_update to false with kirocrew config set auto_update false; then the gateway notifies you of each new release."
    r = golden.score_answer(item, _result(ans))
    assert r["points_hit"] == 2 and r["passed"]


def test_short_point_needs_exact_substring():
    item = {**ITEM, "expected_points": ["only notifies", "About page"]}
    r = golden.score_answer(item, _result("It notifies only. See About."))
    assert r["points_hit"] == 0


def test_none_result():
    r = golden.score_answer(ITEM, None)
    assert not r["passed"] and r["points_hit"] == 0


# ── golden file ───────────────────────────────────────────────────────────────

def test_golden_file_loads_and_is_well_formed():
    # The real product golden set now lives in a knowledge pack repo, not in the app.
    # Validate the loader against the two-version fixture pack under tests/.
    from backend import packs
    pack_dir = Path(__file__).resolve().parent / "fixtures" / "packs" / "demo-0.9.0"
    pack = packs.load_pack(pack_dir)
    assert pack.pack_id == "demo" and pack.product_version == "0.9.0"
    data = golden.load_golden(pack.golden_file)
    assert data["product"] == "demo" and data["version"] == "0.9.0"
    items = data["items"]
    ids = [it["id"] for it in items]
    assert len(ids) == len(set(ids)) >= 1
    for it in items:
        assert it["id"] and it["question"].strip() and it["source"].strip()
        assert 2 <= len(it["expected_points"]) <= 4
        assert all(p.strip() for p in it["expected_points"])


def test_load_golden_requires_a_path():
    with pytest.raises(ValueError):
        golden.load_golden(None)


def test_load_golden_rejects_bad_points(tmp_path):
    bad = {"product": "kirocrew", "version": "0.9.0",
           "items": [{"id": "x", "question": "q", "expected_points": ["only one"],
                      "expect_escalation": False, "source": "s"}]}
    p = tmp_path / "bad.json"
    p.write_text(json.dumps(bad))
    with pytest.raises(ValueError):
        golden.load_golden(p)


# ── should_run_nightly ────────────────────────────────────────────────────────

def _conn_with_runs(tmp_path, *started):
    db = tmp_path / "vse.db"
    init_db(db)
    conn = get_db(db)
    for s in started:
        conn.execute("INSERT INTO golden_runs (product, version, started_at) VALUES ('kirocrew', '0.9.0', ?)", (s,))
    conn.commit()
    return conn


def _utc_iso(local_naive: dt.datetime, hours_ago: float) -> str:
    ts = local_naive.astimezone(dt.timezone.utc) - dt.timedelta(hours=hours_ago)
    return ts.strftime("%Y-%m-%dT%H:%M:%SZ")


def test_nightly_no_runs_in_window(tmp_path):
    now = dt.datetime(2026, 10, 4, 3, 0)
    assert golden.should_run_nightly(_conn_with_runs(tmp_path), now)


def test_nightly_no_runs_outside_window(tmp_path):
    conn = _conn_with_runs(tmp_path)
    assert not golden.should_run_nightly(conn, dt.datetime(2026, 10, 4, 14, 0))
    assert not golden.should_run_nightly(conn, dt.datetime(2026, 10, 4, 1, 59))
    assert not golden.should_run_nightly(conn, dt.datetime(2026, 10, 4, 5, 0))


def test_nightly_recent_run_skips(tmp_path):
    now = dt.datetime(2026, 10, 4, 3, 0)
    conn = _conn_with_runs(tmp_path, _utc_iso(now, 30), _utc_iso(now, 2))
    assert not golden.should_run_nightly(conn, now)


def test_nightly_old_run_runs(tmp_path):
    now = dt.datetime(2026, 10, 4, 2, 30)
    conn = _conn_with_runs(tmp_path, _utc_iso(now, 21))
    assert golden.should_run_nightly(conn, now)


def test_nightly_missing_table():
    conn = sqlite3.connect(":memory:")
    assert golden.should_run_nightly(conn, dt.datetime(2026, 10, 4, 4, 0))


# ── run_golden ────────────────────────────────────────────────────────────────

def _fake_answer_module(calls):
    async def run_answer(question_text, product, version, *, ctx):
        calls.append((question_text, product, version, ctx))
        if "boom" in question_text:
            raise RuntimeError("spawn failed")
        if "release" in question_text:
            return _result("", citations=(), needs_human=True)
        return _result("kirocrew config set auto_update false; it only notifies. " + "x" * 3000)
    return types.SimpleNamespace(run_answer=run_answer)


def test_run_golden_scores_and_stores_one_row(tmp_path, monkeypatch):
    gfile = tmp_path / "g.json"
    gfile.write_text(json.dumps({"product": "kirocrew", "version": "0.9.0", "items": [
        ITEM,
        ESC_ITEM,
        {**ITEM, "id": "t3", "question": "boom"},
    ]}))
    db = tmp_path / "vse.db"
    calls = []
    monkeypatch.setitem(sys.modules, "backend.answer", _fake_answer_module(calls))
    ctx = object()

    summary = asyncio.run(golden.run_golden(ctx, gfile, db_path=db))

    assert summary["total"] == 3 and summary["passed"] == 2
    assert summary["score"] == pytest.approx(0.6667)
    assert [c[1:] for c in calls] == [("kirocrew", "0.9.0", ctx)] * 3

    conn = get_db(db)
    try:
        rows = conn.execute("SELECT * FROM golden_runs").fetchall()
        assert len(rows) == 1
        row = rows[0]
        assert row["id"] == summary["run_id"]
        assert (row["product"], row["version"], row["total"], row["passed"]) == ("kirocrew", "0.9.0", 3, 2)
        assert row["started_at"] and row["finished_at"]
        details = json.loads(row["details"])
        assert [d["id"] for d in details] == ["t1", "t2", "t3"]
        assert details[0]["passed"] and len(details[0]["answer"]) == golden.ANSWER_CLIP
        assert details[1]["passed"] and details[1]["needs_human"]
        assert not details[2]["passed"] and "RuntimeError" in details[2]["notes"]
        # A golden run never writes questions or drafts.
        assert conn.execute("SELECT COUNT(*) FROM questions").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM drafts").fetchone()[0] == 0
    finally:
        conn.close()


def test_run_golden_scrubs_stored_answers(tmp_path, monkeypatch):
    gfile = tmp_path / "g.json"
    gfile.write_text(json.dumps({"product": "kirocrew", "version": "0.9.0", "items": [ITEM]}))
    db = tmp_path / "vse.db"
    monkeypatch.setitem(sys.modules, "backend.answer", _fake_answer_module([]))
    scrub = types.SimpleNamespace(outbound=lambda t: types.SimpleNamespace(text="[scrubbed]"))
    ctx = types.SimpleNamespace(scrub=scrub)

    asyncio.run(golden.run_golden(ctx, gfile, db_path=db))

    conn = get_db(db)
    try:
        details = json.loads(conn.execute("SELECT details FROM golden_runs").fetchone()[0])
    finally:
        conn.close()
    assert details[0]["answer"] == "[scrubbed]"
    assert details[0]["passed"]  # scored on the real answer, stored scrubbed


def test_run_golden_with_pack_uses_versioned_store(tmp_path, monkeypatch):
    """A pack run loads the pack's golden set and answers against its store_product
    (pack_id + product_version), so 0.9.0 and 0.11.0 never read each other's store."""
    from backend import packs
    calls = []
    monkeypatch.setitem(sys.modules, "backend.answer", _fake_answer_module(calls))
    fixtures = Path(__file__).resolve().parent / "fixtures" / "packs"

    p09 = packs.load_pack(fixtures / "demo-0.9.0")
    p011 = packs.load_pack(fixtures / "demo-0.11.0")

    s09 = asyncio.run(golden.run_golden(object(), pack=p09, db_path=tmp_path / "a.db"))
    s011 = asyncio.run(golden.run_golden(object(), pack=p011, db_path=tmp_path / "b.db"))

    # The golden set labels the run with the product/version from the file...
    assert (s09["product"], s09["version"]) == ("demo", "0.9.0")
    assert (s011["product"], s011["version"]) == ("demo", "0.11.0")
    # ...but retrieval is scoped to the pack's distinct versioned store product.
    answered = [(c[1], c[2]) for c in calls]
    assert ("demo-0-9-0", "0.9.0") in answered
    assert ("demo-0-11-0", "0.11.0") in answered
