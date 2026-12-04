"""
Live sources: systems Arlo asks at question time instead of loading them into the knowledge
graph (registry type `mcp`, config/sources.yaml). Jira is the first: "how many bugs were
opened in November?" has no answer in documents, only in Jira itself.

A live source is one of:
  url: ...          a remote MCP server (streamable HTTP), e.g. Atlassian's Rovo MCP server
  builtin: jira     Arlo's own Jira tools over the Jira REST API, with the ATLASSIAN_* login

Only read-only tools are offered to the model (a remote tool counts as read-only when the
server marks it so, readOnlyHint); a `tools:` list narrows them further. Secrets never sit
in the registry: `auth` names the environment variables that hold them.

Which sources a question needs is decided with the question's understanding (understand.py:
one Decisions predicate per live source, built from its `use_for`). Then investigate() runs a
short tool loop (OpenAI function calling, ARLO_CHAT_MODEL) and returns its findings: the
answer itself when the documents cannot help, or facts for the documents' answer.
"""
from __future__ import annotations

import asyncio
import base64
import json
import os
import re
from collections import Counter
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from datetime import date

from .registry import Source

MAX_ROUNDS = 8
MAX_RESULT_CHARS = 30_000  # one tool result, as the model sees it
EXACT_COUNT_LIMIT = 2000  # up to this many matches, a Jira search counts and groups them all exactly


@dataclass
class Findings:
    answer: str = ""
    sources: list[dict] = field(default_factory=list)  # {title, url, snippet}: for the Sources list
    calls: list[dict] = field(default_factory=list)  # {source, tool, arguments, error?}: what was asked
    error: str = ""


@dataclass
class _Tool:
    source: str
    name: str  # the tool's own name
    description: str
    schema: dict
    call: object  # async (arguments: dict) -> str

    @property
    def function_name(self) -> str:  # unique across sources, within OpenAI's name rules
        return re.sub(r"[^A-Za-z0-9_-]", "_", f"{self.source}__{self.name}")[:64]


def describe(source: Source) -> dict:
    """A live source for the admin page and Ask Arlo's pop-up: what it answers, how it connects, if it is set up."""
    o = source.options
    missing = [v for v in _env_names(o) if not os.environ.get(v)]
    if o.get("builtin") == "jira":
        missing = [v for v in ("ATLASSIAN_BASE_URL", "ATLASSIAN_EMAIL", "ATLASSIAN_API_TOKEN") if not os.environ.get(v)]
    return {
        "name": source.name,
        "label": o.get("label") or source.name,
        "description": source.description,
        "use_for": o.get("use_for", ""),
        "connection": f"built-in: {o['builtin']}" if o.get("builtin") else o.get("url", ""),
        "tools": list(o.get("tools") or ([] if o.get("url") else BUILTIN_TOOL_NAMES.get(o.get("builtin", ""), []))),
        "enabled": source.enabled,
        "ready": not missing,
        "missing": missing,
    }


def investigate(question: str, sources: list[Source], settings, answer_alone: bool, today: str | None = None) -> Findings:
    """Ask the live sources (a blocking call: it runs its own event loop)."""
    try:
        return asyncio.run(_investigate(question, sources, settings, answer_alone, today))
    except Exception as exc:  # noqa: BLE001 - the documents still answer
        return Findings(error=f"{type(exc).__name__}: {exc}")


# ---------------------------------------------------------------------------- the tool loop
async def _investigate(question, sources, settings, answer_alone, today) -> Findings:
    from openai import AsyncOpenAI

    findings = Findings()
    async with AsyncExitStack() as stack:
        tools: list[_Tool] = []
        notes = []
        for source in sources:
            try:
                tools += await _open(source, settings, stack, findings)
                if source.options.get("instructions"):
                    notes.append(f"{source.name}: {source.options['instructions'].strip()}")
            except Exception as exc:  # noqa: BLE001 - one source down: the others still answer
                findings.calls.append({"source": source.name, "tool": "(connect)", "error": f"{type(exc).__name__}: {exc}"})
        if not tools:
            findings.error = "; ".join(c["error"] for c in findings.calls if c.get("error")) or "no tools"
            return findings
        by_name = {t.function_name: t for t in tools}
        system = (
            f"Today is {today or date.today().isoformat()}. You answer the user's question from live company systems, "
            "using the tools. Run the searches the question needs (for Jira, write JQL; dates as \"YYYY-MM-DD\"; a "
            "month is created >= its first day AND created < the next month's first day). Use the counts the tools "
            "return; never estimate a count from a page of results. Then answer in Markdown: the result first, "
            "exactly; then, for counts, the main groups the tool returned (by project, status ...) in a short "
            "list; then the search you ran (the JQL, in backticks) so readers can repeat it; link issue keys to "
            "their URLs. If a search fails or returns nothing, say so and show the search."
            + ("" if answer_alone else " Your answer is passed to another assistant as facts: be complete and terse.")
            + ("\n\nNotes on the tools:\n" + "\n".join(notes) if notes else "")
        )
        messages = [{"role": "system", "content": system}, {"role": "user", "content": question}]
        specs = [{"type": "function", "function": {"name": t.function_name, "description": t.description[:1000],
                                                   "parameters": t.schema or {"type": "object", "properties": {}}}}
                 for t in tools]
        client = AsyncOpenAI(api_key=settings.openai_api_key, timeout=120)
        for _ in range(MAX_ROUNDS):
            response = await client.chat.completions.create(model=settings.chat_model, messages=messages, tools=specs)
            message = response.choices[0].message
            if not message.tool_calls:
                findings.answer = (message.content or "").strip()
                break
            messages.append(message.model_dump(exclude_none=True))
            for call in message.tool_calls:
                tool = by_name.get(call.function.name)
                try:
                    arguments = json.loads(call.function.arguments or "{}")
                except json.JSONDecodeError:
                    arguments = {}
                record = {"source": tool.source if tool else "?", "tool": tool.name if tool else call.function.name,
                          "arguments": arguments}
                try:
                    result = await tool.call(arguments) if tool else f"No tool named {call.function.name}"
                except Exception as exc:  # noqa: BLE001 - the model sees the error and can retry
                    result = f"Error: {type(exc).__name__}: {exc}"
                    record["error"] = result
                findings.calls.append(record)
                messages.append({"role": "tool", "tool_call_id": call.id, "content": result[:MAX_RESULT_CHARS]})
        else:
            findings.error = f"no answer after {MAX_ROUNDS} tool rounds"
    _cite_urls(findings)
    return findings


def _cite_urls(findings: Findings) -> None:
    """Issue links written in the answer that no tool reported as a source (remote servers)."""
    known = {s["url"] for s in findings.sources}
    for url in re.findall(r"https?://[^\s\)\]>\"']+/browse/[A-Z][A-Z0-9_]+-\d+", findings.answer):
        if url not in known:
            known.add(url)
            findings.sources.append({"title": url.rsplit("/", 1)[1], "url": url, "snippet": ""})


# ---------------------------------------------------------------------------- connecting
def _env_names(options: dict) -> list[str]:
    auth = options.get("auth") or {}
    names = [auth.get(k) for k in ("username_env", "password_env", "token_env") if auth.get(k)]
    names += list((options.get("headers_env") or {}).values())
    return names


async def _open(source: Source, settings, stack: AsyncExitStack, findings: Findings) -> list[_Tool]:
    o = source.options
    if o.get("builtin") == "jira":
        return _jira_tools(source, settings, findings)
    if o.get("builtin"):
        raise ValueError(f"unknown built-in tool set {o['builtin']!r}")
    if not o.get("url"):
        raise ValueError("an mcp source needs `url` (a remote MCP server) or `builtin`")
    return await _remote_tools(source, stack)


async def _remote_tools(source: Source, stack: AsyncExitStack) -> list[_Tool]:
    import httpx2
    from mcp.client.session import ClientSession
    from mcp.client.streamable_http import streamable_http_client

    o = source.options
    headers = {name: os.environ.get(env, "") for name, env in (o.get("headers_env") or {}).items()}
    auth = o.get("auth") or {}
    env = lambda key: os.environ.get(auth.get(key) or "", "")  # noqa: E731
    if auth.get("type") == "basic":
        headers["Authorization"] = "Basic " + base64.b64encode(f"{env('username_env')}:{env('password_env')}".encode()).decode()
    elif auth.get("type") == "bearer":
        headers["Authorization"] = "Bearer " + env("token_env")
    http = await stack.enter_async_context(httpx2.AsyncClient(headers=headers, timeout=float(o.get("timeout", 60))))
    streams = await stack.enter_async_context(streamable_http_client(o["url"], http_client=http))
    session = await stack.enter_async_context(ClientSession(streams[0], streams[1]))
    await session.initialize()
    allowed = set(o.get("tools") or [])
    tools = []
    for t in (await session.list_tools()).tools:
        read_only = bool(t.annotations and t.annotations.read_only_hint)
        if not read_only or (allowed and t.name not in allowed):
            continue  # never a tool that can change anything

        async def call(arguments, _name=t.name):
            result = await session.call_tool(_name, arguments)
            text = "\n".join(getattr(c, "text", "") or "" for c in result.content or [])
            return ("Error: " if result.is_error else "") + (text or json.dumps(result.structured_content or {}))

        tools.append(_Tool(source.name, t.name, t.description or "", t.input_schema or {}, call))
    if not tools:
        raise RuntimeError("the server offers no read-only tools" + (" of those listed" if allowed else ""))
    return tools


# ---------------------------------------------------------------------------- built-in: Jira
BUILTIN_TOOL_NAMES = {"jira": ["jira_search", "jira_issue"]}
_JIRA_FIELDS = ["summary", "status", "issuetype", "project", "priority", "created", "updated", "resolutiondate",
                "assignee", "reporter", "fixVersions", "labels"]


def _jira_tools(source: Source, settings, findings: Findings) -> list[_Tool]:
    from .connectors.atlassian import AtlassianClient

    client = AtlassianClient(settings)  # raises when the ATLASSIAN_* login is missing
    seen: set[str] = set()

    def cite(issues: list[dict]) -> None:
        for issue in issues:
            if issue["url"] not in seen and len(findings.sources) < 25:
                seen.add(issue["url"])
                findings.sources.append({"title": f"{issue['key']}: {issue['summary']}", "url": issue["url"],
                                         "snippet": " · ".join(x for x in (issue["type"], issue["status"],
                                                                           "created " + issue["created"]) if x),
                                         "last_modified": issue.get("updated", ""), "internal": True})

    def row(issue: dict) -> dict:
        f = issue.get("fields") or {}
        name = lambda v: (v or {}).get("name") or (v or {}).get("displayName") or ""  # noqa: E731
        return {"key": issue["key"], "summary": f.get("summary", ""), "type": name(f.get("issuetype")),
                "status": name(f.get("status")), "project": (f.get("project") or {}).get("key", ""),
                "priority": name(f.get("priority")), "assignee": name(f.get("assignee")),
                "reporter": name(f.get("reporter")), "created": (f.get("created") or "")[:10],
                "updated": (f.get("updated") or "")[:10], "resolved": (f.get("resolutiondate") or "")[:10],
                "fix_versions": [v.get("name") for v in f.get("fixVersions") or []], "labels": f.get("labels") or [],
                "url": client.jira_url(issue["key"])}

    def search(jql: str, max_results: int = 20) -> str:
        count = client.session.post(client.base + "/rest/api/3/search/approximate-count", json={"jql": jql}, timeout=60)
        if count.status_code >= 400:
            return f"Error: JQL rejected ({count.status_code}): {count.text[:500]}"
        approx = count.json().get("count", 0)
        exact = approx <= EXACT_COUNT_LIMIT
        issues = [row(i) for i in client.jira_search(jql, fields=",".join(_JIRA_FIELDS))] if exact else []
        if not exact:  # too many to count one by one: the first page only, and the approximate count
            first = client.get("/rest/api/3/search/jql", jql=jql, fields=",".join(_JIRA_FIELDS), maxResults=100)
            issues = [row(i) for i in first.get("issues", [])]
        shown = issues[: max(1, min(int(max_results or 20), 100))]
        cite(shown)
        group = lambda key: dict(Counter(i[key] or "(none)" for i in issues).most_common(25))  # noqa: E731
        return json.dumps({
            "jql": jql, "total": len(issues) if exact else approx, "total_is_exact": exact,
            "by_project": group("project"), "by_status": group("status"), "by_type": group("type"),
            "by_priority": group("priority"),
            **({"by_assignee": group("assignee")} if exact else {}),
            "note": None if exact else f"Over {EXACT_COUNT_LIMIT} matches: total is Jira's approximate count, groups cover the first 100.",
            "issues": shown,
        }, default=str)

    def issue(key: str) -> str:
        data = client.jira_issue(key)
        title, body = client.jira_issue_markdown(data)
        one = row(data)
        cite([one])
        return json.dumps({**one, "title": title, "text": body[:20000]}, default=str)

    async def call_search(arguments):
        return await asyncio.to_thread(search, arguments.get("jql", ""), arguments.get("max_results", 20))

    async def call_issue(arguments):
        return await asyncio.to_thread(issue, arguments.get("key", ""))

    site = settings.atlassian_base_url
    return [
        _Tool(source.name, "jira_search",
              f"Search Jira ({site}) with JQL. Returns the total number of matching issues (exact up to "
              f"{EXACT_COUNT_LIMIT}), counts by project, status, type, priority and assignee, and the first issues. "
              "Use it for counts and lists (bugs opened in a month, open issues of a project, who works on what).",
              {"type": "object", "properties": {
                  "jql": {"type": "string", "description": "JQL, e.g. issuetype = Bug AND created >= \"2026-11-01\" "
                                                           "AND created < \"2026-12-01\" ORDER BY created DESC"},
                  "max_results": {"type": "integer", "description": "Issues to list (1-100, default 20); counts always cover all matches"}},
               "required": ["jql"]},
              call_search),
        _Tool(source.name, "jira_issue", "One Jira issue by key (e.g. BTS-2609): its fields and description.",
              {"type": "object", "properties": {"key": {"type": "string"}}, "required": ["key"]}, call_issue),
    ]
