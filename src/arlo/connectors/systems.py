"""
Connectors for Jira (roadmap), Confluence (design pages) and Google Drive (picked files).

Each lists what exists at the source cheaply, compares the source's own change
marker (Jira `updated`, Confluence page version, Drive `modifiedTime`) with the
last sync, and only fetches the full content of what changed. Anything no
longer listed was deleted (or moved out of scope) and is removed from Arlo.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

from ..documents import Document
from .atlassian import AtlassianClient
from .base import CollectResult, Connector


class JiraConnector(Connector):
    """
    Issues matching a JQL query, e.g. roadmap epics.

    Options: jql, status_map {Jira status: roadmap status}, category, product, lifecycle.
    Each document carries its roadmap status, target release (fix versions) and
    the date it was last updated, so answers can say "planned, not a commitment".
    """

    type_name = "jira"

    def collect(self) -> CollectResult:
        client = AtlassianClient(self.settings)
        listing = client.jira_search(self.opt("jql"), fields="updated")
        result = CollectResult(present_ids=set())
        status_map = self.opt("status_map") or {}
        for item in listing:
            key = item["key"]
            doc_id = f"jira:{key}"
            result.present_ids.add(doc_id)
            updated = (item.get("fields") or {}).get("updated", "")
            known = self.known.get(doc_id)
            if known and known.get("last_modified") == updated and not self.full:
                continue
            try:
                issue = client.jira_issue(key)
            except Exception as exc:
                result.errors.append(f"{key}: {exc}")
                continue
            title, body = client.jira_issue_markdown(issue)
            fields = issue.get("fields", {})
            jira_status = (fields.get("status") or {}).get("name", "")
            extra = {
                "Roadmap status": status_map.get(jira_status, jira_status),
                "Target release": ", ".join(v.get("name", "") for v in fields.get("fixVersions") or []),
                "Note": "Roadmap item: a plan, not a commitment" if self.opt("lifecycle") == "planned" else "",
                "Labels": ", ".join(fields.get("labels") or []),
            }
            result.documents.append(
                Document(
                    doc_id=doc_id,
                    title=title,
                    body=body,
                    url=client.jira_url(key),
                    last_modified=fields.get("updated", updated),
                    extra={k: v for k, v in extra.items() if v},
                    **self.base_fields(),
                )
            )
        return result


class ConfluenceConnector(Connector):
    """
    Pages from Confluence spaces and/or specific pages (optionally with their children).

    Options: spaces [KEY], pages [id], include_children (bool), category, product;
    filters: title_match (a regular expression the title must match, case-insensitive),
    modified_within_days (only pages edited in the last N days: the maintained ones).
    """

    type_name = "confluence"

    def collect(self) -> CollectResult:
        client = AtlassianClient(self.settings)
        listing: dict[str, dict] = {}
        for space in self.opt("spaces") or []:
            for page in client.confluence_space_pages(space):
                listing[str(page["id"])] = page
        for page_id in self.opt("pages") or []:
            page = client.confluence_page(str(page_id))
            listing[str(page["id"])] = page
            if self.opt("include_children"):
                for child in client.confluence_children(str(page_id)):
                    listing[str(child["id"])] = child
        listing = {k: p for k, p in listing.items() if self._wanted(p)}
        result = CollectResult(present_ids=set())
        for page_id, page in listing.items():
            doc_id = f"confluence:{page_id}"
            result.present_ids.add(doc_id)
            version = str((page.get("version") or {}).get("number", ""))
            known = self.known.get(doc_id)
            if known and known.get("extra", {}).get("Confluence version") == version and not self.full:
                continue
            try:
                full_page = page if (page.get("body") or {}).get("storage") else client.confluence_page(page_id)
                title, body = client.confluence_page_markdown(full_page)
            except Exception as exc:
                result.errors.append(f"page {page_id}: {exc}")
                continue
            result.documents.append(
                Document(
                    doc_id=doc_id,
                    title=title,
                    body=body,
                    url=client.confluence_url(full_page),
                    last_modified=(full_page.get("version") or {}).get("createdAt", ""),
                    extra={"Confluence version": version},
                    **self.base_fields(),
                )
            )
        return result

    def _wanted(self, page: dict) -> bool:
        pattern = self.opt("title_match")
        if pattern and not re.search(pattern, page.get("title") or "", re.I):
            return False
        days = self.opt("modified_within_days")
        if days:
            edited = (page.get("version") or {}).get("createdAt", "")[:10]
            cutoff = (datetime.now(timezone.utc) - timedelta(days=int(days))).date().isoformat()
            if not edited or edited < cutoff:
                return False
        return True


class DriveConnector(Connector):
    """Specific Google Drive files and folders (direct children). Options: files [id], folders [id]."""

    type_name = "gdrive"

    def collect(self) -> CollectResult:
        from .google import DriveClient

        client = DriveClient(self.settings)
        listing: dict[str, dict] = {}
        for file_id in self.opt("files") or []:
            meta = client.file(file_id)
            if not meta.get("trashed"):
                listing[meta["id"]] = meta
        for folder_id in self.opt("folders") or []:
            for meta in client.children(folder_id):
                if meta["mimeType"] != "application/vnd.google-apps.folder":
                    listing[meta["id"]] = meta
        result = CollectResult(present_ids=set())
        for file_id, meta in listing.items():
            doc_id = f"gdrive:{file_id}"
            result.present_ids.add(doc_id)
            known = self.known.get(doc_id)
            if known and known.get("last_modified") == meta.get("modifiedTime") and not self.full:
                continue
            try:
                title, body = client.markdown(meta)
            except Exception as exc:
                result.errors.append(f"{meta.get('name')}: {exc}")
                continue
            result.documents.append(
                Document(
                    doc_id=doc_id,
                    title=title,
                    body=body,
                    url=meta.get("webViewLink", ""),
                    last_modified=meta.get("modifiedTime", ""),
                    **self.base_fields(),
                )
            )
        return result
