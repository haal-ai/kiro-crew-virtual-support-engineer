"""Tests for backend/teams_post.py. No network: requests.post and tokens are mocked."""

from __future__ import annotations

import sys
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend import teams_post  # noqa: E402

CHATSVC_TOKEN = "chatsvc-secret-token-value"
GRAPH_TOKEN = "graph-secret-token-value"
CHANNEL = {
    "id": 1,
    "team_id": "11111111-2222-3333-4444-555555555555",
    "thread_id": "19:abcDEF-_123@thread.tacv2",
}
ROOT_ID = "1712345678901"


def _resp(status: int, json_body=None, reason: str = "") -> mock.Mock:
    resp = mock.Mock()
    resp.status_code = status
    resp.reason = reason
    resp.headers = {}
    resp.json.return_value = json_body if json_body is not None else {}
    resp.text = f"body mentioning {CHATSVC_TOKEN}"  # must never be echoed
    return resp


def _tokens(chatsvc=CHATSVC_TOKEN, graph=GRAPH_TOKEN):
    return mock.patch.object(teams_post, "_load_tokens", return_value=(chatsvc, graph))


def _post(**kwargs):
    args = {"channel": CHANNEL, "root_message_id": ROOT_ID, "text": "Hello", "disclosure": "AI bot"}
    args.update(kwargs)
    return teams_post.post_reply(
        args["channel"], args["root_message_id"], args["text"], disclosure=args["disclosure"]
    )


def test_refuses_empty_thread_id():
    with _tokens(), mock.patch("requests.post") as post:
        result = _post(channel={**CHANNEL, "thread_id": ""})
    assert result["ok"] is False and "thread_id" in result["error"]
    post.assert_not_called()


def test_refuses_missing_thread_id_and_team_id_and_root():
    with _tokens(), mock.patch("requests.post") as post:
        assert _post(channel={"team_id": CHANNEL["team_id"]})["ok"] is False
        assert _post(channel={**CHANNEL, "team_id": None})["ok"] is False
        assert _post(root_message_id="")["ok"] is False
        assert _post(channel=None)["ok"] is False
    post.assert_not_called()


def test_refuses_id_that_would_change_the_url():
    with _tokens(), mock.patch("requests.post") as post:
        result = _post(channel={**CHANNEL, "thread_id": "19:x@thread.tacv2;messageid=1/../x"})
    assert result["ok"] is False
    post.assert_not_called()


def test_uses_the_channels_thread_id_in_chatsvc_url():
    with _tokens(graph=None), mock.patch("requests.post", return_value=_resp(201, {"OriginalArrivalTime": 1712345679999})) as post:
        result = _post()
    assert result == {"ok": True, "message_id": "1712345679999", "error": None}
    url = post.call_args.args[0]
    assert url == (
        "https://teams.microsoft.com/api/chatsvc/emea/v1/users/ME/conversations/"
        f"{CHANNEL['thread_id']};messageid={ROOT_ID}/messages"
    )
    kwargs = post.call_args.kwargs
    assert kwargs["timeout"] == 30
    assert kwargs["headers"]["Authorization"] == f"Bearer {CHATSVC_TOKEN}"
    assert kwargs["json"]["messagetype"] == "RichText/Html"


def test_other_channel_goes_to_its_own_thread():
    other = {**CHANNEL, "thread_id": "19:otherThread@thread.tacv2"}
    with _tokens(graph=None), mock.patch("requests.post", return_value=_resp(201)) as post:
        assert _post(channel=other)["ok"] is True
    assert "conversations/19:otherThread@thread.tacv2;messageid=" in post.call_args.args[0]


def test_escapes_html_and_converts_newlines():
    with _tokens(graph=None), mock.patch("requests.post", return_value=_resp(201)) as post:
        _post(text="a < b & c > d\nline 2 <script>x</script>")
    content = post.call_args.kwargs["json"]["content"]
    assert "a &lt; b &amp; c &gt; d<br>line 2 &lt;script&gt;x&lt;/script&gt;" in content
    assert "<script>" not in content
    assert "\n" not in content


def test_adds_disclosure_as_final_line():
    with _tokens(graph=None), mock.patch("requests.post", return_value=_resp(201)) as post:
        _post(text="Answer", disclosure="Kiro <Crew> bot")
    content = post.call_args.kwargs["json"]["content"]
    assert content.endswith("<p><i>-- Kiro &lt;Crew&gt; bot</i></p>")
    assert content.startswith("<p>Answer</p>")


def test_empty_disclosure_uses_default():
    with _tokens(graph=None), mock.patch("requests.post", return_value=_resp(201)) as post:
        _post(disclosure="")
    assert post.call_args.kwargs["json"]["content"].endswith(f"-- {teams_post.DEFAULT_DISCLOSURE}</i></p>")


def test_http_401_and_500_return_ok_false_without_raising():
    for status, reason in ((401, "Unauthorized"), (500, "Internal Server Error")):
        with _tokens(chatsvc=None), mock.patch("requests.post", return_value=_resp(status, reason=reason)):
            result = _post()
        assert result["ok"] is False
        assert result["message_id"] is None
        assert result["error"] == f"HTTP {status}: {reason}"


def test_network_exception_returns_ok_false():
    import requests

    with _tokens(), mock.patch("requests.post", side_effect=requests.ConnectionError(f"boom {CHATSVC_TOKEN}")):
        result = _post()
    assert result["ok"] is False
    assert CHATSVC_TOKEN not in str(result)


def test_token_lookup_failure_returns_ok_false():
    with mock.patch.object(teams_post, "_get_credential", side_effect=RuntimeError(f"bad {GRAPH_TOKEN}")):
        result = _post()
    assert result["ok"] is False
    assert GRAPH_TOKEN not in str(result)


def test_never_includes_token_in_result():
    for resp in (_resp(201), _resp(401, reason="Unauthorized"), _resp(500)):
        with _tokens(), mock.patch("requests.post", return_value=resp):
            result = _post()
        assert CHATSVC_TOKEN not in str(result)
        assert GRAPH_TOKEN not in str(result)


def test_graph_is_used_first_when_both_tokens_exist():
    with _tokens(), mock.patch("requests.post", return_value=_resp(201, {"id": "1712"})) as post:
        result = _post()
    assert result == {"ok": True, "message_id": "1712", "error": None}
    assert post.call_count == 1
    assert post.call_args.args[0] == (
        f"https://graph.microsoft.com/v1.0/teams/{CHANNEL['team_id']}"
        f"/channels/{CHANNEL['thread_id']}/messages/{ROOT_ID}/replies"
    )
    assert post.call_args.kwargs["headers"]["Authorization"] == f"Bearer {GRAPH_TOKEN}"
    assert post.call_args.kwargs["json"]["body"]["contentType"] == "html"


def test_chatsvc_fallback_only_on_graph_auth_refusal():
    with _tokens(), mock.patch("requests.post", side_effect=[_resp(403, reason="Forbidden"),
                                                             _resp(201, {"OriginalArrivalTime": 5})]) as post:
        result = _post()
    assert result["ok"] is True and post.call_count == 2
    assert "chatsvc" in post.call_args.args[0]


def test_graph_server_error_does_not_fall_back():
    with _tokens(), mock.patch("requests.post", return_value=_resp(500, reason="Internal Server Error")) as post:
        assert _post()["ok"] is False
    assert post.call_count == 1
    assert "graph.microsoft.com" in post.call_args.args[0]


def test_no_tokens_at_all():
    with _tokens(chatsvc=None, graph=None), mock.patch("requests.post") as post:
        result = _post()
    assert result["ok"] is False
    post.assert_not_called()


def test_load_tokens_reads_provider_credential_shape():
    cred = {"token": GRAPH_TOKEN, "tokens": {"graph": GRAPH_TOKEN, "chatsvc": CHATSVC_TOKEN}}
    with mock.patch.object(teams_post, "_get_credential", return_value=cred):
        assert teams_post._load_tokens() == (CHATSVC_TOKEN, GRAPH_TOKEN)


def test_accepts_sqlite_row_channel():
    import sqlite3

    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    row = conn.execute(
        "SELECT ? AS team_id, ? AS thread_id", (CHANNEL["team_id"], CHANNEL["thread_id"])
    ).fetchone()
    conn.close()
    with _tokens(), mock.patch("requests.post", return_value=_resp(201)) as post:
        assert _post(channel=row)["ok"] is True
    assert CHANNEL["thread_id"] in post.call_args.args[0]


def test_module_has_no_hardcoded_thread_id():
    source = Path(teams_post.__file__).read_text(encoding="utf-8")
    assert "@thread." not in source


def test_markdown_subset_renders_as_safe_html():
    text = ("Set the job time zone.\n\n1. Open the `Schedule` page.\n2. Edit the job\n"
            "- **Note**: <script>x</script>\n\n```\nkirocrew cron list\n```\n\nApplies to kirocrew 0.9.0")
    out = teams_post.markdown_to_html(text)
    assert out == ("<p>Set the job time zone.</p>"
                   "<ol><li>Open the <code>Schedule</code> page.</li><li>Edit the job</li></ol>"
                   "<ul><li><b>Note</b>: &lt;script&gt;x&lt;/script&gt;</li></ul>"
                   "<pre><code>kirocrew cron list</code></pre>"
                   "<p>Applies to kirocrew 0.9.0</p>")
