"""
Jira and Confluence Cloud, through their REST APIs.

Authentication: ATLASSIAN_BASE_URL (https://<site>.atlassian.net), ATLASSIAN_EMAIL
and ATLASSIAN_API_TOKEN (https://id.atlassian.com/manage-profile/security/api-tokens).
"""
from __future__ import annotations

import requests

from ..documents import html_to_markdown, tidy_markdown
from ..settings import Settings


class AtlassianClient:
    def __init__(self, settings: Settings):
        if not (settings.atlassian_base_url and settings.atlassian_email and settings.atlassian_api_token):
            raise RuntimeError(
                "Jira/Confluence need ATLASSIAN_BASE_URL, ATLASSIAN_EMAIL and ATLASSIAN_API_TOKEN in .env"
            )
        self.base = settings.atlassian_base_url
        self.session = requests.Session()
        self.session.auth = (settings.atlassian_email, settings.atlassian_api_token)
        self.session.headers["Accept"] = "application/json"

    def get(self, path: str, **params) -> dict:
        response = self.session.get(self.base + path, params=params, timeout=60)
        if response.status_code >= 400:
            raise RuntimeError(f"GET {path} -> {response.status_code}: {response.text[:300]}")
        return response.json()

    # ------------------------------------------------------------------ Jira
    JIRA_FIELDS = ("summary,status,fixVersions,updated,labels,issuetype,priority,description,duedate,"
                   "project,assignee,reporter,created,resolutiondate")

    def jira_search(self, jql: str, fields: str = "updated") -> list[dict]:
        """All issues matching the JQL (enhanced search, paged by token)."""
        issues, token = [], None
        while True:
            params = {"jql": jql, "fields": fields, "maxResults": 100}
            if token:
                params["nextPageToken"] = token
            page = self.get("/rest/api/3/search/jql", **params)
            issues.extend(page.get("issues", []))
            token = page.get("nextPageToken")
            if not token:
                return issues

    def jira_issue(self, key: str) -> dict:
        return self.get(f"/rest/api/3/issue/{key}", fields=self.JIRA_FIELDS, expand="renderedFields")

    def jira_issue_markdown(self, issue: dict) -> tuple[str, str]:
        fields = issue.get("fields", {})
        rendered = issue.get("renderedFields", {}) or {}
        _, description = html_to_markdown(rendered.get("description") or "")
        title = f"{issue['key']}: {fields.get('summary', '')}"
        return title, tidy_markdown(description or "(no description)")

    def jira_url(self, key: str) -> str:
        return f"{self.base}/browse/{key}"

    # ------------------------------------------------------------------ Confluence
    def confluence_space_id(self, key: str) -> str:
        data = self.get("/wiki/api/v2/spaces", keys=key)
        results = data.get("results", [])
        if not results:
            raise RuntimeError(f"Confluence space {key!r} not found")
        return results[0]["id"]

    def _paged(self, path: str, **params) -> list[dict]:
        items, url = [], path
        while url:
            data = self.get(url, **params) if url == path else self.get(url)
            items.extend(data.get("results", []))
            url = (data.get("_links") or {}).get("next")
            if url and url.startswith(self.base):
                url = url[len(self.base) :]
        return items

    def confluence_space(self, key: str) -> dict:
        data = self.get("/wiki/api/v2/spaces", keys=key)
        results = data.get("results", [])
        if not results:
            raise RuntimeError(f"Confluence space {key!r} not found (or the Atlassian login cannot see it)")
        return results[0]

    def confluence_descendants(self, page_id: str, limit: int = 5000) -> list[dict]:
        """Every page below a page (children, their children, ...), parents first."""
        found, queue, seen = [], [str(page_id)], {str(page_id)}
        while queue and len(found) < limit:
            for child in self.confluence_children(queue.pop(0)):
                if str(child["id"]) not in seen and child.get("status", "current") == "current":
                    seen.add(str(child["id"]))
                    found.append(child)
                    queue.append(str(child["id"]))
        return found

    def confluence_space_pages(self, space_key: str) -> list[dict]:
        space_id = self.confluence_space(space_key)["id"]
        return self._paged(f"/wiki/api/v2/spaces/{space_id}/pages", limit=100, status="current")

    def confluence_children(self, page_id: str) -> list[dict]:
        return self._paged(f"/wiki/api/v2/pages/{page_id}/children", limit=100)

    def confluence_page(self, page_id: str) -> dict:
        return self.get(f"/wiki/api/v2/pages/{page_id}", **{"body-format": "storage"})

    def confluence_page_markdown(self, page: dict) -> tuple[str, str]:
        storage = ((page.get("body") or {}).get("storage") or {}).get("value", "")
        _, body = html_to_markdown(f"<main>{storage}</main>")
        return page.get("title", ""), body

    def confluence_url(self, page: dict) -> str:
        webui = (page.get("_links") or {}).get("webui", "")
        return f"{self.base}/wiki{webui}" if webui else f"{self.base}/wiki/pages/{page.get('id')}"
