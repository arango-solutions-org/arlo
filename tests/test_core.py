"""Unit tests for the parts of Arlo that need no platform: run with `pytest`."""
from __future__ import annotations

from pathlib import Path

from arlo.connectors import hugo
from arlo.corpus import Corpus
from arlo.documents import Document, file_name_for, sketch, sketch_similarity
from arlo.loader import plan_load
from arlo.query import VERSION_RE
from arlo.timeline import _normalise, candidate_terms, page_version, release_note_documents


def doc(doc_id="git:o/r:a/b.md", body="Hello world " * 20, **kw) -> Document:
    fields = dict(doc_id=doc_id, source="s", title="T", body=body, category="cdp")
    fields.update(kw)
    return Document(**fields)


# ---------------------------------------------------------------------------- documents
def test_file_names_are_stable_unique_and_safe():
    a = file_name_for("git:arangodb/docs-hugo:site/content/arangodb/3.12/aql/functions/string.md")
    b = file_name_for("git:arangodb/docs-hugo:site/content/arangodb/3.11/aql/functions/string.md")
    assert a != b
    assert a == file_name_for("git:arangodb/docs-hugo:site/content/arangodb/3.12/aql/functions/string.md")
    assert a.endswith(".md") and all(c.isalnum() or c in "-." for c in a)


def test_hash_changes_with_content_and_metadata_but_not_bookkeeping():
    base = doc()
    assert base.content_hash == doc().content_hash
    assert base.content_hash != doc(body="Other text " * 20).content_hash
    assert base.content_hash != doc(version="3.12").content_hash
    assert base.content_hash == doc(extra={"_stamp": "123"}).content_hash  # "_" keys are not content


def test_header_carries_version_lifecycle_and_date():
    text = doc(version="4.x", lifecycle="planned", last_modified="2026-11-01T10:00:00Z", url="https://x/y").render()
    assert "Version: 4.x" in text and "Lifecycle: planned" in text
    assert "Last updated: 2026-11-01" in text and "Source: https://x/y" in text


# ---------------------------------------------------------------------------- hugo
def test_hugo_shortcodes_are_cleaned(tmp_path: Path):
    body = """{{< tag "ArangoDB Platform" >}}
{{< info >}}
Be careful.
{{< /info >}}

{{< endpoint "POST" "https://<EXTERNAL_ENDPOINT>:8529/autograph/{id}/v1/graph/insert" >}}

{{< tabs "x" >}}
{{< tab "Python" >}}
code
{{< /tab >}}
{{< /tabs >}}
{{< diagram src="/images/a.svg"
  alt="multi line" >}}
```aql
---
name: example
description: ''
---
RETURN 1
```
See [the guide](../guide.md) and ![img](x.png).
"""
    out = hugo.clean(body, tmp_path, "3.12")
    assert "{{" not in out
    assert "*Applies to: ArangoDB Platform*" in out
    assert "**Note:**" in out
    assert "`POST https://<EXTERNAL_ENDPOINT>:8529/autograph/{id}/v1/graph/insert`" in out
    assert "**Python:**" in out
    assert "name: example" not in out and "RETURN 1" in out
    assert "the guide" in out and "../guide.md" not in out and "x.png" not in out


def test_hugo_urls():
    assert hugo.url_for("site/content/arangodb/3.12/aql/functions/string.md", "https://docs.arango.ai/") == \
        "https://docs.arango.ai/arangodb/3.12/aql/functions/string/"
    assert hugo.url_for("site/content/amp/_index.md", "https://docs.arango.ai/") == "https://docs.arango.ai/amp/"


def test_program_options_render_versions():
    text = hugo.render_program_options("arangod", {
        "query.max-runtime": {"type": "double", "default": 0, "introducedIn": ["3.6.7"], "description": "Max runtime"},
        "hidden.one": {"hidden": True},
    })
    assert "--query.max-runtime" in text and "introduced in 3.6.7" in text and "hidden.one" not in text


# ---------------------------------------------------------------------------- versions and timeline
def test_version_detection_ignores_non_arangodb_numbers():
    found = lambda q: [f"{m[0]}.{m[1]}" for m in VERSION_RE.findall(q)]
    assert found("Does this work in 3.11?") == ["3.11"]
    assert found("ArangoDB v3.12.4 and 4.x") == ["3.12", "4.x"]
    assert found("Using GPT-5.4 with 1.5 GB of RAM") == []


def test_candidate_terms():
    strong, weak = candidate_terms("Why does FULLTEXT( ) fail? Is --query.max-runtime or GEO_DISTANCE() still there? /_api/cursor MMFiles")
    assert "fulltext" in strong and "query.max-runtime" in strong and "geo_distance" in strong and "/_api/cursor" in strong
    assert "mmfiles" in weak and "query" not in weak and "runtime" not in weak  # parts of strong terms are not repeated
    assert _normalise("FULLTEXT()") == "fulltext" and _normalise("--a.b") == "a.b"


def test_release_notes_deduplicated_to_newest_folder(tmp_path: Path):
    corpus = Corpus(tmp_path)
    for folder in ("3.12", "4.x"):
        corpus.upsert(doc(f"git:arangodb/docs-hugo:site/content/arangodb/{folder}/release-notes/version-3.10/whats-new-in-3-10.md"))
    corpus.upsert(doc("git:arangodb/docs-hugo:site/content/arangodb/3.12/aql/x.md"))
    pages = release_note_documents(corpus)
    assert list(pages) == ["git:arangodb/docs-hugo:site/content/arangodb/4.x/release-notes/version-3.10/whats-new-in-3-10.md"]
    assert page_version(next(iter(pages))) == "3.10"


# ---------------------------------------------------------------------------- near duplicates
def test_sketch_similarity():
    text = " ".join(f"word{i}" for i in range(400))
    assert sketch_similarity(sketch(text), sketch(text)) == 1.0
    edited = text.replace("word200", "changed")
    assert sketch_similarity(sketch(text), sketch(edited)) > 0.9
    other = " ".join(f"other{i}" for i in range(400))
    assert sketch_similarity(sketch(text), sketch(other)) < 0.05


# ---------------------------------------------------------------------------- corpus and load planning
def test_corpus_upsert_and_remove(tmp_path: Path):
    corpus = Corpus(tmp_path)
    assert corpus.upsert(doc()) == "added"
    assert corpus.upsert(doc()) == "unchanged"
    assert corpus.upsert(doc(body="New body " * 30)) == "changed"
    corpus.save()
    again = Corpus(tmp_path)
    assert "git:o/r:a/b.md" in again.documents
    assert again.remove("git:o/r:a/b.md") and not again.documents


def test_plan_load(tmp_path: Path):
    corpus = Corpus(tmp_path)
    for name in ("same", "changed", "new", "pending"):
        corpus.upsert(doc(f"git:o/r:{name}.md", body=f"{name} " * 30))
    meta = corpus.documents
    loaded = {
        "git:o/r:same.md": {"doc_id": "git:o/r:same.md", "category": "cdp", "status": "loaded", "hash": meta["git:o/r:same.md"]["hash"]},
        "git:o/r:changed.md": {"doc_id": "git:o/r:changed.md", "category": "cdp", "status": "loaded", "hash": "old"},
        "git:o/r:pending.md": {"doc_id": "git:o/r:pending.md", "category": "cdp", "status": "inserted", "hash": meta["git:o/r:pending.md"]["hash"]},
        "git:o/r:gone.md": {"doc_id": "git:o/r:gone.md", "category": "cdp", "status": "loaded", "hash": "x", "_key": "k"},
    }
    plans = plan_load(corpus, loaded, built={"cdp"}, categories=None, max_new=None)
    p = plans["cdp"]
    assert p.add == ["git:o/r:new.md"]
    assert p.change == ["git:o/r:changed.md"]
    assert p.pending == ["git:o/r:pending.md"]
    assert [r["doc_id"] for r in p.remove] == ["git:o/r:gone.md"]

    # Not built yet: everything is added in one build.
    plans = plan_load(corpus, {}, built=set(), categories=None, max_new=2)
    assert len(plans["cdp"].add) == 2 and not plans["cdp"].built


# ---------------------------------------------------------------------------- settings and backup
def test_arango_url_copied_from_the_browser_is_cut_to_the_server():
    from arlo.settings import normalise_arango_url as n

    assert n("https://example.arango.ai:8529/ui/login") == "https://example.arango.ai:8529"
    assert n("https://h:8529/_db/arlo/_admin/aardvark/index.html#login") == "https://h:8529"
    assert n("https://h:8529/") == "https://h:8529"
    assert n("https://h/proxy/arango") == "https://h/proxy/arango"  # a reverse-proxy prefix is kept
    assert n("https://h:8529/uix") == "https://h:8529/uix"


def test_dump_endpoint():
    from arlo.backup import endpoint_for

    assert endpoint_for("https://example.arango.ai:8529") == "ssl://example.arango.ai:8529"
    assert endpoint_for("https://127.0.0.1:8529", in_docker=True) == "ssl://host.docker.internal:8529"
    assert endpoint_for("http://localhost:8529") == "tcp://localhost:8529"


# ---------------------------------------------------------------------------- import recovery
class _Coll:
    def __init__(self, rows=None):
        self.rows = {r["_key"]: dict(r) for r in (rows or [])}

    def get(self, key):
        return self.rows.get(key)

    def update(self, doc):
        self.rows.setdefault(doc["_key"], {}).update(doc)

    def insert(self, doc, overwrite_mode=None):
        self.rows.setdefault(doc["_key"], {}).update(doc)


class _Db:
    def __init__(self, docs):
        self.cols = {"arlo_documents": _Coll(docs), "arlo_categories": _Coll()}

    def collection(self, name):
        return self.cols[name]


class _Platform:
    """Partition p7 holds file f7 and is too thin for FullGraphRAG; everything else imports."""

    def __init__(self, imported):
        self.imported, self.calls, self.overrides_seen = set(imported), [], []

    def imported_file_ids(self, db, file_ids):
        return {f for f in file_ids if f in self.imported}

    def apply_strategy(self, db, category, strategy, entity_types, overrides=None):
        self.overrides_seen.append(dict(overrides or {}))

    def orchestrate_categories(self, categories):
        self.calls.append(("category", None))
        return self._run({"f1", "f2", "f7"})

    def orchestrate_files(self, file_ids):
        self.calls.append(("files", sorted(file_ids)))
        return self._run(set(file_ids))

    def _run(self, files):
        thin = self.overrides_seen[-1].get("p7") != "VectorRAG"
        done = files - ({"f7"} if thin else set())
        self.imported |= done
        failures = [{"ragPartitionId": "p7", "strategyType": "FullGraphRAG",
                     "errorMessage": "Insufficient data quality: No relationships were extracted"}] if thin and "f7" in files else []
        return {"status": "failed" if failures else "completed", "strategySummary": {"failures": failures}}

    @staticmethod
    def strategy_failures(status):
        from arlo.cdp import Platform
        return Platform.strategy_failures(status)


def _registry():
    from arlo.registry import Category, Registry
    return Registry(path=None, sources=[], categories={"cdp": Category(name="cdp", strategy="FullGraphRAG", entity_types="docs")},
                    entity_presets={"docs": ["FEATURE"]}, raw={})


def test_import_skips_imported_documents_and_falls_back_for_thin_partitions():
    from arlo.loader import import_documents
    from arlo.store import key_for

    ids = ["d1", "d2", "d7"]
    db = _Db([{"_key": key_for(d), "doc_id": d, "file_id": "f" + d[1:], "status": "inserted"} for d in ids])
    platform = _Platform(imported={"f1", "f2"})  # a first run imported everything except the thin partition
    loaded, missing = import_documents(platform, db, _registry(), "cdp", ids, log=lambda _m: None, whole_category=True)
    assert sorted(loaded) == ids and missing == []
    # only the missing file was sent, first as FullGraphRAG, then again after the VectorRAG fallback
    assert platform.calls == [("files", ["f7"]), ("files", ["f7"])]
    assert db.collection("arlo_categories").get("cdp")["partition_overrides"] == {"p7": "VectorRAG"}
    assert all(db.collection("arlo_documents").get(key_for(d))["status"] == "loaded" for d in ids)


# ---------------------------------------------------------------------------- query routing
def test_routing_sends_embeddings_only_versions_alone_in_unified_mode():
    from types import SimpleNamespace

    from arlo.query import QueryService, VersionChoice

    svc = QueryService.__new__(QueryService)
    svc.settings = SimpleNamespace(query_mode="local")
    svc.version_map = lambda: {"categories": {"arangodb312": "3.12", "arangodb4x": "4.x", "cdp": "", "amp": ""}}
    svc.partitions = lambda: {"arangodb312": ["p312"], "arangodb4x": ["p4x"], "cdp": ["pcdp"], "amp": ["pamp"]}
    svc.strategies = lambda: {"arangodb312": "FullGraphRAG", "cdp": "FullGraphRAG", "arangodb4x": "VectorRAG", "amp": "VectorRAG"}

    r = svc.route("How do indexes work?", VersionChoice(used=["3.12"], default=True), None)
    assert (r.categories, r.mode) == (["arangodb312", "cdp"], "local")  # amp (embeddings only) is not mixed in

    r = svc.route("Is fulltext still in 4.x?", VersionChoice(asked=["4.x"], used=["4.x"]), None)
    assert (r.categories, r.partition_ids, r.mode) == (["arangodb4x"], ["p4x"], "unified")

    r = svc.route("How do I scale a deployment on AMP?", VersionChoice(used=["3.12"], default=True), "local")
    assert (r.categories, r.mode) == (["amp"], "unified")

    r = svc.route("What's new in 3.12?", VersionChoice(asked=["3.12"], used=["3.12"]), "unified")
    assert r.mode == "unified"  # an explicit mode is kept for graph categories

    # Release notes of 3.0 - 3.9 sit in one category spanning several versions.
    svc.version_map = lambda: {
        "categories": {"arangodb312": "3.12", "arangodbhistory": "", "cdp": ""},
        "spans": {"arangodbhistory": ["3.4", "3.5"]},
    }
    svc.partitions = lambda: {"arangodb312": ["p312"], "arangodbhistory": ["ph"], "cdp": ["pcdp"]}
    svc.strategies = lambda: {"arangodb312": "FullGraphRAG", "cdp": "FullGraphRAG", "arangodbhistory": "VectorRAG"}
    r = svc.route("What was new in 3.5?", VersionChoice(asked=["3.5"], used=["3.5"]), None)
    assert (r.categories, r.mode) == (["arangodbhistory"], "unified")
    r = svc.route("How do indexes work?", VersionChoice(used=["3.12"], default=True), None)
    assert r.categories == ["arangodb312", "cdp"]  # history is not searched for current questions


def test_release_notes_keep_one_copy_tagged_with_the_version_they_describe(tmp_path: Path):
    from types import SimpleNamespace

    from arlo.connectors.git import GitConnector

    root = tmp_path / "repo"
    pages = [
        "content/3.12/release-notes/version-3.12/whats-new.md",
        "content/3.12/release-notes/version-3.5/whats-new.md",
        "content/4.x/release-notes/version-3.12/whats-new.md",
        "content/4.x/release-notes/version-3.5/whats-new.md",
        "content/4.x/release-notes/version-3.4/only-here.md",
        "content/4.x/release-notes/deprecated-and-removed-features.md",
    ]
    for rel in pages:
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text("# x\n")
    source = SimpleNamespace(name="docs", options={
        "sections": [
            {"path": "content/3.12", "version": "3.12", "category": "arangodb312"},
            {"path": "content/4.x", "version": "4.x", "category": "arangodb4x"},
        ],
        "release_notes": {"folder": "release-notes", "older_category": "arangodbhistory"},
    })
    class Fake(GitConnector):
        checkout = root

    c = Fake.__new__(Fake)
    c.source, c.options = source, source.options
    sections = c.sections()
    note = {rel: c.release_note(rel, sections) for rel in pages}
    # Its own version's folder wins; otherwise the newest folder.
    assert note[pages[0]] == {"version": "3.12", "category": "arangodb312", "keep": True, "keeper": pages[0]}
    assert note[pages[2]]["keep"] is False
    assert note[pages[1]]["keep"] is False and note[pages[3]]["keep"] is True
    assert note[pages[3]]["category"] == "arangodbhistory" and note[pages[3]]["version"] == "3.5"
    assert note[pages[4]]["keep"] is True
    assert note[pages[5]] is None  # pages directly in release-notes/ stay with their folder
    assert [p for p in pages if c._wanted(p, sections)] == [pages[0], pages[3], pages[4], pages[5]]
