"""
Git connector: Markdown (and text-like) files from a repository.

Pulls from source, not from the published website. Change detection uses the
commits since the last sync (`git diff` from the stored commit to the new
HEAD); a full scan happens on the first run, with --full, or when the stored
commit is no longer reachable (e.g. a force push). Content hashes decide in
the end, so a full scan never causes needless reloads.

Options:
  repo, branch                 the repository
  base_url                     prefix for links to each file
  flavor: hugo                 clean up Hugo shortcodes (docs-hugo)
  versions_file                Hugo versions.yaml, for each version's lifecycle
  sections: [{path, product, version, category, include, exclude, lifecycle}]
  release_notes: {folder, older_category}
                               docs where every version folder repeats the release notes
                               of all earlier versions (docs-hugo): keep one copy of each
                               page, tagged with the version it describes (see below)
"""
from __future__ import annotations

import fnmatch
import re
import subprocess
from pathlib import Path

from ..documents import Document, first_heading, split_front_matter, tidy_markdown
from . import hugo
from .base import CollectResult, Connector

DEFAULT_INCLUDE = ["**/*.md"]

# Bump when the way files are turned into documents changes: the next sync re-reads everything.
FORMAT_VERSION = 4


def _vkey(version: str) -> tuple:
    """Sort key for "3.9" < "3.12" < "4.x"."""
    return tuple(int(p) if p.isdigit() else 99 for p in version.split("."))


def _git(args: list[str], cwd: Path | None = None, check: bool = True) -> str:
    result = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)
    if check and result.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {result.stderr.strip()}")
    return result.stdout


def _match(rel: str, patterns: list[str]) -> bool:
    for pattern in patterns:
        if fnmatch.fnmatch(rel, pattern):
            return True
        # "**/*.md" should also match "x.md" at the top of the section.
        if pattern.startswith("**/") and fnmatch.fnmatch(rel, pattern[3:]):
            return True
    return False


class GitConnector(Connector):
    type_name = "git"

    # ------------------------------------------------------------------ repository
    @property
    def checkout(self) -> Path:
        return self.settings.cache_dir / "git" / self.source.name

    def update_checkout(self) -> str:
        repo = self.opt("repo")
        branch = self.opt("branch", "main")
        url = repo
        token = self.settings.github_token
        if token and repo.startswith("https://github.com/"):
            # Authenticated clone for private repos and higher rate limits; never stored in .git/config.
            url = repo.replace("https://", f"https://x-access-token:{token}@")
        if (self.checkout / ".git").is_dir():
            _git(["fetch", "--quiet", "--filter=blob:none", url, branch], cwd=self.checkout)
            _git(["reset", "--quiet", "--hard", "FETCH_HEAD"], cwd=self.checkout)
        else:
            self.checkout.parent.mkdir(parents=True, exist_ok=True)
            # Partial clone: full history (for commit diffs and last-modified dates),
            # file contents fetched only for the checked-out commit.
            _git(["clone", "--quiet", "--filter=blob:none", "--branch", branch, url, str(self.checkout)])
            if url != repo:
                _git(["remote", "set-url", "origin", repo], cwd=self.checkout)
        return _git(["rev-parse", "HEAD"], cwd=self.checkout).strip()

    # ------------------------------------------------------------------ sections
    def sections(self) -> list[dict]:
        sections = self.opt("sections") or [{"path": ""}]
        result = []
        for s in sections:
            s = dict(s)
            s["path"] = str(s.get("path", "")).strip("/")
            s.setdefault("include", DEFAULT_INCLUDE)
            s.setdefault("exclude", [])
            s.setdefault("category", self.opt("category", "internal"))
            s.setdefault("product", self.opt("product", ""))
            s["version"] = str(s.get("version", "") or "")
            result.append(s)
        return result

    def section_for(self, rel_path: str, sections: list[dict]) -> dict | None:
        best = None
        for s in sections:
            prefix = s["path"] + "/" if s["path"] else ""
            if rel_path.startswith(prefix):
                inner = rel_path[len(prefix) :]
                if not _match(inner, s["include"]) or _match(inner, s["exclude"]):
                    continue
                if best is None or len(s["path"]) > len(best["path"]):
                    best = s
        return best

    # ------------------------------------------------------------------ collecting
    def doc_id(self, rel_path: str) -> str:
        repo = self.opt("repo", "").removesuffix(".git").split("github.com/")[-1]
        return f"git:{repo}:{rel_path}"

    def last_modified_dates(self, paths: list[str]) -> dict[str, str]:
        """{path: ISO date of the last commit touching it}, in one pass over the log."""
        if not paths:
            return {}
        wanted = set(paths)
        dates: dict[str, str] = {}
        prefixes = sorted({s["path"] for s in self.sections()})
        out = _git(
            ["log", "--format=%x00%cI", "--name-only", "--no-renames", "HEAD", "--", *(p or "." for p in prefixes)],
            cwd=self.checkout,
        )
        current = ""
        for line in out.splitlines():
            if line.startswith("\x00"):
                current = line[1:].strip()
            elif line and line in wanted and line not in dates:
                dates[line] = current
                if len(dates) == len(wanted):
                    break
        return dates

    def collect(self) -> CollectResult:
        head = self.update_checkout()
        sections = self.sections()
        previous = self.cursor.get("commit")
        result = CollectResult(cursor={"commit": head, "sections": self._section_signature()})

        # A full scan when asked, on the first run, when the section definitions
        # changed, or when the stored commit is gone (force push, new clone).
        needs_full = (
            self.full
            or not previous
            or not self.known
            or self.cursor.get("sections") != self._section_signature()
            or not self._reachable(previous)
        )
        if needs_full:
            return self._full_scan(head, sections, result)

        if previous == head:
            result.note = f"no new commits ({head[:8]})"
            return result

        # Only the files the commits since the last sync touched.
        diff = _git(["diff", "--name-status", "--no-renames", previous, head], cwd=self.checkout)
        changed_paths, deleted = [], []
        for line in diff.splitlines():
            status, _, path = line.partition("\t")
            if not self.section_for(path, sections):
                continue
            note = self.release_note(path, sections)
            if status.startswith("D"):
                deleted.append(path)
                if note and note["keeper"] and note["keeper"] not in changed_paths:
                    changed_paths.append(note["keeper"])  # another copy of the page takes over
            elif note and not note["keep"]:
                deleted.append(path)  # a duplicate copy: never stored
            elif path not in changed_paths:
                changed_paths.append(path)
        result.removed_ids = {self.doc_id(p) for p in deleted}
        result.note = f"commits {previous[:8]}..{head[:8]}: {len(changed_paths)} files changed, {len(deleted)} deleted"
        self._read_files(changed_paths, sections, result)
        return result

    def _section_signature(self) -> str:
        return f"v{FORMAT_VERSION}:{self.opt('flavor', '')}:{self.opt('sections')!r}:{self.opt('release_notes')!r}"

    # ------------------------------------------------------------------ release notes
    def release_note(self, rel: str, sections: list[dict]) -> dict | None:
        """
        Where a per-version release-notes page belongs, or None for any other file.

        In docs-hugo every version folder carries the release notes of all earlier
        versions (3.12/release-notes/version-3.0/..., 4.x/release-notes/version-3.0/...).
        Loading them all puts up to four near-identical copies in the graph, each tagged
        with its folder's version. Instead, one copy of each page is kept:
          - the copy in the folder of the version it describes, if that folder exists
            (3.12/release-notes/version-3.12/x.md), otherwise the newest folder's copy;
          - tagged with the version it describes, in that version's category, or in
            `older_category` for versions without their own docs (3.0 - 3.9).
        Pages directly in the release-notes folder (its index, "Deprecated and removed
        features") describe their own folder's version and are left alone.

        Returns {"version", "category", "keep" (this copy is the one kept), "keeper" (its path)}.
        """
        options = self.opt("release_notes")
        if not options:
            return None
        section = self.section_for(rel, sections)
        if not section or not section["version"]:
            return None
        folder = str(options.get("folder", "release-notes")).strip("/")
        inner = rel[len(section["path"]) + 1 :] if section["path"] else rel
        match = re.match(rf"^{re.escape(folder)}/version-([^/]+)/(.+)$", inner)
        if not match:
            return None
        described, rest = match.group(1), match.group(2)
        versioned = [s for s in sections if s["version"]]
        copies = []
        for s in versioned:
            copy = f"{s['path']}/{folder}/version-{described}/{rest}" if s["path"] else f"{folder}/version-{described}/{rest}"
            if (self.checkout / copy).is_file() and self.section_for(copy, sections) is s:
                copies.append((s, copy))
        own = [c for c in copies if c[0]["version"] == described]
        keeper = own[0] if own else max(copies, key=lambda c: _vkey(c[0]["version"])) if copies else (None, "")
        home = next((s for s in versioned if s["version"] == described), None)
        category = home["category"] if home else options.get("older_category") or section["category"]
        return {"version": described, "category": category, "keep": keeper[1] == rel, "keeper": keeper[1]}

    def _wanted(self, rel: str, sections: list[dict]) -> bool:
        if not self.section_for(rel, sections):
            return False
        note = self.release_note(rel, sections)
        return note is None or note["keep"]

    def _reachable(self, commit: str) -> bool:
        return subprocess.run(["git", "cat-file", "-e", f"{commit}^{{commit}}"], cwd=self.checkout).returncode == 0

    def _full_scan(self, head: str, sections: list[dict], result: CollectResult) -> CollectResult:
        paths = []
        files = _git(["ls-files"], cwd=self.checkout).splitlines()
        for rel in files:
            if self._wanted(rel, sections):
                paths.append(rel)
        result.present_ids = {self.doc_id(p) for p in paths}
        result.removed_ids = set()
        result.note = f"full scan at {head[:8]}"
        self._read_files(paths, sections, result)
        # Pages skipped as navigation-only are not "present": they were never stored.
        result.present_ids = {d.doc_id for d in result.documents} | {
            self.doc_id(p) for p in paths if any(p in e for e in result.errors)
        }
        return result

    def _read_files(self, paths: list[str], sections: list[dict], result: CollectResult) -> None:
        flavor = self.opt("flavor", "")
        base_url = self.opt("base_url", "")
        lifecycles = {}
        if self.opt("versions_file"):
            lifecycles = hugo.lifecycles_from_versions_file(self.checkout / self.opt("versions_file"))
        dates = self.last_modified_dates(paths)
        for rel in paths:
            section = self.section_for(rel, sections)
            if section is None:
                continue
            path = self.checkout / rel
            if not path.is_file():
                continue
            try:
                raw = path.read_text(encoding="utf-8", errors="replace")
                meta, body = split_front_matter(raw)
                version = section["version"]
                if flavor == "hugo":
                    body = hugo.clean(body, self.checkout, version)
                    url = hugo.url_for(rel, base_url)
                else:
                    body = tidy_markdown(body)
                    url = base_url + rel if base_url else ""
                title = str(meta.get("title") or first_heading(body) or Path(rel).stem)
                if meta.get("description"):
                    body = f"{str(meta['description']).strip()}\n\n{body}"
                if len(body.strip()) < 40:
                    # Navigation-only page: not worth loading (and drop it if it used to have content).
                    result.removed_ids.add(self.doc_id(rel))
                    continue
                category = section["category"]
                note = self.release_note(rel, sections)
                if note:
                    # Tagged with the version the page describes, not the folder it sits in.
                    version, category = note["version"], note["category"]
                info = lifecycles.get(version, {})
                lifecycle = section.get("lifecycle") or info.get("lifecycle", "released")
                if note and not info and lifecycles and all(_vkey(version) < _vkey(v) for v in lifecycles):
                    lifecycle = "deprecated"  # older than every version the docs still cover
                    info = {"label": "end of life"}
                extra = {}
                if info.get("alias") == "stable":
                    extra["Release status"] = f"current stable release ({info.get('release')})"
                elif info.get("alias") == "devel":
                    extra["Release status"] = "in development, not released yet"
                elif info.get("label"):
                    extra["Release status"] = info["label"]
                inner = rel[len(section["path"]) + 1 :] if section["path"] else rel
                result.documents.append(
                    Document(
                        doc_id=self.doc_id(rel),
                        source=self.source.name,
                        title=title,
                        body=body,
                        category=category,
                        url=url,
                        product=section["product"],
                        version=version,
                        lifecycle=lifecycle,
                        last_modified=dates.get(rel, ""),
                        section=str(Path(inner).parent) if "/" in inner else "",
                        internal=self.source.internal,
                        extra=extra,
                    )
                )
            except Exception as exc:  # one bad file must not stop the sync
                result.errors.append(f"{rel}: {exc}")
