"""
Connectors for internal documents: the drop folder, curated links, and web pages.
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

import requests

from ..documents import SUPPORTED_FILE_TYPES, Document, file_to_markdown
from ..fetchers import USER_AGENT, fetch_url
from .base import CollectResult, Connector


class DropFolderConnector(Connector):
    """
    Every supported file under the drop folder (default data/dropbox/).

    A file can have a sidecar "<file>.meta.json" with: id (stable identity, so a
    later upload can replace it), title, url, version, product, tags. Uploads
    approved on the admin page are written here with such a sidecar.
    """

    type_name = "dropfolder"

    def collect(self) -> CollectResult:
        folder = Path(self.opt("path") or self.settings.dropbox_dir)
        folder.mkdir(parents=True, exist_ok=True)
        result = CollectResult(present_ids=set())
        for path in sorted(folder.rglob("*")):
            if not path.is_file() or path.suffix.lower() not in SUPPORTED_FILE_TYPES or path.name.startswith("."):
                continue
            rel = path.relative_to(folder).as_posix()
            sidecar = path.with_name(path.name + ".meta.json")
            meta = json.loads(sidecar.read_text(encoding="utf-8")) if sidecar.is_file() else {}
            doc_id = f"upload:{meta['id']}" if meta.get("id") else f"dropbox:{rel}"
            result.present_ids.add(doc_id)
            # Unchanged file (same size and time) and already known: skip the conversion work.
            stamp = f"{path.stat().st_size}:{int(path.stat().st_mtime)}:{sidecar.stat().st_mtime if sidecar.is_file() else 0}"
            known = self.known.get(doc_id)
            if known and known.get("extra", {}).get("_stamp") == stamp and not self.full:
                continue
            try:
                title, body = file_to_markdown(path)
            except Exception as exc:
                result.errors.append(f"{rel}: {exc}")
                continue
            fields = self.base_fields()
            fields.update({k: meta[k] for k in ("version", "product", "category", "lifecycle") if meta.get(k)})
            modified = datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).replace(microsecond=0).isoformat()
            result.documents.append(
                Document(
                    doc_id=doc_id,
                    title=meta.get("title") or title,
                    body=body,
                    url=meta.get("url", ""),
                    last_modified=meta.get("last_modified") or modified,
                    tags=list(meta.get("tags", [])),
                    extra={"_stamp": stamp},
                    **fields,
                )
            )
        return result


class LinksConnector(Connector):
    """
    Single URLs, each fetched on its own (fetchers.fetch_url) and re-fetched on every sync:
    those listed in the registry (`urls`) and those approved on the admin page (kept in the
    database, review.links_for). Confluence pages approved on the admin page go to the
    confluence source instead.

    `urls` entries: a URL, or {url, category, product, version, lifecycle, internal, title}.
    Unset values come from the source; approved links are internal unless they say otherwise.
    """

    type_name = "links"

    def entries(self) -> list[dict]:
        from ..review import links_for

        listed = [{"url": e} if isinstance(e, str) else dict(e) for e in self.opt("urls") or []]
        approved = [{"internal": True, **link} for link in links_for(self.source, self.settings)]
        seen, entries = set(), []
        for entry in listed + approved:
            if entry.get("url") and entry["url"] not in seen:
                seen.add(entry["url"])
                entries.append(entry)
        return entries

    def collect(self) -> CollectResult:
        result = CollectResult(present_ids=set())
        for link in self.entries():
            try:
                fetched = fetch_url(link["url"], self.settings)
            except Exception as exc:
                result.errors.append(f"{link['url']}: {exc}")
                # Keep what we had: a fetch failure is not a deletion.
                kept = link.get("doc_id") or (f"url:{link['url'].strip()}" if f"url:{link['url'].strip()}" in self.known else "")
                if kept:
                    result.present_ids.add(kept)
                continue
            doc_id = link.get("doc_id") or fetched.native_id
            result.present_ids.add(doc_id)
            fields = self.base_fields()
            fields["internal"] = bool(link.get("internal", self.source.internal))
            fields["product"] = self.opt("product") or ("internal" if fields["internal"] else "")
            fields.update({k: str(link[k]) for k in ("version", "product", "category", "lifecycle") if link.get(k)})
            result.documents.append(
                Document(
                    doc_id=doc_id,
                    title=link.get("title") or fetched.title,
                    body=fetched.body,
                    url=fetched.url,
                    last_modified=fetched.last_modified,
                    extra={k: v for k, v in fetched.extra.items() if v},
                    **fields,
                )
            )
        return result


class WebConnector(Connector):
    """
    Selected web pages: a list of URLs and/or a sitemap filtered by URL prefixes.

    Only for content that is not available from source. Change detection is by
    content hash.
    """

    type_name = "web"

    def urls(self) -> list[str]:
        urls = list(self.opt("urls") or [])
        sitemap = self.opt("sitemap")
        prefixes = self.opt("include_prefixes") or []
        if sitemap:
            xml = requests.get(sitemap, headers={"User-Agent": USER_AGENT}, timeout=60).text
            for loc in re.findall(r"<loc>\s*([^<\s]+)\s*</loc>", xml):
                if not prefixes or any(loc.startswith(p) for p in prefixes):
                    urls.append(loc)
        limit = int(self.opt("max_pages", 500))
        seen, ordered = set(), []
        for url in urls:
            if url not in seen:
                seen.add(url)
                ordered.append(url)
        return ordered[:limit]

    def collect(self) -> CollectResult:
        result = CollectResult(present_ids=set())
        for url in self.urls():
            doc_id = f"url:{url}"
            result.present_ids.add(doc_id)
            try:
                fetched = fetch_url(url, self.settings)
            except Exception as exc:
                result.errors.append(f"{url}: {exc}")
                continue
            path = urlparse(url).path.strip("/")
            result.documents.append(
                Document(
                    doc_id=doc_id,
                    title=fetched.title,
                    body=fetched.body,
                    url=url,
                    last_modified=fetched.last_modified,
                    section=path.rsplit("/", 1)[0] if "/" in path else "",
                    **self.base_fields(),
                )
            )
        return result
