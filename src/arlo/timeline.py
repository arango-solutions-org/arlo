"""
The feature timeline (Part 1.2): for each AQL function, API, startup option,
metric or feature, when it was introduced, deprecated or removed, and what
replaced it. Stored as a graph in the Arlo database on CDP:

    arlo_features --arlo_feature_events {event: introduced|deprecated|removed|changed}--> arlo_versions
    arlo_features --arlo_feature_links {type: replaced_by}--> arlo_features
    arlo_feature_groups --arlo_feature_group_members--> arlo_features      (groups.py)

Features and versions carry a product: "arangodb" or "cdp" (the data platform).

Inputs:
  reference data   the docs repository's data files: every startup option and
                   metric with `introducedIn` / `deprecatedIn`, per version; an
                   option missing from the next version's reference is recorded
                   as removed there
  release notes    an LLM reads each release-notes page (What's new, Incompatible
                   changes, API changes, Deprecated and removed features; for CDP
                   its release notes and API changes, one version section at a
                   time) and lists the named things it adds, deprecates, removes or changes
  release dates    releases.py: CHANGELOG headers (ArangoDB), release-notes headings (CDP)
  capabilities     groups.py: an LLM puts every feature without a group into one

Release-notes pages are only re-read when their text changes (title and body:
not the date, the header facts or tooling noise, see documents.change_key).
"""
from __future__ import annotations

import json
import re
from collections.abc import Callable
from pathlib import Path

from .corpus import Corpus
from .documents import change_key, now_iso, version_key
from .releases import release_name, version_document
from .registry import load_registry
from .settings import Settings, get_settings
from .store import get_db, key_for

Log = Callable[[str], None]

KINDS = [
    "aql_function", "aql_keyword", "aql_feature", "http_api", "startup_option", "metric", "index_type",
    "driver", "tool", "deployment_mode", "storage_engine", "platform_service", "feature", "other",
]
EVENTS = ["introduced", "deprecated", "removed", "changed"]
KIND_LABELS = {
    "aql_function": "AQL function", "aql_keyword": "AQL keyword", "aql_feature": "AQL feature",
    "http_api": "HTTP API", "startup_option": "startup option", "metric": "metric", "index_type": "index type",
    "driver": "driver", "tool": "tool", "deployment_mode": "deployment mode", "storage_engine": "storage engine",
    "platform_service": "platform service", "feature": "feature", "other": "",
}

RELEASE_NOTES_RE = re.compile(r"^git:(?P<repo>[^:]+):site/content/arangodb/(?P<folder>[^/]+)/release-notes/(?P<rest>.+)$")
# The data platform's release notes: one page per topic, one "## v4.3.0 (November 2026)" section per release.
CDP_RELEASE_NOTES_RE = re.compile(r"^git:[^:]+:site/content/contextual-data-platform/release-notes/(?!service-versions)[^/]+\.md$")
CDP_SECTION_RE = re.compile(r"^##\s+v?(\d[^(\n]*?)\s*(?:\([^)]*\))?\s*$", re.M)

PROMPT = """You extract a version timeline from ArangoDB release notes.

The page below is from the release notes for ArangoDB {page_version}. List every concrete, named thing it says was
introduced (added), deprecated, removed, or changed in a way that breaks or alters existing usage. Examples: an AQL
function, an AQL keyword or operation, an HTTP API endpoint, a startup option, a metric, an index type, a tool
(arangodump, arangosh ...), a deployment mode, a storage engine, a driver, or a named feature.

Return JSON: {{"events": [{{
  "name": "exact name as written, e.g. FULLTEXT(), --query.max-runtime, POST /_api/cursor, SmartGraphs",
  "kind": one of {kinds},
  "event": one of ["introduced", "deprecated", "removed", "changed"],
  "version": "the version it happened in, e.g. \\"3.12\\" or \\"3.12.4\\"; default {page_version}",
  "replaced_by": "what to use instead, if the text says so, else \\"\\"",
  "note": "one short sentence with the essential detail"
}}]}}

Rules: only things the text states; no generic improvements ("better performance"); one entry per thing and event;
keep names exactly as in the text (functions with parentheses). If nothing qualifies, return {{"events": []}}.

PAGE TITLE: {title}
PAGE:
{text}"""

CDP_PROMPT = """You extract a version timeline from the release notes of the Arango Contextual Data Platform (CDP).

The text below is the section of the release notes for CDP {page_version}. List every concrete, named thing it says was
introduced (added), deprecated, removed, or changed in a way that alters existing usage. Examples: a platform service
(AutoGraph, AutoRAG, Importer, Retriever, AQLizer ...), a capability of the platform (role-based access control,
deep search, incremental graph updates ...), an HTTP API endpoint, a web interface feature, a deployment option.

Return JSON: {{"events": [{{
  "name": "exact name as written, e.g. AutoRAG, Role-based access control (RBAC), POST /v1/graphrag-query",
  "kind": one of {kinds},
  "event": one of ["introduced", "deprecated", "removed", "changed"],
  "version": "{page_version}",
  "replaced_by": "what to use instead, if the text says so, else \\"\\"",
  "note": "one short sentence with the essential detail"
}}]}}

Rules: only things the text states; no generic improvements ("better performance", "bug fixes"); one entry per thing
and event; keep names exactly as in the text. If nothing qualifies, return {{"events": []}}.

PAGE TITLE: {title}
SECTION:
{text}"""


# ---------------------------------------------------------------------------- writing
class TimelineWriter:
    """
    Buffers timeline writes and sends them in batches: one request per fact is far too
    slow (and fragile) against a remote server. Keys are deterministic, so re-runs are
    idempotent. Call flush() at the end; forget_source() flushes first.
    """

    BATCH = 500

    def __init__(self, db):
        self.db = db
        self.features = db.collection("arlo_features")
        self.versions = db.collection("arlo_versions")
        self.events = db.collection("arlo_feature_events")
        self.links = db.collection("arlo_feature_links")
        # collection -> overwrite mode -> {key: document}
        self._pending: dict[str, tuple[str, dict[str, dict]]] = {}
        self._seen: set[str] = set()  # features and versions already queued or written

    def _queue(self, collection, document: dict, mode: str) -> None:
        name = collection.name
        if name not in self._pending:
            self._pending[name] = (mode, {})
        self._pending[name][1][document["_key"]] = document
        if sum(len(docs) for _m, docs in self._pending.values()) >= self.BATCH:
            self.flush()

    def flush(self) -> None:
        from .loader import _retry

        # vertices before edges
        order = ["arlo_features", "arlo_versions", "arlo_feature_groups", "arlo_feature_events", "arlo_feature_links",
                 "arlo_feature_group_members"]
        for name in sorted(self._pending, key=lambda n: order.index(n) if n in order else 99):
            mode, docs = self._pending[name]
            batch = list(docs.values())
            for i in range(0, len(batch), self.BATCH):
                _retry(self.db.collection(name).insert_many, batch[i : i + self.BATCH], overwrite_mode=mode, log=lambda _m: None)
        self._pending.clear()

    def feature(self, name: str, kind: str, product: str = "arangodb") -> str:
        name = name.strip().strip("`")
        kind = kind if kind in KINDS else "other"
        # ArangoDB keys stay as they were; CDP features get their own (an "AQLizer" of each product).
        key = key_for(f"{kind}:{name.lower()}" if product == "arangodb" else f"{product}:{kind}:{name.lower()}")
        if "f" + key not in self._seen:
            self._seen.add("f" + key)
            self._queue(self.features, {"_key": key, "name": name, "name_lower": _normalise(name), "kind": kind,
                                        "product": product}, "ignore")
        return f"arlo_features/{key}"

    def version(self, version: str, product: str = "arangodb") -> str:
        # Keeps "-": 3.12.10-1 is a hotfix of 3.12.10. CDP versions are keyed cdp-4.3.0.
        # Facts go to a release ("3.12" -> 3.12.0); a line node stands for all its releases.
        doc = version_document(release_name(str(version)), product)
        if "v" + doc["_key"] not in self._seen:
            self._seen.add("v" + doc["_key"])
            self._queue(self.versions, doc, "ignore")
        return f"arlo_versions/{doc['_key']}"

    def event(self, name, kind, event, version, origin, source_doc="", source_url="", note="", replaced_by="",
              product: str = "arangodb") -> None:
        if event not in EVENTS or not name or not version:
            return
        feature_id = self.feature(name, kind, product)
        version_id = self.version(version, product)
        key = key_for(f"{feature_id}|{event}|{version_id}|{origin}|{source_doc}")
        self._queue(
            self.events,
            {
                "_key": key,
                "_from": feature_id,
                "_to": version_id,
                "event": event,
                "origin": origin,
                "source_doc": source_doc,
                "source_url": source_url,
                "note": note[:400],
                "replaced_by": replaced_by,
                "at": now_iso(),
            },
            "replace",
        )
        if replaced_by:
            other = self.feature(replaced_by, kind, product)
            self._queue(
                self.links,
                {"_key": key_for(f"{feature_id}>{other}"), "_from": feature_id, "_to": other, "type": "replaced_by",
                 "version": version, "source_url": source_url},
                "replace",
            )

    def forget_source(self, source_doc: str) -> None:
        self.flush()
        self.db.aql.execute(
            "FOR e IN arlo_feature_events FILTER e.source_doc == @s REMOVE e IN arlo_feature_events",
            bind_vars={"s": source_doc},
        )


def _normalise(name: str) -> str:
    name = name.strip().strip("`").lower()
    name = re.sub(r"\(\s*\)$", "", name)  # FULLTEXT() -> fulltext
    return name.lstrip("-")  # --query.foo -> query.foo


# ---------------------------------------------------------------------------- reference data
def update_from_reference_data(db, checkout: Path, log: Log) -> int:
    """Startup options and metrics, from site/data/<version>/ in the docs repo."""
    data_root = checkout / "site" / "data"
    if not data_root.is_dir():
        return 0
    writer = TimelineWriter(db)
    count = 0
    folders = sorted([p for p in data_root.iterdir() if p.is_dir() and re.match(r"^\d+\.(\d+|x)$", p.name)], key=lambda p: _vkey(p.name))
    previous_options: dict[str, set[str]] = {}
    for folder in folders:
        version = folder.name
        for path in sorted(folder.glob("*.json")):
            program = path.stem
            if program in ("optimizer-rules", "cache"):
                continue
            try:
                options = json.loads(path.read_text(encoding="utf-8"))
            except ValueError:
                continue
            if not isinstance(options, dict):
                continue
            names = set()
            for option, spec in options.items():
                if not isinstance(spec, dict):
                    continue
                names.add(option)
                name = f"--{option}" if program == "arangod" else f"{program} --{option}"
                for v in _as_list(spec.get("introducedIn")):
                    writer.event(name, "startup_option", "introduced", v, "reference-data", note=(spec.get("description") or "")[:200])
                    count += 1
                for v in _as_list(spec.get("deprecatedIn")):
                    writer.event(name, "startup_option", "deprecated", v, "reference-data", note=(spec.get("description") or "")[:200])
                    count += 1
            before = previous_options.get(program)
            if before:
                for option in sorted(before - names):
                    name = f"--{option}" if program == "arangod" else f"{program} --{option}"
                    writer.event(name, "startup_option", "removed", version, "reference-data",
                                 note=f"No longer listed in the {version} startup option reference of {program}.")
                    count += 1
            previous_options[program] = names
        metrics_file = folder / "allMetrics.yaml"
        if metrics_file.is_file():
            import yaml

            for metric in yaml.safe_load(metrics_file.read_text(encoding="utf-8")) or []:
                for field, event in (("introducedIn", "introduced"), ("deprecatedIn", "deprecated")):
                    for v in _as_list(metric.get(field)):
                        writer.event(metric.get("name", ""), "metric", event, v, "reference-data",
                                     note=(metric.get("help") or "").strip()[:200])
                        count += 1
    log(f"   timeline: {count} facts from reference data (startup options, metrics)")
    writer.flush()
    return count


def _as_list(value) -> list[str]:
    if not value:
        return []
    return [str(v) for v in value] if isinstance(value, list) else [str(value)]


_vkey = version_key


# ---------------------------------------------------------------------------- release notes
def release_note_documents(corpus: Corpus) -> dict[str, dict]:
    """
    One copy of each release-notes page. The git connector already keeps a single
    copy (release_notes option); should duplicates exist anyway, the newest folder's wins.
    """
    best: dict[str, tuple[tuple, str]] = {}
    cdp = {doc_id: meta for doc_id, meta in corpus.documents.items() if CDP_RELEASE_NOTES_RE.match(doc_id)}
    for doc_id in corpus.documents:
        match = RELEASE_NOTES_RE.match(doc_id)
        if not match:
            continue
        rest, folder = match.group("rest"), match.group("folder")
        if rest.endswith("_index.md"):
            continue
        if rest not in best or _vkey(folder) > best[rest][0]:
            best[rest] = (_vkey(folder), doc_id)
    return {doc_id: corpus.documents[doc_id] for _, doc_id in best.values()} | cdp


def cdp_sections(text: str) -> list[tuple[str, str]]:
    """[(version, section text)] of a CDP release-notes page, one per "## v4.3.0 (...)" heading."""
    heads = list(CDP_SECTION_RE.finditer(text))
    return [
        (re.sub(r"\s+", "-", m.group(1).strip()), text[m.start() : heads[i + 1].start() if i + 1 < len(heads) else len(text)])
        for i, m in enumerate(heads)
    ]


def move_line_events(db, log: Log) -> int:
    """
    Facts recorded against a release line ("removed in 3.12") belong to its first release
    (3.12.0), as the writer records them now. Moves the ones stored before that; a no-op after.
    """
    rows = list(db.aql.execute(
        """
        FOR v IN arlo_versions FILTER v.name == v.line AND REGEX_TEST(v.name, "^[0-9]+[.][0-9]+$")
          FOR f, e IN 1 INBOUND v arlo_feature_events RETURN {e, name: v.name, product: v.product}
        """))
    if not rows:
        return 0
    writer = TimelineWriter(db)
    for row in rows:
        e = row["e"]
        version_id = writer.version(release_name(row["name"]), row["product"] or "arangodb")
        key = key_for(f"{e['_from']}|{e['event']}|{version_id}|{e.get('origin', '')}|{e.get('source_doc', '')}")
        moved = {k: v for k, v in e.items() if k not in ("_id", "_rev")} | {"_key": key, "_to": version_id}
        writer._queue(writer.events, moved, "replace")
    writer.flush()
    old = [r["e"]["_key"] for r in rows]
    for i in range(0, len(old), 500):
        db.collection("arlo_feature_events").delete_many([{"_key": k} for k in old[i : i + 500]])
    log(f"   timeline: moved {len(rows)} facts from release lines (3.12) to their first release (3.12.0)")
    return len(rows)


def page_version(doc_id: str) -> str:
    match = re.search(r"/release-notes/version-(\d+\.(?:\d+|x))/", doc_id)
    return match.group(1) if match else ""


def extract_events(client, model: str, title: str, text: str, version: str, prompt: str = PROMPT) -> list[dict]:
    events = []
    for part in _split(text, 24000):
        response = client.chat.completions.create(
            model=model,
            response_format={"type": "json_object"},
            messages=[
                {"role": "system", "content": "You return only JSON."},
                {"role": "user", "content": prompt.format(page_version=version or "the version in the title",
                                                          kinds=json.dumps(KINDS), title=title, text=part)},
            ],
        )
        try:
            data = json.loads(response.choices[0].message.content or "{}")
        except ValueError:
            continue
        events.extend(e for e in data.get("events", []) if isinstance(e, dict))
    return events


def _split(text: str, size: int) -> list[str]:
    if len(text) <= size:
        return [text]
    parts, current = [], ""
    for block in re.split(r"\n(?=## )", text):
        if len(current) + len(block) > size and current:
            parts.append(current)
            current = ""
        current += block + "\n"
        while len(current) > size:
            parts.append(current[:size])
            current = current[size:]
    if current.strip():
        parts.append(current)
    return parts


def page_key(corpus: Corpus, doc_id: str) -> str:
    """What decides whether a release-notes page must be read again: its title and text only."""
    return change_key(corpus.read_text(doc_id), header=False)


def update_timeline(
    settings: Settings | None = None,
    changed_doc_ids: list[str] | None = None,
    full: bool = False,
    log: Log = print,
) -> dict:
    """
    Bring the timeline up to date: reference data, release notes that are new or
    changed (or all with full=True), release dates, and capability groups for
    features that have none yet.
    """
    from .groups import update_groups
    from .releases import update_versions

    settings = settings or get_settings()
    db = get_db(settings)
    corpus = Corpus(settings.corpus_dir)
    summary = {"reference_facts": 0, "pages_read": 0, "events": 0, "errors": []}

    registry = load_registry(settings.sources_file)
    for source in registry.sources:
        if source.type == "git" and source.options.get("flavor") == "hugo":
            checkout = settings.cache_dir / "git" / source.name
            fresh_database = db.collection("arlo_feature_events").count() == 0
            if checkout.is_dir() and (
                full or fresh_database or changed_doc_ids is None or any(".md" in d for d in changed_doc_ids or [])
            ):
                summary["reference_facts"] += update_from_reference_data(db, checkout, log)
    # Features from before products were recorded are ArangoDB's.
    db.aql.execute("FOR f IN arlo_features FILTER f.product == null UPDATE f WITH {product: 'arangodb'} IN arlo_features")
    move_line_events(db, log)

    client = None
    if settings.openai_api_key:
        from openai import OpenAI

        # A hung response must not stall the run: give up on one call after 5 minutes (twice retried).
        client = OpenAI(api_key=settings.openai_api_key, timeout=300, max_retries=2)
    _update_release_notes(db, corpus, settings, client, full, summary, log)
    try:
        summary["releases"] = update_versions(db, settings, log)
    except Exception as exc:  # release dates are an extra; never fail the timeline for them
        summary["errors"].append(f"release dates: {exc}")
        log(f"   ! release dates: {exc}")
    if client is not None:
        summary["groups"] = update_groups(db, client, settings.timeline_model, log)
    return summary


def _update_release_notes(db, corpus: Corpus, settings: Settings, client, full: bool, summary: dict, log: Log) -> None:
    pages = release_note_documents(corpus)
    read = list(db.aql.execute("FOR d IN arlo_categories FILTER d.kind == 'timeline_page' RETURN d"))
    done = {r["_key"]: r for r in read}
    # Pages that are gone (deleted, or a duplicate copy no longer collected): drop their facts.
    gone = [r for r in read if r.get("doc_id") not in pages]
    if gone:
        writer = TimelineWriter(db)
        for r in gone:
            writer.forget_source(r["doc_id"])
            db.collection("arlo_categories").delete(r["_key"], ignore_missing=True)
        summary["pages_dropped"] = len(gone)
        log(f"   timeline: dropped the facts of {len(gone)} release-notes pages no longer collected")

    def unchanged(doc_id: str, meta: dict) -> bool:
        record = done.get("tl_" + key_for(doc_id))
        if not record:
            return False
        if record.get("page_key"):
            return record["page_key"] == page_key(corpus, doc_id)
        return record.get("hash") == meta["hash"]  # read before page keys were recorded

    todo = {doc_id: meta for doc_id, meta in pages.items() if full or not unchanged(doc_id, meta)}
    if not todo:
        log("   timeline: release notes unchanged")
        return
    if client is None:
        log("   timeline: OPENAI_API_KEY missing, skipping release notes")
        summary["errors"].append("OPENAI_API_KEY missing")
        return

    writer = TimelineWriter(db)
    log(f"   timeline: reading {len(todo)} release-notes pages with {settings.timeline_model} ...")
    for i, (doc_id, meta) in enumerate(sorted(todo.items()), 1):
        product = "cdp" if CDP_RELEASE_NOTES_RE.match(doc_id) else "arangodb"
        try:
            text = corpus.read_text(doc_id)
            if product == "cdp":
                # One call per release section, so every fact gets the right version.
                found = []
                for version, section in cdp_sections(text):
                    for e in extract_events(client, settings.timeline_model, meta.get("title", ""), section, version, CDP_PROMPT):
                        found.append(e | {"version": version})
            else:
                version = page_version(doc_id)
                found = [e | {"version": e.get("version") or version}
                         for e in extract_events(client, settings.timeline_model, meta.get("title", ""), text, version)]
        except Exception as exc:
            summary["errors"].append(f"{doc_id}: {exc}")
            log(f"   ! {meta.get('title')}: {exc}")
            continue
        writer.forget_source(doc_id)
        for e in found:
            writer.event(
                str(e.get("name", ""))[:200], str(e.get("kind", "other")), str(e.get("event", "")),
                str(e.get("version") or ""), "release-notes", source_doc=doc_id, source_url=meta.get("url", ""),
                note=str(e.get("note", "")), replaced_by=str(e.get("replaced_by", ""))[:200], product=product,
            )
        writer.flush()  # this page's events are stored before the page is marked as read
        summary["events"] += len(found)
        summary["pages_read"] += 1
        db.collection("arlo_categories").insert(
            {"_key": "tl_" + key_for(doc_id), "kind": "timeline_page", "doc_id": doc_id, "hash": meta["hash"],
             "page_key": page_key(corpus, doc_id), "at": now_iso()},
            overwrite_mode="replace",
        )
        log(f"   . {i}/{len(todo)} {meta.get('title', doc_id)}: {len(found)} facts ({summary['events']} so far)")


# ---------------------------------------------------------------------------- reading
TERM_PATTERNS = [
    re.compile(r"\b([A-Z][A-Z0-9_]{2,})\s*\("),  # AQL functions: FULLTEXT(
    re.compile(r"\b([A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+)\b"),  # DATE_ISO8601, GEO_DISTANCE
    re.compile(r"(--[a-z0-9][a-z0-9.\-]+)"),  # --query.max-runtime
    re.compile(r"\b([a-z0-9-]+\.[a-z0-9-]+(?:\.[a-z0-9-]+)*)\b"),  # query.max-runtime
    re.compile(r"(/_(?:api|admin|open)/[A-Za-z0-9_/{}\-]+)"),  # /_api/cursor
    re.compile(r"\b(arangodb_[a-z0-9_]+)\b"),  # metrics
    re.compile(r"`([^`]{2,60})`"),  # anything in backticks
    re.compile(r'"([^"]{2,60})"'),  # anything quoted
]
STOP = {"the", "and", "for", "with", "what", "when", "which", "how", "does", "still", "work", "use", "used", "can", "this", "that",
        "there", "aql", "arangodb", "api", "http", "version", "supported", "support", "available"}


def candidate_terms(question: str) -> tuple[list[str], list[str]]:
    """
    (strong, weak) terms. Strong ones have the syntax of a name (FULLTEXT(), --a.b, /_api/x,
    a metric, something quoted); weak ones are plain words, matched only against
    features, engines, index types, deployment modes and tools.
    """
    strong: list[str] = []
    for pattern in TERM_PATTERNS:
        strong.extend(m.group(1) for m in pattern.finditer(question))
    strong_n = []
    for t in strong:
        n = _normalise(t)
        if n and n not in STOP and n not in strong_n and not re.fullmatch(r"\d+(\.\d+)*", n):
            strong_n.append(n)
    covered = " ".join(strong_n)
    weak_n = []
    for w in re.findall(r"\b[A-Za-z][A-Za-z0-9_]{3,}\b", question):
        n = w.lower()
        if n not in STOP and n not in strong_n and n not in weak_n and n not in covered:
            weak_n.append(n)
    return strong_n[:30], weak_n[:20]


WEAK_KINDS = ["feature", "storage_engine", "index_type", "deployment_mode", "tool", "driver", "aql_keyword", "platform_service"]


def timeline_facts(db, question: str, limit: int = 25, product_names: dict[str, str] | None = None) -> list[str]:
    strong, weak = candidate_terms(question)
    if not (strong or weak) or not db.has_collection("arlo_features"):
        return []
    rows = db.aql.execute(
        """
        FOR f IN arlo_features
          FILTER f.name_lower IN @strong
              OR (f.kind IN @weak_kinds AND (
                    f.name_lower IN @weak
                    OR (LENGTH(f.name_lower) >= 6 AND CONTAINS(@question, f.name_lower))
                    OR LENGTH(FOR w IN @weak FILTER STARTS_WITH(f.name_lower, CONCAT(w, " ")) LIMIT 1 RETURN 1) > 0))
          LET events = (
            FOR v, e IN 1 OUTBOUND f arlo_feature_events
              SORT v.order, v.name
              RETURN {event: e.event, version: v.name, note: e.note, replaced_by: e.replaced_by,
                      origin: e.origin, url: e.source_url}
          )
          LET replaced = (FOR o, l IN 1 OUTBOUND f arlo_feature_links RETURN DISTINCT o.name)
          FILTER LENGTH(events) > 0
          SORT f.name_lower IN @strong DESC
          LIMIT @limit
          RETURN {name: f.name, kind: f.kind, product: f.product, events, replaced}
        """,
        bind_vars={"strong": strong, "weak": weak, "weak_kinds": WEAK_KINDS, "limit": limit, "question": question.lower()},
    )
    facts = []
    for row in rows:
        label = KIND_LABELS.get(row["kind"], "")
        # Versions with their product ("CDP 4.0.0"), so another product's version is not read as the main one's.
        prefix = f"{(product_names or {}).get(row.get('product') or '', '')} ".lstrip()
        parts = []
        seen = set()
        for e in sorted(row["events"], key=lambda e: (_vkey(e["version"]), EVENTS.index(e["event"]) if e["event"] in EVENTS else 9)):
            key = (e["event"], e["version"])
            if key in seen:
                continue
            seen.add(key)
            text = f"{e['event']} in {prefix}{e['version']}"
            if e.get("replaced_by"):
                text += f" (use {e['replaced_by']} instead)"
            if e.get("note") and e["origin"] == "release-notes":
                text += f": {e['note']}"
            parts.append(text)
        if row["replaced"] and not any("use " in p for p in parts):
            parts.append(f"replaced by {', '.join(row['replaced'])}")
        facts.append(f"{label + ' ' if label else ''}`{row['name']}`: " + "; ".join(parts[:8]))
    return facts


def feature_history(db, name: str) -> list[dict]:
    """Every timeline entry for features whose name matches (exactly, or containing the text)."""
    n = _normalise(name)
    return list(
        db.aql.execute(
            """
            FOR f IN arlo_features
              FILTER f.name_lower == @n OR CONTAINS(f.name_lower, @n)
              SORT f.name_lower == @n DESC, LENGTH(f.name)
              LIMIT 20
              LET events = (
                FOR v, e IN 1 OUTBOUND f arlo_feature_events
                  SORT v.order, v.name
                  RETURN {event: e.event, version: v.name, note: e.note, replaced_by: e.replaced_by,
                          origin: e.origin, source_url: e.source_url}
              )
              RETURN {name: f.name, kind: f.kind, events}
            """,
            bind_vars={"n": n},
        )
    )
