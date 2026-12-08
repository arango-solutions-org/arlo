"""
Arlo's MCP server (Part 3.1), for Claude Desktop and Claude Code.

It runs locally over stdio and calls the query service over HTTP
(ARLO_API_URL, default http://127.0.0.1:8080), so it needs no database or
LLM credentials of its own: reaching the query service (laptop, VPN) is the
access control.

    claude mcp add arlo -- arlo mcp

Arlo on the data platform (the Container Manager service): point ARLO_API_URL at the
service's route and give a platform login; the platform authenticates every request,
and the token (valid for a limited time) is fetched and renewed here:

    claude mcp add arlo \
      -e ARLO_API_URL=https://<platform>:8529/_service/uds/_db/arlo/arlo \
      -e ARLO_API_USERNAME=<user> -e ARLO_API_PASSWORD=<password> \
      -- arlo mcp

(ARLO_API_TOKEN instead passes a fixed token.)

The same tools are also served over MCP's streamable HTTP transport, inside the query
service itself, at /mcp (api.py mounts http_app()). Claude Code then connects straight to
Arlo, and nothing runs on the laptop: the stdio server above costs ~60 MB per Claude Code
session, kept for as long as the session is open. On the platform the gateway wants a
platform JWT (1 hour) on every request; Claude Code's `headersHelper` fetches one at
connect and again after a 401 (scripts/arlo-mcp-auth.sh):

    claude mcp add-json arlo --scope user '{"type": "http",
      "url": "https://<platform>:8529/_service/uds/_db/arlo/arlo/mcp",
      "headersHelper": "<path>/scripts/arlo-mcp-auth.sh"}'
"""
from __future__ import annotations

import os

import requests
from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

API_URL = os.environ.get("ARLO_API_URL", "http://127.0.0.1:8080").rstrip("/")
TIMEOUT = float(os.environ.get("ARLO_MCP_TIMEOUT", "300"))

mcp = MCPServer(
    "arlo",
    version="1.0.0",
    instructions=(
        "Arlo answers questions about ArangoDB (AQL, graphs, search, deployment, APIs, drivers) and the Arango "
        "Contextual Data Platform (AI Suite, AutoGraph, AutoRAG ...), from the official documentation, release notes, "
        "internal documents and the roadmap, using GraphRAG on CDP, and from live Jira data (bug counts, issue status, "
        "what a project or person works on). Use search_arango_docs for questions; it knows "
        "which version introduced, deprecated or removed a feature. Pass `version` when the user names one. "
        "Roadmap content is a plan, not a commitment. Cite the sources it returns."
    ),
)


# Every tool only reads from Arlo.
READ_ONLY = ToolAnnotations(readOnlyHint=True, openWorldHint=False)


VERIFY_TLS = os.environ.get("ARLO_API_VERIFY_TLS", os.environ.get("ARANGO_VERIFY_TLS", "true")).lower() not in ("0", "false", "no")
_token = {"value": os.environ.get("ARLO_API_TOKEN", "")}


def _login() -> str:
    """A platform token from ARLO_API_USERNAME / ARLO_API_PASSWORD (POST /_open/auth on the platform)."""
    user, password = os.environ.get("ARLO_API_USERNAME", ""), os.environ.get("ARLO_API_PASSWORD", "")
    if not user:
        return ""
    from urllib.parse import urlsplit

    base = urlsplit(API_URL)
    response = requests.post(f"{base.scheme}://{base.netloc}/_open/auth", json={"username": user, "password": password},
                             timeout=30, verify=VERIFY_TLS)
    if response.status_code >= 400:
        raise RuntimeError(f"Platform login failed: {response.status_code} {response.text[:200]}")
    return response.json().get("jwt", "")


def _request(method: str, path: str, **kwargs):
    for attempt in range(2):
        if not _token["value"] and os.environ.get("ARLO_API_USERNAME"):
            _token["value"] = _login()
        headers = {"Authorization": f"bearer {_token['value']}"} if _token["value"] else {}
        response = requests.request(method, f"{API_URL}{path}", headers=headers, timeout=TIMEOUT, verify=VERIFY_TLS, **kwargs)
        if response.status_code == 401 and attempt == 0 and os.environ.get("ARLO_API_USERNAME"):
            _token["value"] = ""  # expired: log in again once
            continue
        if response.status_code >= 400:
            raise RuntimeError(f"Arlo query service: {response.status_code} {response.text[:300]}")
        return response.json()
    raise RuntimeError("Arlo query service: not authorized (check ARLO_API_USERNAME / ARLO_API_PASSWORD)")


def _get(path: str, **params):
    return _request("get", path, params=params)


def _post(path: str, data: dict):
    return _request("post", path, json=data)


# ---------------------------------------------------------------------------- backends
# The tools get their data from a backend. Added for /mcp over HTTP: there the tools run inside
# the query service, so they call it directly instead of making an HTTP request back to the
# service they run in (which, on the platform, would need a login of its own). The stdio server
# keeps the HTTP backend. Both return what the matching /api route returns, so the tools format
# both the same way. The local backend imports the query stack lazily: `arlo mcp` (stdio) never
# loads it and stays as light as before.
class _HttpBackend:
    """The query service over HTTP (ARLO_API_URL): `arlo mcp`, the stdio server."""

    def ask(self, question, version, mode):
        return _post("/api/ask", {"question": question, "version": version, "mode": mode})

    def document(self, id):
        return _get("/api/document", id=id)

    def documents(self, query, version):
        return _get("/api/documents", q=query, **({"version": version} if version else {}))

    def features(self, name):
        return _get("/api/features", name=name)

    def versions(self):
        return _get("/api/versions")


class _LocalBackend:
    """The query service in this process: /mcp, served by the query service itself (api.py).
    Each method does what the matching route in api.py does."""

    def ask(self, question, version, mode):
        from .query import get_service

        return get_service().ask(question, version, mode)

    def document(self, id):
        from .query import get_service

        doc = get_service().get_document(id)
        if not doc:
            # api.py answers 404. ToolError, not ValueError: the SDK passes a ToolError's text to
            # the client and replaces any other exception's with "Error executing tool ...".
            from mcp.server.mcpserver.exceptions import ToolError

            raise ToolError(f"No such document: {id}")
        return doc

    def documents(self, query, version):
        from .query import get_service

        return get_service().find_documents(query, version, 20)

    def features(self, name):
        from .store import get_db
        from .timeline import feature_history as history

        return history(get_db(create=False), name)

    def versions(self):
        from .query import get_service

        vm = get_service().version_map()
        return {"latest": vm["latest"], "versions": sorted(vm["versions"])}


_backend: _HttpBackend | _LocalBackend = _HttpBackend()


def _format_answer(result: dict) -> str:
    lines = [result.get("answer", "").strip(), ""]
    version = result.get("version") or {}
    if version.get("used"):
        label = "Answered for the latest stable release" if version.get("default") else "Answered for version"
        lines.append(f"_{label}: {', '.join(version['used'])}_")
    if version.get("missing"):
        lines.append(f"_No full documentation loaded for {', '.join(version['missing'])}; release notes and timeline used._")
    if result.get("timeline"):
        lines.append("\n**Feature timeline:**")
        lines.extend(f"- {fact}" for fact in result["timeline"])
    if result.get("sources"):
        lines.append("\n**Sources:**")
        for s in result["sources"]:
            bits = [s.get("title") or s.get("doc_id")]
            if s.get("version"):
                bits.append(f"version {s['version']}")
            if s.get("lifecycle") and s["lifecycle"] != "released":
                bits.append(s["lifecycle"])
            if s.get("internal"):
                bits.append("internal")
            if s.get("last_modified"):
                bits.append(f"updated {s['last_modified'][:10]}")
            link = f" <{s['url']}>" if s.get("url") else ""
            lines.append(f"- {' · '.join(bits)}{link} (id: `{s.get('doc_id')}`)")
    return "\n".join(lines).strip()


@mcp.tool(annotations=READ_ONLY)
def search_arango_docs(question: str, version: str | None = None, mode: str | None = None) -> str:
    """Answer a question about ArangoDB or the Arango Contextual Data Platform, with sources.

    Args:
        question: The question in natural language, e.g. "How do I create a vector index in AQL?"
        version: Optional ArangoDB version such as "3.11", "3.12" or "4.x". Without it, Arlo answers for the
            latest stable release (or the version named in the question).
        mode: leave empty for the default ("local": entities and their relations; best on Arlo's checks),
            or "unified" (faster) or "global" (broad themes across all documents).
    """
    return _format_answer(_backend.ask(question, version, mode))


@mcp.tool(annotations=READ_ONLY)
def get_document(id: str) -> str:
    """Get the full text of one source document, by the id (or URL) that search_arango_docs listed."""
    doc = _backend.document(id)
    header = f"# {doc.get('title')}\n\nURL: {doc.get('url') or '-'} | version: {doc.get('version') or '-'} | " \
             f"updated: {(doc.get('last_modified') or '-')[:10]}\n\n"
    return header + doc.get("text", "") + ("\n\n[truncated]" if doc.get("truncated") else "")


@mcp.tool(annotations=READ_ONLY)
def find_documents(query: str, version: str | None = None) -> str:
    """Find documents by words in their title or URL (for browsing; use search_arango_docs for answers)."""
    rows = _backend.documents(query, version)
    if not rows:
        return "No matching documents."
    return "\n".join(
        f"- {r['title']} (version {r.get('version') or '-'}, updated {(r.get('last_modified') or '-')[:10]}) "
        f"<{r.get('url', '')}> id: `{r['doc_id']}`"
        for r in rows
    )


@mcp.tool(annotations=READ_ONLY)
def feature_history(name: str) -> str:
    """When an ArangoDB feature, AQL function, API, startup option or metric was introduced, deprecated or
    removed, and what replaced it. Example names: "FULLTEXT()", "--query.max-runtime", "SmartGraphs"."""
    rows = _backend.features(name)
    if not rows:
        return f"No timeline entries for {name!r}."
    out = []
    for row in rows:
        out.append(f"**{row['name']}** ({row['kind'].replace('_', ' ')})")
        for e in row["events"]:
            text = f"- {e['event']} in {e['version']}"
            if e.get("replaced_by"):
                text += f"; use {e['replaced_by']} instead"
            if e.get("note"):
                text += f": {e['note']}"
            out.append(text)
    return "\n".join(out)


@mcp.tool(annotations=READ_ONLY)
def list_versions() -> str:
    """The ArangoDB versions Arlo has documentation for, and the latest stable release."""
    data = _backend.versions()
    return f"Latest stable: {data.get('latest')}. Versions with documentation: {', '.join(data.get('versions', []))}."


def http_app():
    """The tools over MCP's streamable HTTP transport, for the query service to serve at /mcp.

    Returns the SDK's Starlette app: api.py adds its one route (/mcp) to its own routes, and runs
    `mcp.session_manager.run()` in its lifespan (the SDK needs that task group running).

    - Local backend: the tools call the query service in this process (see the backends above).
    - stateless_http + json_response: each MCP request is one POST with one JSON answer. No
      session lives in this process between requests, so a restart (every redeploy, the weekly
      sync never restarts it) or a second replica never breaks a client's session, and the
      platform gateway only has to pass plain POSTs, which it does for /api/ask already.
    - DNS-rebinding protection off: the SDK turns it on by default and then accepts only a
      localhost Host header, which would reject every request through the platform
      (Host: <platform>). The protection is for servers on a laptop that a web page could
      reach; here the platform gateway authenticates every request before it reaches Arlo, as
      it does for /api/ask.
    """
    from mcp.server.transport_security import TransportSecuritySettings

    global _backend
    _backend = _LocalBackend()
    return mcp.streamable_http_app(
        streamable_http_path="/mcp", stateless_http=True, json_response=True,
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
