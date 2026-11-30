"""
Releases: every version node in arlo_versions gets its product, release line, a
sortable number and its release date, so questions such as "what was the current
version in July 2024?" or "what changed between 3.11 and 3.12?" can be answered
with exact queries.

    arlo_versions {_key: "3.12.14" | "3.12" | "cdp-4.3.0", name: "3.12.14", product: "arangodb" | "cdp",
                   line: "3.12", order: 3012014000, release_date: "2026-11-19" | "2026-11",
                   release_date_precision: "day" | "month", prerelease: bool}

Sources (both refreshed on every timeline update, no LLM involved):
  ArangoDB  the CHANGELOG of each release branch of arangodb/arangodb, whose version
            headers carry the release date: "3.12.14 (2026-11-19)", "v3.11.14.1 (2025-07-13)".
            Branches: devel, every release line (3.12) and every hotfix branch (3.11.14).
            Those of maintained lines (versions.yaml, not deprecated) are fetched on every
            run; the others no longer change and are fetched once, then read from the cache.
  CDP       the headings of the data platform's release notes: "## v4.3.0 (November 2026)".
"""
from __future__ import annotations

import re
import subprocess
import urllib.request
from collections.abc import Callable
from datetime import date

from .documents import version_order
from .settings import Settings

Log = Callable[[str], None]

CHANGELOG_URL = "https://raw.githubusercontent.com/{repo}/{branch}/CHANGELOG"
CHANGELOG_HEADER_RE = re.compile(r"^v?(\d+\.\d+\.\d+(?:[.-][0-9A-Za-z.-]+)?) \((\d{4}-\d\d-\d\d)\)\s*$", re.M)
CDP_HEADING_RE = re.compile(r"^##\s+v?(\d[^(\n]*?)\s*(?:\(([^)]*)\))?\s*$", re.M)
PRERELEASE_RE = re.compile(r"alpha|beta|rc|devel|preview|pre-?release", re.I)
MONTHS = {m: i for i, m in enumerate(
    ["january", "february", "march", "april", "may", "june", "july", "august", "september", "october", "november", "december"], 1)}

CDP_PREFIX = "cdp-"


# ---------------------------------------------------------------------------- names
def arangodb_name(version: str) -> str:
    """The name the docs and the timeline use: "v3.11.14.1" -> "3.11.14-1"."""
    version = version.strip().lstrip("vV")
    match = re.fullmatch(r"(\d+\.\d+\.\d+)\.(\d+)", version)
    return f"{match.group(1)}-{match.group(2)}" if match else version


def cdp_name(heading: str) -> str:
    """ "v4.3.0" -> "4.3.0"; "v4.2.0-beta" -> "4.2.0-beta"; "v3.0.0 pre-release 2" -> "3.0.0-pre-release-2"."""
    return re.sub(r"\s+", "-", heading.strip().lstrip("vV"))


def version_key_for(name: str, product: str) -> str:
    key = re.sub(r"[^0-9A-Za-z.-]", "", name) or "unknown"
    return CDP_PREFIX + key if product == "cdp" else key


def line_of(name: str) -> str:
    return ".".join(name.split("-")[0].split(".")[:2])


def release_name(name: str) -> str:
    """
    The release a fact belongs to. "3.12" in a release note means its first release, 3.12.0:
    a line name ("3.12") stands only for the body of all its releases, never for one of them.
    Unreleased lines ("4.x") stay as they are.
    """
    name = name.strip().lstrip("vV")
    return f"{name}.0" if re.fullmatch(r"\d+\.\d+", name) else name


def version_document(name: str, product: str) -> dict:
    """The fields every version node has (release dates are added separately)."""
    return {
        "_key": version_key_for(name, product),
        "name": name,
        "product": product,
        "line": line_of(name),
        "order": version_order(name),
        "prerelease": bool(PRERELEASE_RE.search(name)),
    }


# ---------------------------------------------------------------------------- parsing
def parse_changelog(text: str) -> dict[str, str]:
    """{version name: "YYYY-MM-DD"} for every dated release in an ArangoDB CHANGELOG."""
    dates: dict[str, str] = {}
    for version, day in CHANGELOG_HEADER_RE.findall(text):
        dates.setdefault(arangodb_name(version), day)
    return dates


def parse_cdp_release_notes(text: str) -> dict[str, str]:
    """{version name: "YYYY-MM"} from the data platform's release-notes headings."""
    releases: dict[str, str] = {}
    for heading, when in CDP_HEADING_RE.findall(text):
        month = next((n for m, n in MONTHS.items() if m in when.lower()), None)
        year = re.search(r"\b(20\d\d)\b", when)
        releases.setdefault(cdp_name(heading), f"{year.group(1)}-{month:02d}" if month and year else "")
    return releases


# ---------------------------------------------------------------------------- sources
def changelog_cache(settings: Settings, repo: str, branch: str):
    return settings.cache_dir / "changelog" / f"{repo.replace('/', '_')}_{branch}.txt"


def fetch_changelog(settings: Settings, repo: str, branch: str, log: Log, refresh: bool = True) -> str:
    """The CHANGELOG of one branch; the cached copy when not refreshing or GitHub cannot be reached."""
    cache = changelog_cache(settings, repo, branch)
    if not refresh and cache.is_file():
        return cache.read_text(encoding="utf-8")
    request = urllib.request.Request(CHANGELOG_URL.format(repo=repo, branch=branch), headers={"User-Agent": "arlo"})
    if settings.github_token:
        request.add_header("Authorization", f"Bearer {settings.github_token}")
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            text = response.read().decode("utf-8", errors="replace")
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_text(text, encoding="utf-8")
        return text
    except Exception as exc:  # no network, unknown branch: fall back to the last copy
        if cache.is_file():
            return cache.read_text(encoding="utf-8")
        if not refresh and "404" in str(exc):
            cache.parent.mkdir(parents=True, exist_ok=True)
            cache.write_text("", encoding="utf-8")  # a history branch without a CHANGELOG: do not ask again
            return ""
        log(f"   ! release dates: CHANGELOG of {repo}@{branch} unavailable ({exc})")
        return ""


def changelog_branches(repo: str, lifecycles: dict[str, dict], log: Log) -> dict[str, bool]:
    """
    {branch: refresh?}: devel, release lines (3.12) and hotfix branches (3.11.14) of the repo.
    Refresh only those of maintained lines; the rest are history.
    """
    maintained = {n for n, i in lifecycles.items() if re.fullmatch(r"\d+\.\d+", n) and i["lifecycle"] != "deprecated"}
    branches = {"devel": True} | {n: True for n in maintained}
    try:
        heads = subprocess.run(["git", "ls-remote", "--heads", f"https://github.com/{repo}.git"],
                               capture_output=True, text=True, timeout=120, check=True).stdout
    except Exception as exc:
        log(f"   ! release dates: cannot list the branches of {repo} ({exc}); using the maintained lines only")
        return branches
    for line in heads.splitlines():
        name = line.rpartition("refs/heads/")[2]
        if re.fullmatch(r"\d+\.\d+(\.\d+)?", name) and name not in branches:
            branches[name] = line_of(name) in maintained
    return branches


def plausible(name: str, day: str, dates: dict[str, str]) -> bool:
    """A hotfix is not older than its release (the 3.11.14 branch dates 3.11.14.3 to 2022)."""
    base = name.split("-")[0]
    return base == name or base not in dates or day >= dates[base]


# ---------------------------------------------------------------------------- update
def update_versions(db, settings: Settings, log: Log) -> dict:
    """Create or complete every version node: product, line, order, release date."""
    from .connectors import hugo
    from .registry import load_registry

    registry = load_registry(settings.sources_file)
    arangodb_dates: dict[str, str] = {}
    cdp_dates: dict[str, str] = {}
    for source in registry.sources:
        if source.type != "git" or source.options.get("flavor") != "hugo":
            continue
        checkout = settings.cache_dir / "git" / source.name
        repo = source.options.get("changelog_repo")
        if repo and source.options.get("versions_file"):
            lifecycles = hugo.lifecycles_from_versions_file(checkout / source.options["versions_file"])
            # Dates already recorded: history branches of those lines need no download
            # (an ephemeral container has no CHANGELOG cache).
            known = {r["name"]: r for r in db.aql.execute(
                "FOR v IN arlo_versions FILTER v.product == 'arangodb' AND v.release_date_precision == 'day' "
                "RETURN KEEP(v, 'name', 'line', 'release_date')")}
            dated_lines = {r["line"] for r in known.values()}
            for branch, refresh in changelog_branches(repo, lifecycles, log).items():
                if not refresh and line_of(branch) in dated_lines and not changelog_cache(settings, repo, branch).is_file():
                    continue
                for name, day in parse_changelog(fetch_changelog(settings, repo, branch, log, refresh)).items():
                    arangodb_dates.setdefault(name, day)
            for name, r in known.items():
                arangodb_dates.setdefault(name, r["release_date"])
            arangodb_dates = {n: d for n, d in arangodb_dates.items() if plausible(n, d, arangodb_dates)}
        notes = (source.options.get("versions_page") or {}).get("cdp_release_notes")
        if notes and (checkout / notes).is_file():
            cdp_dates.update(parse_cdp_release_notes((checkout / notes).read_text(encoding="utf-8")))

    documents: dict[str, dict] = {}
    # Every dated release, even those no release note mentions: "the current version in July 2024".
    for name, day in arangodb_dates.items():
        doc = version_document(name, "arangodb")
        if not doc["prerelease"]:
            documents[doc["_key"]] = doc | {"release_date": day, "release_date_precision": "day"}
    for name, month in cdp_dates.items():
        doc = version_document(name, "cdp")
        documents[doc["_key"]] = doc | ({"release_date": month, "release_date_precision": "month"} if month else {})
    # Version nodes the timeline created (release lines such as 3.12, 4.x; hotfixes): complete them.
    for row in db.aql.execute("FOR v IN arlo_versions RETURN KEEP(v, '_key', 'name', 'product')"):
        if row["_key"] in documents:
            continue
        product = row.get("product") or ("cdp" if row["_key"].startswith(CDP_PREFIX) else "arangodb")
        doc = version_document(row["name"], product) | {"_key": row["_key"]}
        dates = cdp_dates if product == "cdp" else arangodb_dates
        # A release line dates from its first release: 3.12 -> 3.12.0.
        day = dates.get(row["name"]) or (dates.get(f"{row['name']}.0") if re.fullmatch(r"\d+\.\d+", row["name"]) else None)
        if day:
            doc |= {"release_date": day, "release_date_precision": "day" if len(day) == 10 else "month"}
        documents[row["_key"]] = doc
    batch = list(documents.values())
    for i in range(0, len(batch), 500):
        db.collection("arlo_versions").insert_many(batch[i : i + 500], overwrite_mode="update")
    dated = sum(1 for d in batch if d.get("release_date"))
    log(f"   releases: {len(batch)} versions, {dated} with a release date "
        f"({len(arangodb_dates)} ArangoDB releases from CHANGELOGs, {len(cdp_dates)} CDP releases)")
    return {"versions": len(batch), "dated": dated}


# ---------------------------------------------------------------------------- reading
def releases_as_of(db, day: str) -> list[dict]:
    """Per product and release line, the newest final release published on or before `day` (YYYY-MM-DD)."""
    month = day[:7]
    return list(
        db.aql.execute(
            """
            FOR v IN arlo_versions
              FILTER v.release_date != null AND !v.prerelease AND v.name != v.line
              FILTER (v.release_date_precision == "month" AND v.release_date <= @month)
                  OR (v.release_date_precision != "month" AND v.release_date <= @day)
              COLLECT product = v.product, line = v.line INTO found = v
              LET newest = LAST(SORTED_UNIQUE(found[*].order))
              LET release = FIRST(FOR f IN found FILTER f.order == newest RETURN f)
              SORT product, release.order DESC
              RETURN {product, line, name: release.name, release_date: release.release_date}
            """,
            bind_vars={"day": day, "month": month},
        )
    )


def release_dates(db, names: list[str], product: str = "arangodb") -> dict[str, str]:
    keys = [version_key_for(n, product) for n in names]
    return {
        r["name"]: r["release_date"]
        for r in db.aql.execute(
            "FOR v IN arlo_versions FILTER v._key IN @keys AND v.release_date != null RETURN KEEP(v, 'name', 'release_date')",
            bind_vars={"keys": keys},
        )
    }


def end_of_period(year: int, month: int | None) -> str:
    if month is None:
        return f"{year}-12-31"
    following = date(year + (month == 12), 1 if month == 12 else month + 1, 1)
    return date.fromordinal(following.toordinal() - 1).isoformat()
