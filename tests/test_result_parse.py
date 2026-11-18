"""Unit tests for backend/result_parse.py (no network, no gateway)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend.result_parse import MAX_CONTENT_CHARS, parse_answer  # noqa: E402

GOOD = {
    "answer": "Run kirocrew restart. Applies to kirocrew 0.9.0",
    "citations": ["vse://kirocrew/faq#item-1", "src/kiro_crew/cli.py:10-20"],
    "version": "0.9.0",
    "confidence": 0.85,
    "needs_human": False,
}
# What parse_answer returns for GOOD: the five keys plus the (empty) attachment lists.
PARSED = {**GOOD, "attachments": [], "dropped_attachments": []}

PATH_ATT = {"name": "example-config.json", "path": "/wt/kirocrew-0.9.0/docs/example-config.json"}
CONTENT_ATT = {"name": "fix-steps.md", "content": "1. Stop the gateway.\n2. Run kirocrew restart.\n"}


def _obj(**overrides):
    d = dict(GOOD)
    d.update(overrides)
    return d


def _attach(*items):
    return parse_answer(json.dumps(_obj(attachments=list(items))))


def test_bare_object():
    assert parse_answer(json.dumps(GOOD)) == PARSED


def test_prose_wrapped():
    raw = f"I read the docs and found the answer.\n{json.dumps(GOOD)}\nHope this helps!"
    assert parse_answer(raw) == PARSED


def test_fenced():
    raw = f"Here you go:\n```json\n{json.dumps(GOOD, indent=2)}\n```\n"
    assert parse_answer(raw) == PARSED


def test_braces_inside_strings():
    obj = _obj(answer="Set {\"mode\": \"auto\"} in config {see docs}. Applies to kirocrew 0.9.0")
    raw = f"Result: {json.dumps(obj)} -- trailing {{ junk"
    assert parse_answer(raw)["answer"] == obj["answer"]


def test_earlier_json_objects_ignored():
    tool_echo = json.dumps({"path": "/x", "nested": {"a": {"b": 1}}})
    raw = f"Calling read with {tool_echo}\nthen: {json.dumps(GOOD)}"
    assert parse_answer(raw) == PARSED


def test_answer_nested_in_wrapper_object_is_found():
    raw = json.dumps({"result": GOOD, "meta": {"turns": 3}})
    assert parse_answer(raw) == PARSED


def test_last_valid_object_wins():
    first = _obj(answer="first", confidence=0.4)
    second = _obj(answer="second", confidence=0.6)
    raw = f"{json.dumps(first)}\nrevised:\n{json.dumps(second)}"
    assert parse_answer(raw)["answer"] == "second"


def test_last_valid_wins_over_later_invalid():
    bad = _obj(confidence="high")
    raw = f"{json.dumps(GOOD)}\n{json.dumps(bad)}"
    assert parse_answer(raw) == PARSED


def test_raw_newline_inside_string_tolerated():
    raw = '{"answer": "line one\nline two", "citations": [], "version": "0.9.0", ' \
          '"confidence": 0.2, "needs_human": true}'
    assert parse_answer(raw)["answer"] == "line one\nline two"


def test_confidence_clamped():
    assert parse_answer(json.dumps(_obj(confidence=1.7)))["confidence"] == 1.0
    assert parse_answer(json.dumps(_obj(confidence=-3)))["confidence"] == 0.0
    assert parse_answer(json.dumps(_obj(confidence=1)))["confidence"] == 1.0


@pytest.mark.parametrize("raw", [
    "",
    "no json here",
    "{not json}",
    '{"answer": "x", "citations": [], "version": "0.9.0", "confidence": 0.5,',  # truncated
    None,
    12,
])
def test_invalid_returns_none(raw):
    assert parse_answer(raw) is None


@pytest.mark.parametrize("missing", sorted(GOOD))
def test_missing_key_returns_none(missing):
    obj = dict(GOOD)
    del obj[missing]
    assert parse_answer(json.dumps(obj)) is None


def test_extra_key_returns_none():
    assert parse_answer(json.dumps(_obj(extra=1))) is None
    assert parse_answer(json.dumps(_obj(extra=1, attachments=[]))) is None


def test_attachments_alone_does_not_replace_a_required_key():
    obj = _obj(attachments=[])
    del obj["citations"]
    assert parse_answer(json.dumps(obj)) is None


@pytest.mark.parametrize("field,value", [
    ("answer", 42),
    ("answer", "   "),
    ("citations", "vse://kirocrew/faq"),
    ("citations", ["ok", 3]),
    ("version", 0.9),
    ("confidence", "0.9"),
    ("confidence", True),
    ("needs_human", "false"),
    ("needs_human", 0),
])
def test_wrong_types_return_none(field, value):
    assert parse_answer(json.dumps(_obj(**{field: value}))) is None


def test_non_finite_confidence_returns_none():
    raw = json.dumps(GOOD).replace("0.85", "NaN")
    assert parse_answer(raw) is None


# ── attachments ───────────────────────────────────────────────────────────────

def test_valid_path_and_content_attachments():
    parsed = _attach(PATH_ATT, CONTENT_ATT)
    assert parsed["attachments"] == [PATH_ATT, CONTENT_ATT]
    assert parsed["dropped_attachments"] == []
    assert {k: parsed[k] for k in GOOD} == GOOD


def test_attachments_null_or_empty():
    assert _attach()["attachments"] == []
    parsed = parse_answer(json.dumps(_obj(attachments=None)))
    assert parsed["attachments"] == [] and parsed["dropped_attachments"] == []


def test_attachments_not_a_list_is_dropped_not_fatal():
    parsed = parse_answer(json.dumps(_obj(attachments={"name": "a.md", "content": "x"})))
    assert parsed["answer"] == GOOD["answer"]
    assert parsed["attachments"] == []
    assert parsed["dropped_attachments"] == ["attachments is not a list"]


def test_fenced_answer_with_attachments():
    raw = f"```json\n{json.dumps(_obj(attachments=[CONTENT_ATT]), indent=2)}\n```"
    assert parse_answer(raw)["attachments"] == [CONTENT_ATT]


@pytest.mark.parametrize("name", [
    "../etc/passwd", "dir/file.txt", "a b.txt", "", "..", ".", "x" * 81, "naïve.txt", 7, None,
])
def test_bad_name_dropped(name):
    parsed = _attach({"name": name, "content": "x"}, CONTENT_ATT)
    assert parsed["attachments"] == [CONTENT_ATT]
    assert parsed["dropped_attachments"] == ["attachment 1: invalid name"]


def test_name_at_80_chars_kept():
    name = "a" * 77 + ".md"
    assert _attach({"name": name, "content": "x"})["attachments"] == [{"name": name, "content": "x"}]


def test_too_many_keeps_first_three():
    items = [{"name": f"f{i}.md", "content": str(i)} for i in range(5)]
    parsed = _attach(*items)
    assert parsed["attachments"] == items[:3]
    assert parsed["dropped_attachments"] == [
        "f3.md: more than 3 attachments", "f4.md: more than 3 attachments"]


def test_invalid_ones_do_not_count_toward_the_limit():
    items = [{"name": "bad/name", "content": "x"}] + [
        {"name": f"f{i}.md", "content": str(i)} for i in range(3)]
    parsed = _attach(*items)
    assert [a["name"] for a in parsed["attachments"]] == ["f0.md", "f1.md", "f2.md"]
    assert parsed["dropped_attachments"] == ["attachment 1: invalid name"]


def test_content_too_big_dropped():
    big = {"name": "big.txt", "content": "x" * (MAX_CONTENT_CHARS + 1)}
    ok = {"name": "ok.txt", "content": "x" * MAX_CONTENT_CHARS}
    parsed = _attach(big, ok)
    assert parsed["attachments"] == [ok]
    assert parsed["dropped_attachments"] == [f"big.txt: content over {MAX_CONTENT_CHARS} characters"]


def test_both_path_and_content_dropped():
    parsed = _attach({"name": "a.md", "path": "/wt/a.md", "content": "x"})
    assert parsed["attachments"] == []
    assert parsed["dropped_attachments"] == ["a.md: both path and content"]


def test_unknown_keys_dropped():
    parsed = _attach({"name": "a.md", "content": "x", "mime": "text/markdown"})
    assert parsed["attachments"] == []
    assert parsed["dropped_attachments"] == ["attachment 1: unknown keys"]


@pytest.mark.parametrize("item,reason", [
    ({"name": "a.md"}, "a.md: no path or content"),
    ({"content": "x"}, "attachment 1: invalid name"),
    ("a.md", "attachment 1: not an object"),
    ({"name": "a.md", "path": "docs/a.md"}, "a.md: path is not absolute"),
    ({"name": "a.md", "path": ""}, "a.md: invalid path"),
    ({"name": "a.md", "path": 3}, "a.md: invalid path"),
    ({"name": "a.md", "content": 3}, "a.md: content is not text"),
    ({"name": "a.md", "content": "bin\u0000ary"}, "a.md: content is not text"),
])
def test_other_bad_attachments_dropped(item, reason):
    parsed = _attach(item)
    assert parsed["attachments"] == []
    assert parsed["dropped_attachments"] == [reason]


def test_duplicate_name_dropped():
    parsed = _attach(CONTENT_ATT, {"name": CONTENT_ATT["name"], "content": "other"})
    assert parsed["attachments"] == [CONTENT_ATT]
    assert parsed["dropped_attachments"] == ["fix-steps.md: duplicate name"]
