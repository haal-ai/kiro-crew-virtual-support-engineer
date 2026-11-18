"""Verifier: scoring, flags and the auto-post gate. Ollama is mocked."""
from unittest import mock

from backend import answer, verify

HIT = {"uri": "vse://kirocrew/faq", "item_id": "a1", "score": 0.05, "source": "faq", "text": "Set the job timezone."}


def _run(raw):
    with mock.patch.object(verify, "_call_ollama", return_value=raw):
        return verify.verify_draft("Q?", "Set timezone.", ["vse://kirocrew/faq#a1"], [HIT])


def test_supported_on_topic_is_ok():
    v = _run({"on_topic": "yes", "on_topic_reason": "r", "claims": [{"claim": "c", "verdict": "supported", "passage": 1}]})
    assert v["ok"] and v["grounded"] == 1.0 and v["flag"] == "ok" and verify.allows_auto_post(v)


def test_off_topic_or_weak_grounding_needs_check():
    v = _run({"on_topic": "no", "on_topic_reason": "r", "claims": [{"claim": "c", "verdict": "supported", "passage": 1}]})
    assert v["flag"] == "check" and not verify.allows_auto_post(v)
    v = _run({"on_topic": "yes", "on_topic_reason": "r", "claims": [
        {"claim": "a", "verdict": "supported", "passage": 1}, {"claim": "b", "verdict": "unsupported", "passage": 0}]})
    assert v["grounded"] == 0.5 and v["flag"] == "check"


def test_ollama_down_is_unverified_and_never_raises():
    with mock.patch.object(verify, "_call_ollama", side_effect=ConnectionError("refused")):
        v = verify.verify_draft("Q?", "A", ["vse://kirocrew/faq#a1"], [HIT])
    assert v["ok"] is False and v["flag"] == "unverified" and "ConnectionError" in v["error"]


def test_search_signal_weak_when_citations_not_in_hits():
    s = verify.search_signal([HIT], ["vse://kirocrew/docs@0.9.0#zz"])
    assert s["weak"] is True and s["kb_citations_found"] == 0


def test_auto_gate_requires_passed_verification():
    base = {"needs_human": False, "confidence": 0.95}
    assert answer._gate("auto", {**base, "verification": None}, 0.8) == "post"
    assert answer._gate("auto", {**base, "verification": {"flag": "ok"}}, 0.8) == "post"
    assert answer._gate("auto", {**base, "verification": {"flag": "check"}}, 0.8) == "review"
    assert answer._gate("auto", {**base, "verification": {"flag": "unverified"}}, 0.8) == "review"
