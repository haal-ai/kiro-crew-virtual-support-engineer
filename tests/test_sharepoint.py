"""Tests for backend/sharepoint.py. No network: requests and the token are mocked."""

from __future__ import annotations

import base64
import logging
import sys
from contextlib import ExitStack
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend import sharepoint  # noqa: E402

TOKEN = "graph-secret-token-value"
GRAPH = "https://graph.microsoft.com/v1.0"
FOLDER_URL = "https://contoso.sharepoint.com/:f:/s/Support/EgAbc?e=xY"
SHARE_ID = "u!aHR0cHM6Ly9jb250b3NvLnNoYXJlcG9pbnQuY29tLzpmOi9zL1N1cHBvcnQvRWdBYmM_ZT14WQ"
DRIVE = "b!AbC-dEf_123"
ITEM = "01FOLDERITEMID"
FOLDER_WEB = "https://contoso.sharepoint.com/sites/Support/Shared%20Documents/VSE"
FOLDER_ITEM = {
    "id": ITEM,
    "name": "VSE",
    "webUrl": FOLDER_WEB,
    "folder": {"childCount": 0},
    "parentReference": {"driveId": DRIVE},
}


def _resp(status: int, body=None) -> mock.Mock:
    resp = mock.Mock()
    resp.status_code = status
    resp.json.return_value = body if body is not None else {}
    resp.text = f"body mentioning {TOKEN}"  # must never be echoed
    return resp


def _graph_error(status: int, code: str, message: str = "") -> mock.Mock:
    return _resp(status, {"error": {"code": code, "message": message}})


class FakeGraph:
    """In-memory Graph: one shared folder, subfolders created by POST, files by PUT."""

    def __init__(self, item=None, share_status=200, put_status=201, put_body=None):
        self.item = FOLDER_ITEM if item is None else item
        self.share_status = share_status
        self.put_status = put_status
        self.put_body = put_body
        self.subfolders: dict[str, str] = {}
        self.calls: list[tuple] = []

    def get(self, url, **kwargs):
        self.calls.append(("GET", url, kwargs))
        if url == f"{GRAPH}/shares/{SHARE_ID}/driveItem":
            if self.share_status != 200:
                return _graph_error(self.share_status, "accessDenied", "Access denied")
            return _resp(200, self.item)
        prefix = f"{GRAPH}/drives/{DRIVE}/items/{ITEM}:/"
        if url.startswith(prefix):
            name = url[len(prefix):]
            if name in self.subfolders:
                return _resp(200, {"id": self.subfolders[name], "name": name, "folder": {}})
            return _graph_error(404, "itemNotFound", "The resource could not be found.")
        raise AssertionError(f"unexpected GET {url}")

    def post(self, url, **kwargs):
        self.calls.append(("POST", url, kwargs))
        assert url == f"{GRAPH}/drives/{DRIVE}/items/{ITEM}/children"
        name = kwargs["json"]["name"]
        self.subfolders[name] = f"SUB{len(self.subfolders) + 1}"
        return _resp(201, {"id": self.subfolders[name], "name": name, "folder": {}})

    def put(self, url, **kwargs):
        self.calls.append(("PUT", url, kwargs))
        if self.put_status not in (200, 201):
            return _graph_error(self.put_status, "accessDenied", f"denied for {TOKEN}")
        name = url[: -len(":/content")].rsplit(":/", 1)[1]
        body = self.put_body if self.put_body is not None else {
            "id": f"FILE-{name}",
            "webUrl": f"{FOLDER_WEB}/question-7/{name}",
        }
        return _resp(201, body)

    def methods(self, method: str) -> list[tuple]:
        return [c for c in self.calls if c[0] == method]

    def patch(self, token=TOKEN) -> ExitStack:
        stack = ExitStack()
        cred = {"token": token, "tokens": {"graph": token}}
        stack.enter_context(mock.patch.object(sharepoint, "_get_credential", return_value=cred))
        stack.enter_context(mock.patch("requests.get", side_effect=self.get))
        stack.enter_context(mock.patch("requests.post", side_effect=self.post))
        stack.enter_context(mock.patch("requests.put", side_effect=self.put))
        return stack


def _upload(graph: FakeGraph, files, subfolder="question-7", url=FOLDER_URL):
    with graph.patch():
        return sharepoint.upload_files(url, files, subfolder=subfolder)


# ── share id and URL validation ───────────────────────────────────────────


def test_share_id_is_unpadded_base64url_with_prefix():
    assert sharepoint.share_id(FOLDER_URL) == SHARE_ID
    # Standard base64 of this URL has '/' and '==' padding; base64url must not.
    assert "/" in base64.b64encode(FOLDER_URL.encode()).decode()
    assert "=" not in SHARE_ID and "/" not in SHARE_ID and "+" not in SHARE_ID
    # '+' in standard base64 becomes '-'.
    assert sharepoint.share_id("https://contoso.sharepoint.com/sites/s/Docs/~>?x") == (
        "u!aHR0cHM6Ly9jb250b3NvLnNoYXJlcG9pbnQuY29tL3NpdGVzL3MvRG9jcy9-Pj94"
    )


def test_invalid_urls_are_refused_without_any_request():
    graph = FakeGraph()
    bad = [
        None,
        "",
        "   ",
        123,
        "http://contoso.sharepoint.com/sites/x",
        "https://evil.example.com/sites/x",
        "https://contoso.sharepoint.com.evil.net/sites/x",
        "https://sharepoint.com/sites/x",
        "https://user@contoso.sharepoint.com/sites/x",
        "https://contoso.sharepoint.com/sites/a b",
        "file:///etc/passwd",
    ]
    with graph.patch():
        for url in bad:
            result = sharepoint.check_folder(url)
            assert result["ok"] is False and result["error"], url
            uploads = sharepoint.upload_files(url, [{"name": "a.txt", "data": b"x"}], subfolder="q-1")
            assert uploads[0]["ok"] is False and uploads[0]["error"], url
    assert graph.calls == []


# ── check_folder ──────────────────────────────────────────────────────────


def test_check_folder_resolves_folder_via_shares_endpoint():
    graph = FakeGraph()
    with graph.patch():
        result = sharepoint.check_folder(FOLDER_URL)
    assert result == {"ok": True, "drive_id": DRIVE, "item_id": ITEM, "web_url": FOLDER_WEB, "error": None}
    (_method, url, kwargs), = graph.calls
    assert url == f"{GRAPH}/shares/{SHARE_ID}/driveItem"
    assert kwargs["timeout"] == 30
    assert kwargs["headers"]["Authorization"] == f"Bearer {TOKEN}"


def test_non_folder_item_is_refused():
    file_item = {**FOLDER_ITEM, "file": {"mimeType": "text/plain"}}
    del file_item["folder"]
    graph = FakeGraph(item=file_item)
    with graph.patch():
        result = sharepoint.check_folder(FOLDER_URL)
    assert result["ok"] is False
    assert "not a folder" in result["error"]
    uploads = _upload(graph, [{"name": "a.txt", "data": b"x"}])
    assert uploads[0]["ok"] is False and "not a folder" in uploads[0]["error"]
    assert graph.methods("POST") == [] and graph.methods("PUT") == []


def test_unusable_drive_id_from_graph_is_refused():
    graph = FakeGraph(item={**FOLDER_ITEM, "parentReference": {"driveId": "b!x/../other"}})
    with graph.patch():
        result = sharepoint.check_folder(FOLDER_URL)
    assert result["ok"] is False and "drive id" in result["error"]


def test_403_gives_the_plain_permission_message():
    graph = FakeGraph(share_status=403)
    with graph.patch():
        result = sharepoint.check_folder(FOLDER_URL)
    assert result["ok"] is False
    assert result["error"].startswith("HTTP 403 accessDenied: ")
    assert sharepoint.PERMISSION_MESSAGE in result["error"]
    assert "no SharePoint permission" in result["error"]


def test_401_on_upload_gives_the_plain_permission_message():
    graph = FakeGraph(put_status=401)
    (result,) = _upload(graph, [{"name": "a.txt", "data": b"x"}])
    assert result["ok"] is False
    assert result["error"].startswith("HTTP 401")
    assert sharepoint.PERMISSION_MESSAGE in result["error"]


def test_other_http_errors_carry_status_and_graph_code():
    graph = FakeGraph(share_status=404)
    with graph.patch():
        result = sharepoint.check_folder(FOLDER_URL)
    assert result["error"] == "HTTP 404: accessDenied: Access denied"


def test_no_token_gives_plain_error():
    with mock.patch.object(sharepoint, "_get_credential", return_value={"tokens": {}}), \
            mock.patch("requests.get") as get:
        result = sharepoint.check_folder(FOLDER_URL)
    assert result["ok"] is False and "sign in to Teams" in result["error"]
    get.assert_not_called()


def test_timeout_returns_error_without_raising():
    import requests

    with mock.patch.object(sharepoint, "_get_credential", return_value={"tokens": {"graph": TOKEN}}), \
            mock.patch("requests.get", side_effect=requests.Timeout(f"slow {TOKEN}")):
        result = sharepoint.check_folder(FOLDER_URL)
    assert result["ok"] is False and result["error"] == "request timed out after 30 s"


# ── upload_files ──────────────────────────────────────────────────────────


def test_subfolder_is_created_then_reused():
    graph = FakeGraph()
    first = _upload(graph, [{"name": "a.txt", "data": b"one"}])
    assert first[0]["ok"] is True
    (post,) = graph.methods("POST")
    assert post[2]["json"] == {
        "name": "question-7",
        "folder": {},
        "@microsoft.graph.conflictBehavior": "replace",
    }
    assert post[2]["timeout"] == 30

    second = _upload(graph, [{"name": "b.txt", "data": b"two"}])
    assert second[0]["ok"] is True
    assert len(graph.methods("POST")) == 1  # reused, not created again
    puts = graph.methods("PUT")
    assert [p[1] for p in puts] == [
        f"{GRAPH}/drives/{DRIVE}/items/SUB1:/a.txt:/content",
        f"{GRAPH}/drives/{DRIVE}/items/SUB1:/b.txt:/content",
    ]


def test_existing_file_with_subfolder_name_is_refused():
    graph = FakeGraph()

    def get(url, **kwargs):
        if url.endswith(":/question-7"):
            return _resp(200, {"id": "F1", "file": {}})
        return FakeGraph.get(graph, url, **kwargs)

    graph.get = get
    (result,) = _upload(graph, [{"name": "a.txt", "data": b"x"}])
    assert result["ok"] is False and "not a folder" in result["error"]
    assert graph.methods("PUT") == []


def test_upload_returns_web_url_and_sends_bytes():
    graph = FakeGraph()
    results = _upload(graph, [
        {"name": "fix-steps.md", "data": b"# Steps"},
        {"name": "example-config.json", "data": bytearray(b"{}")},
    ])
    assert results == [
        {"name": "fix-steps.md", "ok": True, "web_url": f"{FOLDER_WEB}/question-7/fix-steps.md", "error": None},
        {"name": "example-config.json", "ok": True,
         "web_url": f"{FOLDER_WEB}/question-7/example-config.json", "error": None},
    ]
    put = graph.methods("PUT")[0][2]
    assert put["data"] == b"# Steps"
    assert put["timeout"] == 30
    assert put["headers"]["Authorization"] == f"Bearer {TOKEN}"
    assert put["headers"]["Content-Type"] == "application/octet-stream"


def test_file_over_4_mb_is_refused_and_others_still_upload():
    graph = FakeGraph()
    limit = 4 * 1024 * 1024
    results = _upload(graph, [
        {"name": "big.bin", "data": b"x" * (limit + 1)},
        {"name": "exact.bin", "data": b"x" * limit},
    ])
    assert results[0]["ok"] is False
    assert "larger than 4 MB" in results[0]["error"]
    assert "upload sessions are not supported" in results[0]["error"]
    assert results[1]["ok"] is True
    assert [p[1] for p in graph.methods("PUT")] == [f"{GRAPH}/drives/{DRIVE}/items/SUB1:/exact.bin:/content"]


def test_only_invalid_files_makes_no_request():
    graph = FakeGraph()
    results = _upload(graph, [{"name": "big.bin", "data": b"x" * (4 * 1024 * 1024 + 1)}])
    assert results[0]["ok"] is False
    assert graph.calls == []


def test_invalid_file_names_are_refused():
    graph = FakeGraph()
    bad_names = ["../x.txt", "a/b.txt", "a\\b.txt", "..", ".", "", "a b.txt", "x" * 81, None, "é.txt"]
    results = _upload(graph, [{"name": n, "data": b"x"} for n in bad_names])
    assert len(results) == len(bad_names)
    assert all(r["ok"] is False and "invalid file name" in r["error"] for r in results)
    assert graph.methods("PUT") == []


def test_invalid_subfolder_name_is_refused():
    graph = FakeGraph()
    for subfolder in ("../escape", "a/b", "", None):
        (result,) = _upload(graph, [{"name": "a.txt", "data": b"x"}], subfolder=subfolder)
        assert result["ok"] is False and "invalid subfolder name" in result["error"]
    assert graph.calls == []


def test_bad_entries_never_raise():
    graph = FakeGraph()
    assert _upload(graph, None) == []
    assert _upload(graph, []) == []
    results = _upload(graph, [None, "x", {"name": "a.txt", "data": "text not bytes"}])
    assert [r["ok"] for r in results] == [False, False, False]
    assert results[2]["error"] == "file data must be bytes"
    assert graph.calls == []


def test_unexpected_error_keeps_earlier_uploads():
    graph = FakeGraph()
    original_put = graph.put

    def put(url, **kwargs):
        if "second" in url:
            raise ValueError("boom")
        return original_put(url, **kwargs)

    graph.put = put
    results = _upload(graph, [{"name": "first.txt", "data": b"1"}, {"name": "second.txt", "data": b"2"}])
    assert results[0]["ok"] is True
    assert results[1]["ok"] is False and results[1]["error"] == "request failed: ValueError"


# ── secrets ───────────────────────────────────────────────────────────────


def test_token_never_appears_in_results_or_logs(caplog):
    caplog.set_level(logging.DEBUG)
    outputs = []

    outputs.append(_upload(FakeGraph(), [{"name": "a.txt", "data": b"x"}]))

    for status in (401, 403, 500):
        g = FakeGraph(put_status=status)
        outputs.append(_upload(g, [{"name": "a.txt", "data": b"x"}]))

    # A Graph error message that echoes the token is redacted.
    g = FakeGraph()
    g.get = lambda url, **kw: _graph_error(400, "invalidRequest", f"bad token {TOKEN}")
    with g.patch():
        outputs.append(sharepoint.check_folder(FOLDER_URL))
    assert "[redacted]" in outputs[-1]["error"]

    import requests

    with mock.patch.object(sharepoint, "_get_credential", return_value={"tokens": {"graph": TOKEN}}), \
            mock.patch("requests.get", side_effect=requests.ConnectionError(f"boom {TOKEN}")):
        outputs.append(sharepoint.check_folder(FOLDER_URL))
    with mock.patch.object(sharepoint, "_get_credential", side_effect=RuntimeError(f"bad {TOKEN}")):
        outputs.append(sharepoint.check_folder(FOLDER_URL))
        outputs.append(sharepoint.upload_files(FOLDER_URL, [{"name": "a.txt", "data": b"x"}], subfolder="q-1"))

    for output in outputs:
        assert TOKEN not in str(output)
    assert TOKEN not in caplog.text
