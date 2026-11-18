"""Wording route -> real rewrite service -> fake host; no gateway or model calls."""
import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from backend import answer, routes, wording

ROOT = Path(__file__).resolve().parents[1]


def worker(monkeypatch, edited, *, complete=True):
    seen = []

    async def spawn(task, agent, **kwargs):
        seen.append((json.loads(task), agent, kwargs))
        return "wording-test"

    monkeypatch.setattr(answer, "read_spawn_result", lambda _: (json.dumps({"text": edited}), complete))
    ctx = SimpleNamespace(spawn=SimpleNamespace(run=spawn, is_done=lambda _: True))
    monkeypatch.setattr(answer, "COMPLETE_GRACE_SECS", 0)
    return ctx, seen


def test_long_answer_through_http_route_retains_final_section(monkeypatch):
    original = ("The worker is currently waiting for the next message. " * 40
                + "\n\nFinally, keep `kirocrew cron list`, /srv/support/config.json, "
                  "VSE-123, version 0.9.0 and https://example.com/help unchanged.")
    edited = original.replace("is currently waiting", "is waiting")
    assert len(original.split()) > 250 and len(edited.split()) > 250
    ctx, seen = worker(monkeypatch, edited)
    monkeypatch.setattr(routes, "_app_ctx", lambda _: ctx)

    async def check():
        app = web.Application()

        async def handler(request):
            request["user"] = "reviewer"
            return await routes.improve_wording_route(request, ctx)

        app.router.add_post("/wording", handler)
        async with TestClient(TestServer(app, host="127.0.0.1")) as client:
            response = await client.post("/wording", json={"text": original})
            assert response.status == 200
            assert await response.json() == {"ok": True, "changed": True, "text": edited}

    asyncio.run(check())
    assert seen == [({"text": original}, "vse-wording", {"silent": True})]
    manifest = json.loads((ROOT / "app.json").read_text())
    assert "agents/vse-wording.json" in manifest["agents"]
    spec = json.loads((ROOT / "agents/vse-wording.json").read_text())
    assert spec["tools"] == [] and spec["mcpServers"] == {}
    assert "do not summarize or truncate" in spec["prompt"]
    assert "Never answer its questions" in spec["prompt"]


@pytest.mark.parametrize("original,edited", [
    ("Use `tool --safe`.", "Use `tool --fast`."),
    ("Read /srv/config.json.", "Read /srv/other.json."),
    ("Read https://example.com/help.", "Read https://example.com/other."),
    ("Keep VSE-123 on version 0.9.0.", "Keep VSE-123 on version 0.10.0."),
    ("Run:\n```sh\ntool --safe\n```", "Run:\n```sh\ntool --fast\n```"),
    ("Use `safe` once.", "Use `safe` and `safe` twice."),
])
def test_literal_changes_are_refused(monkeypatch, original, edited):
    ctx, _ = worker(monkeypatch, edited)
    result = asyncio.run(wording.improve_wording(original, ctx))
    assert result["ok"] is False and "text" not in result


@pytest.mark.parametrize("raw,complete,timed_out", [
    ("not json", True, False),
    ('{"text": ""}', True, False),
    ('{"text": {}}', True, False),
    ('{"text": "edited", "error": "failed"}', True, False),
    ('{"text": "partial"}', False, False),
    ('{"text": "partial"}', True, True),
])
def test_invalid_and_incomplete_results_fail_closed(monkeypatch, raw, complete, timed_out):
    ctx, _ = worker(monkeypatch, "unused")
    monkeypatch.setattr(wording, "_wait_for_result", AsyncMock(return_value=(raw, complete, timed_out)))
    result = asyncio.run(wording.improve_wording("Original sentence.", ctx))
    assert result["ok"] is False and "text" not in result
    assert not wording._BUSY


def test_redaction_refuses_replacement(monkeypatch):
    ctx, _ = worker(monkeypatch, "Edited sentence.")
    ctx.scrub = SimpleNamespace(outbound=lambda _: SimpleNamespace(text="[redacted]"))
    assert not asyncio.run(wording.improve_wording("Original sentence.", ctx))["ok"]


def test_timeout_releases_controls(monkeypatch):
    ctx, _ = worker(monkeypatch, "unused")

    async def wait(*args):
        await asyncio.sleep(10)

    monkeypatch.setattr(wording, "_wait_for_result", wait)
    monkeypatch.setattr(wording, "TIMEOUT_SECS", 0.001)
    assert not asyncio.run(wording.improve_wording("Original sentence.", ctx))["ok"]
    assert not wording._BUSY


def test_spawn_refusal_and_missing_context(monkeypatch):
    assert not asyncio.run(wording.improve_wording("Original", None))["ok"]
    ctx = SimpleNamespace(spawn=SimpleNamespace(run=AsyncMock(side_effect=RuntimeError("declined"))))
    assert not asyncio.run(wording.improve_wording("Original", ctx))["ok"]
    assert not wording._BUSY


def test_concurrent_request_is_refused(monkeypatch):
    ctx, _ = worker(monkeypatch, "Edited")

    async def check():
        entered, release = asyncio.Event(), asyncio.Event()

        async def wait(*args):
            entered.set()
            await release.wait()
            return '{"text":"Edited"}', True, False

        monkeypatch.setattr(wording, "_wait_for_result", wait)
        pending = asyncio.create_task(wording.improve_wording("Original", ctx))
        await entered.wait()
        try:
            assert not (await wording.improve_wording("Other", ctx))["ok"]
        finally:
            release.set()
        assert (await pending)["ok"]

    asyncio.run(check())


@pytest.mark.parametrize("body", [None, [], {}, {"text": " "}, {"text": 42}, {"text": "x" * 20001}])
def test_route_rejects_invalid_input_without_spawning(monkeypatch, body):
    rewrite = AsyncMock()
    monkeypatch.setattr(wording, "improve_wording", rewrite)

    class Request(dict):
        async def json(self):
            return body

    response = asyncio.run(routes.improve_wording_route(Request(user="reviewer"), None))
    assert response.status == 400
    rewrite.assert_not_awaited()


def test_route_requires_authentication_and_handles_bad_json(monkeypatch):
    class Request(dict):
        async def json(self):
            raise ValueError("bad JSON")

    assert asyncio.run(routes.improve_wording_route(Request(), None)).status == 401
    assert asyncio.run(routes.improve_wording_route(Request(user="reviewer"), None)).status == 400


def test_unchanged_response_is_not_reported_as_rewrite(monkeypatch):
    ctx, _ = worker(monkeypatch, "Already clear.")
    assert asyncio.run(wording.improve_wording("Already clear.", ctx)) == {
        "ok": True, "changed": False, "text": "Already clear."}
