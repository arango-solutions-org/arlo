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
    Confluence: whole spaces (optionally filtered) and picked pages (optionally with their children).

    Options:
      spaces: [KEY | {key, title_match, modified_within_days, category, product, version, note}]
      pages:  [id | {id, include_children, title_match, modified_within_days, category, product, version, note}]
      title_match, modified_within_days, include_children, category, product: defaults for every entry
    Filters: title_match (a regular expression the title must match, case-insensitive),
    modified_within_days (only pages edited in the last N days: the maintained ones).
    Confluence pages approved on the admin page (review.links_for) are added as picked pages.
    """

    type_name = "confluence"

    FIELDS = ("category", "product", "version", "lifecycle")

    def entries(self) -> list[dict]:
        """Every space and page entry, with the source's defaults filled in: {kind, key|id, ...}."""
        from ..fetchers import confluence_page_id, confluence_space_key
        from ..review import links_for

        defaults = {k: self.opt(k) for k in ("title_match", "modified_within_days", "include_children") if self.opt(k)}
        entries = []
        for spec in self.opt("spaces") or []:
            spec = {"key": spec} if isinstance(spec, str) else dict(spec)
            entries.append({**defaults, **spec, "kind": "space", "key": str(spec["key"])})
        for spec in self.opt("pages") or []:
            spec = {"id": spec} if isinstance(spec, (str, int)) else dict(spec)
            entries.append({**defaults, **spec, "kind": "page", "id": str(spec["id"])})
        listed_spaces = {e["key"] for e in entries if e["kind"] == "space"}
        for link in links_for(self.source, self.settings):  # picked on purpose: no filters
            approved = {"approved": True, "title": link.get("title", ""), "url": link.get("url", ""),
                        "internal": link.get("internal", True), **{k: link[k] for k in self.FIELDS if link.get(k)}}
            key = link.get("space") if link.get("scope") == "space" else confluence_space_key(link.get("url", ""), self.settings)
            if key:
                if key not in listed_spaces:  # a space in the registry keeps its own settings
                    listed_spaces.add(key)
                    entries.append({**approved, "kind": "space", "key": key})
                continue
            page_id = confluence_page_id(link.get("url", ""), self.settings)
            if page_id:
                entries.append({**approved, "kind": "page", "id": page_id,
                                "include_children": bool(link.get("include_children"))})
        return entries

    @staticmethod
    def entry_id(entry: dict) -> str:
        return f"space:{entry['key']}" if entry["kind"] == "space" else f"page:{entry['id']}"

    def collect(self) -> CollectResult:
        client = AtlassianClient(self.settings)
        listing: dict[str, tuple[dict, dict]] = {}  # page id -> (page, the entry that picked it): the first entry wins
        result = CollectResult(present_ids=set())

        def take(page: dict, entry: dict) -> None:
            if str(page["id"]) in listing:
                return
            if entry.get("modified_within_days") and not (page.get("version") or {}).get("createdAt"):
                page = client.confluence_page(str(page["id"]))  # a child listing has no edit date to filter on
            if self._wanted(page, entry):
                listing[str(page["id"])] = (page, entry)

        for entry in self.entries():
            try:
                if entry["kind"] == "space":
                    for page in client.confluence_space_pages(entry["key"]):
                        take(page, entry)
                    continue
                take(client.confluence_page(entry["id"]), entry)
                if entry.get("include_children"):  # every page below it, not only the direct children
                    for child in client.confluence_descendants(entry["id"]):
                        take(child, entry)
            except Exception as exc:
                what = f"space {entry['key']}" if entry["kind"] == "space" else f"page {entry['id']}"
                result.errors.append(f"{what}: {exc}")
                # Keep what we had: a failed listing is not a deletion.
                result.present_ids |= set(self.known) if entry["kind"] == "space" else {f"confluence:{entry['id']}"}
        for page_id, (page, entry) in listing.items():
            doc_id = f"confluence:{page_id}"
            result.present_ids.add(doc_id)
            version = str((page.get("version") or {}).get("number", ""))
            known = self.known.get(doc_id)
            full_page = page if (page.get("body") or {}).get("storage") else None
            try:
                if not version:  # child listings carry no version: read the page to know whether it changed
                    full_page = client.confluence_page(page_id)
                    version = str((full_page.get("version") or {}).get("number", ""))
                if known and known.get("extra", {}).get("Confluence version") == version and not self.full:
                    continue
                full_page = full_page or client.confluence_page(page_id)
                title, body = client.confluence_page_markdown(full_page)
            except Exception as exc:
                result.errors.append(f"page {page_id}: {exc}")
                if known:
                    result.present_ids.add(doc_id)
                continue
            fields = self.base_fields()
            if "internal" in entry:
                fields["internal"] = bool(entry["internal"])
            fields.update({k: str(entry[k]) for k in self.FIELDS if entry.get(k)})
            result.documents.append(
                Document(
                    doc_id=doc_id,
                    title=title,
                    body=body,
                    url=client.confluence_url(full_page),
                    last_modified=(full_page.get("version") or {}).get("createdAt", ""),
                    extra={"Confluence version": version, "_entry": self.entry_id(entry)},  # "_": not content
                    **fields,
                )
            )
        return result

    def _wanted(self, page: dict, entry: dict | None = None) -> bool:
        entry = entry if entry is not None else self.options
        pattern = entry.get("title_match")
        if pattern and not re.search(pattern, page.get("title") or "", re.I):
            return False
        days = entry.get("modified_within_days")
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
