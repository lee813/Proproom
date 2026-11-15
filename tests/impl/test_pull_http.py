"""Remote agents can queue and run a Commons pull without a server-side spec file."""
from __future__ import annotations

import io
import json
import logging
import sys

import pytest
from fastapi.testclient import TestClient

from proproom.api import http, mcp
from proproom.api.registry import OpContext, REGISTRY
from proproom.core import bootstrap, db, worker
from proproom.sdk.context import SourceContext
from proproom.sdk.errors import ProproomError


class CommonsHTTP:
    user_agent = "Proproom-test/1.0"
    allowed_domains = ["upload.wikimedia.org"]

    def __init__(self):
        self.calls = []

    async def get_json(self, url, *, params):
        self.calls.append(dict(params))
        page = {"title": "File:Railway.jpg", "imageinfo": [{
            "url": "https://upload.wikimedia.org/example.jpg", "mime": "image/jpeg", "size": 50,
            "width": 100, "height": 100,
            "extmetadata": {"LicenseShortName": {"value": "CC0"}, "Artist": {"value": "Photographer"}},
        }]}
        return {"query": {"pages": {"1": page}}}


@pytest.mark.parametrize("selector", [{"search": "railway"}, {"category": "Railway stations"}])
def test_http_queues_and_worker_fetches_commons(ctx, fake_download, monkeypatch, selector):
    # Stop only the server's background thread; advance the same worker deterministically below.
    tick = worker.tick
    monkeypatch.setattr(worker, "tick", lambda _: False)
    source_http = CommonsHTTP()
    with TestClient(http.app) as client:
        pm = http._state["pm"]
        monkeypatch.setattr(pm, "get_source_context", lambda name: SourceContext(
            plugin=name, log=logging.getLogger("test.commons"), config={}, http=source_http, keys={}))
        token = bootstrap.read_token(ctx.booted.home)
        response = client.post("/v1/ops/pull", headers={"Authorization": f"Bearer {token}"},
                               json={"spec": {"jobs": [{"source": "commons", "kind": "photo", **selector}]},
                                     "budget": "1M"})
        assert response.status_code == 200
        assert response.json()["state"] == "queued"
        job_id = response.json()["job_id"]
        worker_ctx = OpContext(ctx.booted, plugin_manager=pm)
        for _ in range(20):
            tick(worker_ctx)
            with db.connect(ctx.booted.home.db) as conn:
                job = conn.execute("SELECT state FROM job WHERE id = ?", (job_id,)).fetchone()
                if job["state"] in ("succeeded", "failed"):
                    seen = conn.execute("SELECT decision FROM pull_seen WHERE source = 'commons'").fetchone()
                    break
        assert job["state"] == "succeeded"
        assert seen["decision"] == "taken"
        assert fake_download == ["https://upload.wikimedia.org/example.jpg"]
        searches = [c for c in source_http.calls if c.get("generator")]
        assert len(searches) == 1
        assert searches[0]["generator"] == ("search" if "search" in selector else "categorymembers")


@pytest.mark.parametrize("spec", [None, {}, {"jobs": [None]}, {"jobs": [{}]}])
def test_invalid_inline_spec_is_rejected_before_creating_a_job(ctx, conn, spec):
    with pytest.raises(ProproomError) as error:
        REGISTRY["pull"](ctx, {"spec": spec})
    assert error.value.code == "bad_argument"
    assert conn.execute("SELECT count(*) FROM job").fetchone()[0] == 0


def test_mcp_admin_lists_pull_with_inline_spec(monkeypatch):
    request = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    output = io.StringIO()
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(request) + "\n"))
    monkeypatch.setattr(sys, "stdout", output)
    mcp.run_mcp_server(include_admin=True)
    listed = json.loads(output.getvalue())["result"]["tools"]
    pull = next(tool for tool in listed if tool["name"] == "pull")
    assert {item["type"] for item in pull["inputSchema"]["properties"]["spec"]["oneOf"]} == {"string", "object"}
