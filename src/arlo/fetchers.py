"""
Fetch one URL as a document, using the configured credentials for its system.

Used by "Add document" on the admin page and by the links source (curated-links).
GitHub, Jira, Confluence and Google Drive URLs go through their APIs (so
private content works and the identity is the system's own ID); anything else
is fetched as a web page, PDF or text file.

v1 note: the plan calls for each user's own OAuth access. Until single sign-on
exists, Arlo uses the service credentials in .env for these systems.
"""
from __future__ import annotations

import re
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse

import requests

from .documents import file_to_markdown, first_heading, html_to_markdown, split_front_matter, tidy_markdown
from .settings import Settings

USER_AGENT = "Arlo/1.0 (Arango internal documentation assistant)"


@dataclass
class Fetched:
    native_id: str  # "<system>:<id>"
    title: str
    body: str
    url: str
    last_modified: str = ""
    extra: dict = field(default_factory=dict)


def confluence_page_id(url: str, settings: Settings | None = None) -> str:
    """The page ID of a Confluence page URL, or "" for any other URL."""
    parsed = urlparse(str(url).strip())
    base = getattr(settings, "atlassian_base_url", "") if settings else ""
    if not (parsed.netloc.lower().endswith(".atlassian.net") or (base and str(url).startswith(base))):
        return ""
    if "/wiki" not in parsed.path:
        return ""
    match = re.search(r"/pages/(\d+)", parsed.path) or re.search(r"pageId=(\d+)", parsed.query)
    return match.group(1) if match else ""


def confluence_space_key(url: str, settings: Settings | None = None) -> str:
    """The space key of a Confluence space URL (/wiki/spaces/KEY, /overview, ...), or "" (also for a page URL)."""
    parsed = urlparse(str(url).strip())
    base = getattr(settings, "atlassian_base_url", "") if settings else ""
    if not (parsed.netloc.lower().endswith(".atlassian.net") or (base and str(url).startswith(base))):
        return ""
    if confluence_page_id(url, settings):
        return ""
    match = re.match(r"/wiki/spaces/([^/?#]+)", parsed.path)
    return match.group(1) if match else ""


def fetch_url(url: str, settings: Settings) -> Fetched:
    url = url.strip()
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise ValueError("Only http and https URLs can be added")
    host = parsed.netloc.lower()

    if host == "github.com" and "/blob/" in parsed.path:
        return _github(url, parsed.path, settings)
    if host.endswith(".atlassian.net") or (settings.atlassian_base_url and url.startswith(settings.atlassian_base_url)):
        if "/browse/" in parsed.path:
            return _jira(parsed.path.rsplit("/browse/", 1)[1].split("/")[0], settings)
        match = re.search(r"/pages/(\d+)", parsed.path) or re.search(r"pageId=(\d+)", parsed.query)
        if match:
            return _confluence(match.group(1), settings)
    if host in ("docs.google.com", "drive.google.com"):
        match = re.search(r"/d/([A-Za-z0-9_-]{10,})", parsed.path) or re.search(r"id=([A-Za-z0-9_-]{10,})", parsed.query)
        if match:
            return _gdrive(match.group(1), settings)
    return _web(url)


# ---------------------------------------------------------------------------- per system
def _github(url: str, path: str, settings: Settings) -> Fetched:
    # /owner/repo/blob/ref/path/to/file
    parts = path.strip("/").split("/")
    owner, repo, ref, file_path = parts[0], parts[1], parts[3], "/".join(parts[4:])
    headers = {"User-Agent": USER_AGENT, "Accept": "application/vnd.github.raw+json"}
    if settings.github_token:
        headers["Authorization"] = f"Bearer {settings.github_token}"
    api = f"https://api.github.com/repos/{owner}/{repo}"
    response = requests.get(f"{api}/contents/{file_path}", params={"ref": ref}, headers=headers, timeout=60)
    response.raise_for_status()
    last_modified = ""
    commits = requests.get(
        f"{api}/commits",
        params={"path": file_path, "sha": ref, "per_page": 1},
        headers={**headers, "Accept": "application/vnd.github+json"},
        timeout=60,
    )
    if commits.ok and commits.json():
        last_modified = commits.json()[0]["commit"]["committer"]["date"]
    title, body = _bytes_to_markdown(response.content, Path(file_path).name, response.headers.get("content-type", ""))
    return Fetched(f"git:{owner}/{repo}:{file_path}", title, body, url, last_modified)


def _jira(key: str, settings: Settings) -> Fetched:
    from .connectors.atlassian import AtlassianClient

    client = AtlassianClient(settings)
    issue = client.jira_issue(key)
    title, body = client.jira_issue_markdown(issue)
    fields = issue.get("fields", {})
    extra = {
        "Jira status": (fields.get("status") or {}).get("name", ""),
        "Target release": ", ".join(v.get("name", "") for v in fields.get("fixVersions") or []),
    }
    return Fetched(f"jira:{key}", title, body, client.jira_url(key), fields.get("updated", ""), extra)


def _confluence(page_id: str, settings: Settings) -> Fetched:
    from .connectors.atlassian import AtlassianClient

    client = AtlassianClient(settings)
    page = client.confluence_page(page_id)
    title, body = client.confluence_page_markdown(page)
    version = page.get("version") or {}
    return Fetched(
        f"confluence:{page_id}", title, body, client.confluence_url(page), version.get("createdAt", ""),
        {"Confluence version": str(version.get("number", ""))},
    )


def _gdrive(file_id: str, settings: Settings) -> Fetched:
    from .connectors.google import DriveClient

    client = DriveClient(settings)
    meta = client.file(file_id)
    title, body = client.markdown(meta)
    return Fetched(f"gdrive:{file_id}", title, body, meta.get("webViewLink", ""), meta.get("modifiedTime", ""))


def _web(url: str) -> Fetched:
    response = requests.get(url, headers={"User-Agent": USER_AGENT}, timeout=60)
    response.raise_for_status()
    content_type = response.headers.get("content-type", "").lower()
    if "html" in content_type or not content_type:
        title, body = html_to_markdown(response.text, url)
    else:
        title, body = _bytes_to_markdown(response.content, Path(urlparse(url).path).name or "page", content_type)
    return Fetched(f"url:{url}", title or url, body, url, _http_date(response.headers.get("last-modified", "")))


def _http_date(value: str) -> str:
    """A Last-Modified header (RFC 1123) as an ISO date, like the other sources' dates."""
    from email.utils import parsedate_to_datetime

    try:
        return parsedate_to_datetime(value).isoformat() if value else ""
    except (TypeError, ValueError):
        return ""


def _bytes_to_markdown(content: bytes, name: str, content_type: str) -> tuple[str, str]:
    suffix = Path(name).suffix.lower()
    if not suffix:
        suffix = ".pdf" if "pdf" in content_type else ".html" if "html" in content_type else ".txt"
    if suffix in (".md", ".markdown", ".txt", ".rst", ".py", ".js", ".java", ".go", ".aql"):
        text = content.decode("utf-8", errors="replace")
        meta, body = split_front_matter(text)
        return str(meta.get("title") or first_heading(body) or Path(name).stem), tidy_markdown(body)
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / f"file{suffix}"
        path.write_bytes(content)
        return file_to_markdown(path)
