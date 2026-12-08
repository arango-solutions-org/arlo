"""MCP over HTTP at /mcp (mcp_server.http_app, mounted by api.py): no platform needed.

Added with /mcp. The tools' backend is replaced by a fake, so these test the transport, the
mounting and the startup wiring, not the answers (those come from the query service, as for
/api/ask).
"""
from __future__ import annotations

import json
import subprocess
import sys

import pytest
from fastapi.testclient import TestClient

from arlo import api, mcp_server

HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json",
           # a non-localhost host, as behind the platform: the SDK's default DNS-rebinding protection would reject it
           "Host": "platform.example.com:8529"}


class FakeBackend:
    def __init__(self):
        self.asked = []

    def ask(self, question, version, mode):
        self.asked.append((question, version, mode))
        return {"answer": "**BTS-2609 is To Do.**", "version": {},
                "sources": [{"title": "BTS-2609", "doc_id": "jira:BTS-2609", "url": "https://j/BTS-2609"}]}

    def document(self, id):  # what _LocalBackend.document raises for an unknown id
        from mcp.server.mcpserver.exceptions import ToolError

        raise ToolError(f"No such document: {id}")

    def documents(self, query, version):
        return []

    def features(self, name):
        return []

    def versions(self):
        return {"latest": "3.12", "versions": ["3.11", "3.12"]}


@pytest.fixture(scope="module")
def started():
    """One app start for the module: the SDK's session manager runs only once per process."""
    calls = []
    original = api._start_scheduler
    api._start_scheduler = lambda: calls.append("scheduler")  # no database, no threads
    try:
        with TestClient(api.app) as client:
            yield client, calls
    finally:
        api._start_scheduler = original


@pytest.fixture
def client(started, monkeypatch):
    fake = FakeBackend()
    monkeypatch.setattr(mcp_server, "_backend", fake)
    return started[0], fake


def rpc(client, method, params=None, id=1):
    r = client.post("/mcp", headers=HEADERS, content=json.dumps(
        {"jsonrpc": "2.0", "id": id, "method": method, "params": params or {}}))
    assert r.status_code == 200, r.text
    assert r.headers["content-type"].startswith("application/json")  # json_response: no SSE needed
    return r.json()


INIT = {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "test", "version": "0"}}


def test_startup_still_starts_the_scheduler(started):
    # The lifespan replaced @app.on_event("startup"), which FastAPI skips once there is a lifespan.
    assert started[1] == ["scheduler"]


def test_http_app_uses_the_in_process_backend():
    # Importing api.py (which calls http_app()) switched the tools to the local backend: no HTTP
    # call back to the service they run in.
    assert isinstance(mcp_server._backend, mcp_server._LocalBackend)


def test_initialize_from_the_platform_host(client):
    c, _ = client
    out = rpc(c, "initialize", INIT)
    assert out["result"]["serverInfo"]["name"] == "arlo"
    assert "Jira" in out["result"]["instructions"]


def test_lists_the_tools(client):
    c, _ = client
    rpc(c, "initialize", INIT)
    names = {t["name"] for t in rpc(c, "tools/list", id=2)["result"]["tools"]}
    assert names == {"search_arango_docs", "get_document", "find_documents", "feature_history", "list_versions"}


def test_tool_call_reaches_the_backend_and_is_formatted(client):
    c, fake = client
    rpc(c, "initialize", INIT)
    out = rpc(c, "tools/call", {"name": "search_arango_docs",
                                "arguments": {"question": "status of BTS-2609?", "version": "3.12"}}, id=3)
    text = out["result"]["content"][0]["text"]
    assert "BTS-2609 is To Do" in text and "<https://j/BTS-2609>" in text
    assert fake.asked == [("status of BTS-2609?", "3.12", None)]


def test_backend_error_is_a_tool_error_not_a_crash(client):
    c, _ = client
    rpc(c, "initialize", INIT)
    out = rpc(c, "tools/call", {"name": "get_document", "arguments": {"id": "nope"}}, id=4)
    assert out["result"]["isError"] is True and "No such document" in out["result"]["content"][0]["text"]


def test_post_to_mcp_is_not_redirected(started):
    r = started[0].post("/mcp", headers=HEADERS, content="{}", follow_redirects=False)
    assert r.status_code not in (301, 302, 307, 308)


def test_existing_routes_still_answer(started):
    c = started[0]
    assert c.get("/api/openapi.json").status_code == 200
    assert "/api/ask" in c.get("/api/openapi.json").json()["paths"]


def test_stdio_server_does_not_load_the_query_stack():
    # `arlo mcp` on a laptop must stay as light as before: the local backend imports lazily.
    code = "import sys, arlo.mcp_server; print(any(m.startswith(('arlo.query', 'arlo.store')) for m in sys.modules))"
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True).stdout.strip()
    assert out == "False"


# ---------------------------------------------------------------------------- pages
def test_pages_and_shared_nav(started):
    c = started[0]
    for path in ("/", "/admin", "/mcp-setup", "/about"):
        r = c.get(path)
        assert r.status_code == 200 and "data-arlo-nav" in r.text and "nav.js" in r.text, path
    docs = c.get("/api/docs").text
    assert "../static/nav.js" in docs and "swagger-ui" in docs
    assert c.get("/static/arlo-mcp-auth.sh").text.startswith("#!/bin/sh")


def test_openapi_lists_mcp_and_nothing_else_changed(started):
    paths = started[0].get("/api/openapi.json").json()["paths"]
    assert paths["/mcp"]["post"]["tags"] == ["MCP"]
    assert not any(p in paths for p in ("/mcp-setup", "/about", "/admin", "/"))


def test_mcp_page_notes_match_the_script():
    # every annotation on the MCP page must still start a line of the script it explains
    import re
    from pathlib import Path

    web = Path(__file__).resolve().parent.parent / "src" / "arlo" / "web"
    lines = (web / "arlo-mcp-auth.sh").read_text().splitlines()
    block = (web / "mcp.html").read_text().split("const NOTES = [", 1)[1].split("\n];", 1)[0]
    keys = [json.loads('"' + m + '"') for m in re.findall(r'^\s*\[(?:"((?:[^"\\]|\\.)*)"|\'[^\']*\')', block, re.M) if m]
    keys += re.findall(r"^\s*\['([^']*)'", block, re.M)
    assert len(keys) > 15
    missing = [k for k in keys if not any(line.startswith(k) for line in lines)]
    assert not missing, missing
