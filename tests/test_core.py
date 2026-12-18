"""Unit tests for the parts of Arlo that need no platform: run with `pytest`."""
from __future__ import annotations

import json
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


def test_change_key_ignores_date_whitespace_and_tooling_but_not_content():
    base = doc(body="Run it:\n\n```js\ndb._drop(x); // xpError(E)\n```\n\n| a |\n{.fixed}\n" + "text " * 20,
               last_modified="2026-11-01T00:00:00Z", version="3.12")
    same = doc(body="Run it:\n\n```aql\ndb._drop(x); // expectedError(E)\n```\n\n| a |\n" + "text  " * 20,
               last_modified="2026-11-30T00:00:00Z", version="3.12")
    assert base.content_hash != same.content_hash
    assert base.change_key == same.change_key
    assert base.change_key != doc(body=base.body + "more", version="3.12").change_key
    assert base.change_key != doc(body=base.body, version="3.11").change_key  # header facts count
    quoted = doc(body="Last updated: 2026-11-01 is in the text " * 5)
    assert quoted.change_key != doc(body="Last updated: 2026-11-30 is in the text " * 5).change_key


def test_corpus_keeps_the_stored_version_when_only_noise_changed(tmp_path: Path):
    corpus = Corpus(tmp_path)
    corpus.upsert(doc(last_modified="2026-11-01T00:00:00Z"))
    stored = dict(corpus.documents["git:o/r:a/b.md"])
    assert corpus.upsert(doc(last_modified="2026-11-30T00:00:00Z")) == "unchanged"
    assert corpus.documents["git:o/r:a/b.md"] == stored  # hash and file untouched: nothing to load
    assert "2026-11-01" in corpus.read_text("git:o/r:a/b.md")
    del corpus.documents["git:o/r:a/b.md"]["change_key"]  # manifests written before the change key
    assert corpus.upsert(doc(last_modified="2026-12-07T00:00:00Z")) == "unchanged"
    assert corpus.upsert(doc(body="Changed " * 30, last_modified="2026-12-07T00:00:00Z")) == "changed"
    assert "2026-12-07" in corpus.read_text("git:o/r:a/b.md")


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


def test_version_key_orders_patch_and_hotfix_releases():
    from arlo.documents import version_key

    ordered = ["3.9", "3.10", "3.12", "3.12.9", "3.12.9-2", "3.12.10", "3.12.10-1", "3.12.11", "4.x"]
    assert sorted(reversed(ordered), key=version_key) == ordered
    assert version_key("v3.12.14") == version_key("3.12.14")


def test_versions_page_names_current_releases_and_skips_prereleases(tmp_path: Path):
    from types import SimpleNamespace

    from arlo.connectors.git import GitConnector

    root = tmp_path / "repo"
    (root / "data").mkdir(parents=True)
    (root / "data/versions.yaml").write_text(
        '/arangodb/:\n'
        '  - {name: "4.x", version: "4.0.0", alias: devel, inDevelopment: true}\n'
        '  - {name: "3.12", version: "3.12.14", alias: stable}\n'
        '  - {name: "3.11", version: "3.11.14", alias: "3.11", label: "OEM LTS"}\n'
        '  - {name: "3.10", version: "3.10.14", alias: "3.10", deprecated: true}\n'
    )
    (root / "notes.md").write_text(
        "---\ntitle: x\n---\n## v4.4.0-beta (December 2026)\n\nx\n\n## v4.3.0 (November 2026)\n\nx\n\n"
        "## v4.2.0 (November 2026)\n\n## v3.0.0 pre-release 2 (October 2025)\n"
    )
    source = SimpleNamespace(name="docs", internal=False, options={
        "repo": "https://github.com/o/r.git", "base_url": "https://docs/", "versions_file": "data/versions.yaml",
        "versions_page": {"category": "cdp", "cdp_release_notes": "notes.md"},
    })

    class Fake(GitConnector):
        checkout = root

    c = Fake.__new__(Fake)
    c.source, c.options = source, source.options
    page = c.versions_page()
    text = page.render()
    assert page.category == "cdp" and page.doc_id == "git:o/r:#versions"
    assert "current release of the Arango Contextual Data Platform is v4.3.0, released November 2026" in text
    assert "v4.4.0-beta (December 2026)" in text and "v3.0.0 pre-release 2 (October 2025)" in text
    assert "current stable release of ArangoDB is 3.12.14" in text
    assert "| 3.12 | 3.12.14 | current stable release |" in text
    assert "| 3.11 | 3.11.14 | supported (OEM LTS) |" in text
    assert "| 4.x | not released yet |" in text and "| 3.10 | 3.10.14 | deprecated |" in text
    assert text.index("| 4.x") < text.index("| 3.12") < text.index("| 3.11") < text.index("| 3.10")
    c.options = {}
    assert c.versions_page() is None  # only when configured


def test_page_release_status_has_no_patch_number(tmp_path: Path):
    from types import SimpleNamespace

    from arlo.connectors.base import CollectResult
    from arlo.connectors.git import GitConnector

    root = tmp_path / "repo"
    (root / "content/3.12").mkdir(parents=True)
    (root / "content/3.12/page.md").write_text("---\ntitle: Page\n---\n" + "Some real text here. " * 5)
    (root / "versions.yaml").write_text('/arangodb/:\n  - {name: "3.12", version: "3.12.14", alias: stable}\n')
    source = SimpleNamespace(name="docs", internal=False, options={
        "repo": "https://github.com/o/r.git", "versions_file": "versions.yaml",
        "sections": [{"path": "content/3.12", "version": "3.12", "category": "arangodb312"}],
    })

    class Fake(GitConnector):
        checkout = root

        def last_modified_dates(self, paths):
            return {}

    c = Fake.__new__(Fake)
    c.source, c.options = source, source.options
    result = CollectResult()
    c._read_files(["content/3.12/page.md"], c.sections(), result)
    assert result.documents[0].extra["Release status"] == "current stable release"


def test_incremental_sync_rereads_pages_built_from_changed_data_files(tmp_path: Path):
    import subprocess
    from types import SimpleNamespace

    from arlo.connectors.git import GitConnector

    root = tmp_path / "repo"
    (root / "site/content/3.12").mkdir(parents=True)
    (root / "site/data/3.12").mkdir(parents=True)
    (root / "site/content/3.12/error-codes.md").write_text("---\ntitle: Error codes\n---\n{{% error-codes %}}\n")
    (root / "site/content/3.12/plain.md").write_text("---\ntitle: Plain\n---\n" + "Plain text page. " * 5)
    errors = root / "site/data/3.12/errors.yaml"
    errors.write_text('- {name: ERROR_FAILED, text: "failed", desc: "General error.", code: 1}\n')

    def git(*args):
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=root,
                              check=True, capture_output=True, text=True).stdout.strip()

    git("init", "-q")
    git("add", "-A")
    git("commit", "-qm", "one")
    first = git("rev-parse", "HEAD")
    errors.write_text('- {name: ERROR_FAILED, text: "failed", desc: "A general error occurred.", code: 1}\n')
    git("commit", "-qam", "data only")

    source = SimpleNamespace(name="docs", internal=False, options={
        "repo": "https://github.com/o/r.git", "flavor": "hugo",
        "sections": [{"path": "site/content/3.12", "version": "3.12", "category": "arangodb312"}],
    })

    class Fake(GitConnector):
        checkout = root

        def update_checkout(self):
            return git("rev-parse", "HEAD")

    c = Fake(source, None, {"commit": first}, {"x": {}})
    c.cursor["sections"] = c._section_signature()
    result = c.collect()
    assert [d.doc_id for d in result.documents] == ["git:o/r:site/content/3.12/error-codes.md"]
    assert "A general error occurred." in result.documents[0].body
    assert "1 pages built from changed data files" in result.note


# ---------------------------------------------------------------------------- releases, capabilities, facts
def test_version_order_sorts_lines_patches_and_hotfixes():
    from arlo.documents import version_order

    assert version_order("3.12.14") == 3_012_014_000
    assert version_order("3.11.14-6") == 3_011_014_006
    assert version_order("3.12") == version_order("3.12.0") < version_order("3.12.1") < version_order("4.x")
    assert version_order("v4.3.0") == 4_003_000_000 and version_order("GPT") is None


def test_changelog_and_cdp_release_notes_give_release_dates():
    from arlo.releases import arangodb_name, parse_cdp_release_notes, parse_changelog, version_document

    changelog = ("v3.11.14.2 (XXXX-XX-XX)\n---\n\nv3.11.14.1 (2025-07-13)\n---\n* fix\n\n3.12.0-rc.1 (2024-03-01)\n"
                 "3.12.1 (2024-07-21)\n-----\n* x (2024-01-01)\n")
    assert parse_changelog(changelog) == {"3.11.14-1": "2025-07-13", "3.12.0-rc.1": "2024-03-01", "3.12.1": "2024-07-21"}
    assert arangodb_name("v3.11.14.1") == "3.11.14-1"
    notes = "## v4.3.0 (November 2026)\n\n## v4.2.0-beta (October 2026)\n\n## v4.0.0 (April 2026, General Availability)\n"
    assert parse_cdp_release_notes(notes) == {"4.3.0": "2026-11", "4.2.0-beta": "2026-10", "4.0.0": "2026-04"}
    assert version_document("4.3.0", "cdp") | {} == {"_key": "cdp-4.3.0", "name": "4.3.0", "product": "cdp", "line": "4.3",
                                                      "order": 4_003_000_000, "prerelease": False}
    assert version_document("4.2.0-beta", "cdp")["prerelease"] is True
    assert version_document("3.11.14-1", "arangodb")["line"] == "3.11"


def test_cdp_release_notes_are_read_per_version_section(tmp_path: Path):
    from arlo.timeline import cdp_sections

    corpus = Corpus(tmp_path)
    corpus.upsert(doc("git:arangodb/docs-hugo:site/content/contextual-data-platform/release-notes/_index.md"))
    corpus.upsert(doc("git:arangodb/docs-hugo:site/content/contextual-data-platform/release-notes/service-versions.md"))
    corpus.upsert(doc("git:arangodb/docs-hugo:site/content/contextual-data-platform/get-started.md"))
    pages = release_note_documents(corpus)
    assert list(pages) == ["git:arangodb/docs-hugo:site/content/contextual-data-platform/release-notes/_index.md"]
    sections = cdp_sections("# Notes\n\nintro\n\n## v4.3.0 (November 2026)\n\nRBAC.\n\n### Sub\n\n## v4.2.0-beta (October 2026)\n\nBeta.\n")
    assert [v for v, _ in sections] == ["4.3.0", "4.2.0-beta"]
    assert "RBAC." in sections[0][1] and "### Sub" in sections[0][1] and "Beta." not in sections[0][1]


def test_page_key_ignores_header_facts():
    from arlo.documents import change_key

    a = doc(version="3.12", extra={"Release status": "current stable release (3.12.13)"}).render()
    b = doc(version="3.12", extra={"Release status": "current stable release"}).render()
    assert change_key(a) != change_key(b)
    assert change_key(a, header=False) == change_key(b, header=False)
    assert change_key(a, header=False) != change_key(doc(body="Other " * 30).render(), header=False)


def test_fact_triggers_find_versions_periods_and_products():
    from arlo.facts import _bounds, period_in, products_in, versions_in

    assert versions_in("What changed between 3.10.3 and 3.12.14?") == ["3.10.3", "3.12.14"]
    assert versions_in("between 3.11 and 3.12 (current stable), not GPT-5.4 or 1.5 GB") == ["3.11", "3.12"]
    assert period_in("What was the current version in July of 2024?") == ("July 2024", "2024-07-31")
    assert period_in("in Feb 2024") == ("February 2024", "2024-02-29")
    assert period_in("as of 2023") == ("2023", "2023-12-31")
    assert period_in("what is new in 3.12?") is None
    assert products_in("How many capabilities does Arango CDP have?") == ["cdp"]
    assert products_in("ArangoDB 3.12") == ["arangodb"] and products_in("Arango") == ["arangodb", "cdp"]
    low, high = _bounds("3.11", "3.12")
    assert low == 3_011_999_999 and high == 3_012_999_999  # all of 3.12, nothing of 3.11
    assert _bounds("3.10.3", "3.12.14") == (3_010_003_000, 3_012_014_000)


def test_group_keys_are_product_scoped_slugs():
    from arlo.groups import _group_doc, group_key

    assert group_key("arangodb", "Vector Indexes!") == "arangodb_vector_indexes"
    assert _group_doc("cdp", {"slug": "rbac", "name": "Role-based access control"})["_key"] == "cdp_rbac"
    assert _group_doc("cdp", {"slug": "x"}) is None  # a group needs a name


def test_hotfix_dates_older_than_their_release_are_dropped():
    from arlo.releases import plausible

    dates = {"3.11.14": "2025-05-14", "3.11.14-3": "2022-02-23", "3.11.14-4": "2026-05-20"}
    assert not plausible("3.11.14-3", dates["3.11.14-3"], dates)
    assert plausible("3.11.14-4", dates["3.11.14-4"], dates) and plausible("3.11.14", "2025-05-14", dates)


def test_release_name_maps_lines_to_first_release():
    from arlo.releases import release_name

    assert release_name("3.12") == "3.12.0"
    assert release_name("v3.12") == "3.12.0"
    assert release_name("3.12.4") == "3.12.4"
    assert release_name("3.12.10-1") == "3.12.10-1"
    assert release_name("4.x") == "4.x"


def test_cron_saturday_midnight_utc():
    from datetime import UTC, datetime

    from arlo.scheduler import next_run, parse_cron, previous_run

    cron = parse_cron("0 0 * * 6")
    friday = datetime(2026, 12, 4, 15, 30, tzinfo=UTC)
    assert next_run(cron, friday) == datetime(2026, 12, 5, 0, 0, tzinfo=UTC)  # Saturday
    assert next_run(cron, datetime(2026, 12, 5, 0, 0, tzinfo=UTC)) == datetime(2026, 12, 12, 0, 0, tzinfo=UTC)
    assert previous_run(cron, friday) == datetime(2026, 11, 28, 0, 0, tzinfo=UTC)
    assert parse_cron("*/15 2-3 * * 0,7")[4] == {0}


def test_cron_rejects_bad_expressions():
    import pytest

    from arlo.scheduler import parse_cron

    for bad in ("0 0 * *", "61 0 * * *", "0 0 * * 8"):
        with pytest.raises(ValueError):
            parse_cron(bad)


def test_snippet_drops_header_and_markdown():
    from arlo.query import snippet

    text = ("# Vector indexes\n\nProduct: ArangoDB | Version: 3.12 | Last updated: 2026-11-19\n## Usage\n"
            "- The **vector index** finds [similar](https://x) documents with `APPROX_NEAR_COSINE()`.")
    assert snippet(text) == "Usage The vector index finds similar documents with APPROX_NEAR_COSINE() ."
    assert snippet("word " * 200).endswith(" …")


def test_write_env_keeps_other_lines(tmp_path):
    from arlo.cli import _write_env

    env = tmp_path / ".env"
    env.write_text("# comment\nARANGO_URL=https://x:8529   # note\nARANGO_USERNAME=root\nARANGO_PASSWORD=old\n")
    _write_env(env, {"ARANGO_USERNAME": "arlo_user", "ARANGO_PASSWORD": "new", "ARANGO_ADMIN_USERNAME": "root"})
    assert env.read_text() == ("# comment\nARANGO_URL=https://x:8529   # note\nARANGO_USERNAME=arlo_user\n"
                               "ARANGO_PASSWORD=new\nARANGO_ADMIN_USERNAME=root\n")
    assert oct(env.stat().st_mode)[-3:] == "600"


def test_resolve_latest_names_the_stable_release():
    from arlo.query import QueryService

    svc = QueryService.__new__(QueryService)
    svc.version_map = lambda: {"latest": "3.12", "current": "3.12"}
    r = svc.resolve_latest
    assert r("what changes between 4.x and the current stable version of ArangoDB?") == (
        "what changes between 4.x and the current stable version (3.12) of ArangoDB?")
    assert r("What changed between 3.11 and the stable release?").endswith("the stable release (3.12)?")
    assert r("Is 3.10 still a stable version?") == "Is 3.10 still a stable version?"
    assert r("What is the latest CDP release?") == "What is the latest CDP release?"


def test_instructions_name_the_configured_current_release():
    from arlo.query import QueryService, VersionChoice

    from arlo.registry import Product
    from arlo.versions import Catalog

    svc = QueryService.__new__(QueryService)
    svc.version_map = lambda: {"latest": "5.1", "current": "5.1", "product": "Acme DB"}
    rows = [{"line": "5.0", "release_date": "2025-01-01"}, {"line": "5.1", "release_date": "2026-01-01"}, {"line": "6.x"}]
    svc.catalogs = lambda: {"acme": Catalog.build(Product("acme", "Acme DB"), rows)}
    text = svc.instructions(VersionChoice(asked=["6.x"], used=["6.x", "5.1"]), [])
    assert "The current stable release of Acme DB is 5.1." in text
    assert "6.x is in development" in text and "5.1 is in development" not in text


def test_products_setting(tmp_path):
    from arlo.registry import load_registry

    f = tmp_path / "sources.yaml"
    f.write_text("products:\n  acme:\n    name: Acme DB\n    current: '5.1'\n  other: {}\nsources: []\n")
    products = load_registry(f).products
    assert list(products) == ["acme", "other"]
    assert (products["acme"].name, products["acme"].current) == ("Acme DB", "5.1")
    assert products["other"].current == "auto"


def _catalog(order="numeric_sequential", versions=(), current="auto"):
    from arlo.registry import Product
    from arlo.versions import Catalog

    rows = [{"line": line, "release_date": d, "prerelease": False} for line, d in
            [("3.9", "2022-01-01"), ("3.10", "2022-09-01"), ("3.11", "2023-05-01"), ("3.12", "2024-03-01")]]
    rows += [{"line": "4.0", "release_date": None}, {"line": "4.x", "release_date": None}]
    return Catalog.build(Product("db", "Some DB", current, order, list(versions)), rows)


def test_catalog_numeric_order_and_scopes():
    c = _catalog()
    assert c.lines == ["3.9", "3.10", "3.11", "3.12", "4.0", "4.x"]
    assert c.current == "3.12"
    assert c.previous("3.12") == ["3.9", "3.10", "3.11"]
    assert c.future() == ["4.0", "4.x"]
    assert c.since("3.10") == ["3.11", "3.12"]
    assert c.between("3.12", "3.11") == ["3.12"]
    assert c.line_of("3.12.4") == "3.12" and c.line_of("4.2") == "4.x" and c.line_of("1.5") is None
    assert _catalog(current="3.11").future() == ["3.12", "4.0", "4.x"]


def test_catalog_alpha_and_arbitrary_orders():
    from arlo.registry import Product
    from arlo.versions import Catalog

    rows = [{"line": n, "release_date": d} for n, d in [("Badger", "2024-01-01"), ("Arctic", "2023-01-01"), ("Cobra", None)]]
    alpha = Catalog.build(Product("p", "P", version_order="alpha_sequential"), rows)
    assert alpha.lines == ["Arctic", "Badger", "Cobra"] and alpha.current == "Badger" and alpha.future() == ["Cobra"]
    arbitrary = Catalog.build(Product("p", "P", version_order="arbitrary", versions=["Cobra", "Arctic"]), rows)
    assert arbitrary.lines == ["Cobra", "Arctic", "Badger"]  # the list first, then by release date


def test_rules_understanding():
    from arlo.understand import _resolve, _rules

    cats = {"db": _catalog()}

    def u(q):
        x = _rules(q, cats)
        x.product = x.product or "db"
        _resolve(x, cats["db"])
        return x

    x = u("what functions does 3.12 have that no previous versions had?")
    assert (x.scope, x.anchor, x.lines) == ("previous", "3.12", ["3.9", "3.10", "3.11"])
    x = u("what's on the roadmap?")
    assert (x.intent, x.scope, x.lines) == ("roadmap", "future", ["4.0", "4.x"])
    x = u("what changed between 3.10 and the current stable version?")
    assert (x.scope, x.anchor, x.end, x.lines) == ("range", "3.10", "3.12", ["3.11", "3.12"])
    x = u("how do I store a 1.5 GB document?")
    assert x.scope == "none" and x.explicit == []


def test_confluence_filters_title_and_recent_edits():
    from datetime import date, timedelta

    from arlo.connectors.systems import ConfluenceConnector
    from arlo.registry import Source

    recent = (date.today() - timedelta(days=10)).isoformat() + "T00:00:00Z"
    old = (date.today() - timedelta(days=800)).isoformat() + "T00:00:00Z"
    source = Source(name="s", type="confluence", options={"title_match": "^(Release Sign-Off|Releases Overview)",
                                                          "modified_within_days": 365})
    c = ConfluenceConnector(source, settings=None, cursor={}, known={})
    page = lambda title, edited: {"title": title, "version": {"createdAt": edited}}  # noqa: E731
    assert c._wanted(page("Release Sign-Off for 3.12.14", recent))
    assert c._wanted(page("releases overview", recent))
    assert not c._wanted(page("Release Tests 3.12.14", recent))
    assert not c._wanted(page("Release Sign-Off for 3.4.1", old))
    assert ConfluenceConnector(Source(name="s", type="confluence"), None, {}, {})._wanted(page("Anything", old))


# ---------------------------------------------------------------------------- "out of date" flag
class _KgDb:
    """Just enough of a database for Platform.kg_orphans / mark_updated: rags + KG collections by partition."""

    def __init__(self, rags, kg):
        self.rags, self.kg = list(rags), {k: list(v) for k, v in kg.items()}

    def has_collection(self, name):
        return name == "kb_rags" or name in self.kg

    @property
    def aql(self):
        return self

    def execute(self, query, bind_vars=None):
        p = set((bind_vars or {}).get("p", []))
        name = query.split(" IN ", 1)[1].split()[0]
        rows = self.kg.get(name, [])
        if "RETURN r.rag_partition_id" in query:
            return iter(self.rags)
        if "NOT IN @p" in query:
            from collections import Counter
            return iter(Counter(d["partition_id"] for d in rows if d["partition_id"] not in p).items())
        if "REMOVE" in query:
            self.kg[name] = [d for d in rows if d["partition_id"] not in p]
            return iter([])
        if "IN @p RETURN d" in query:
            return iter([d for d in rows if d["partition_id"] in p])
        if "COLLECT p = d.partition_id RETURN p" in query:
            return iter({d["partition_id"] for d in rows})
        raise AssertionError(query)


def _kg_platform(db, overviews):
    from arlo.cdp import Platform

    class FakePlatform(Platform):
        project_name = "kb"

        def __init__(self):
            self.settings, self.log, self.orchestrated = None, lambda _m: None, []

        def overview(self):
            return overviews.pop(0)

        def _importer_orchestration(self):
            return {"status": "completed"}

        def partitions_by_category(self, _db):
            return {"cdp": ["kb_cdp_0_a"], "amp": ["kb_amp_0_a"]}

        def orchestrate_categories(self, categories):
            self.orchestrated.append(categories)
            return {"status": "up to date"}

    return FakePlatform()


def _overview(stale, new=()):
    return {"knowledgeGraph": {"stale": stale, "newCategories": list(new)}, "strategies": {"stale": False}}


def test_mark_updated_removes_orphan_partitions_and_records_built_categories(tmp_path: Path):
    db = _KgDb(["kb_cdp_0_a", "kb_amp_0_a"], {
        "kb_Documents": [{"partition_id": "kb_cdp_0_a"}],
        "kb_Communities": [{"partition_id": "kb_cdp_0_a"}, {"partition_id": "kb_old_9_b"}, {"partition_id": "kb_old_9_b"}],
        "kb_Relations": [{"partition_id": "kb_old_9_b"}],
    })
    platform = _kg_platform(db, [_overview(True, ["cdp", "amp"]), _overview(False)])
    assert platform.kg_orphans(db) == {"kb_Relations": {"kb_old_9_b": 1}, "kb_Communities": {"kb_old_9_b": 2}}

    assert platform.mark_updated(db, backup_dir=tmp_path) is True
    assert platform.kg_orphans(db) == {}
    assert db.kg["kb_Communities"] == [{"partition_id": "kb_cdp_0_a"}]
    saved = json.loads(next(tmp_path.glob("kg-orphans-*.json")).read_text())
    assert len(saved["kb_Communities"]) == 2 and len(saved["kb_Relations"]) == 1
    # cdp is already in the graph (free to record); amp was never imported: left to `arlo load`
    assert platform.orchestrated == [["cdp"]]


def test_mark_updated_does_nothing_when_up_to_date(tmp_path: Path):
    db = _KgDb(["kb_cdp_0_a"], {"kb_Communities": [{"partition_id": "kb_gone_1_a"}]})
    platform = _kg_platform(db, [_overview(False)])
    assert platform.mark_updated(db, backup_dir=tmp_path) is True
    assert db.kg["kb_Communities"] == [{"partition_id": "kb_gone_1_a"}] and not list(tmp_path.iterdir())


# ---------------------------------------------------------------------------- live sources, registry on/off
class _FakeCollection:
    def __init__(self):
        self.docs = {}

    def get(self, key):
        return self.docs.get(key)

    def insert(self, doc, overwrite=False):
        self.docs[doc["_key"]] = dict(doc)


class _FakeDb:
    def __init__(self):
        self.c = _FakeCollection()

    def collection(self, _name):
        return self.c


def _registry_file(tmp_path: Path) -> Path:
    path = tmp_path / "sources.yaml"
    path.write_text(
        "sources:\n"
        "  - {name: docs, type: git, enabled: true}\n"
        "  - {name: blog, type: web, enabled: false}\n"
        "  - {name: jira-live, type: mcp, enabled: true, builtin: jira, keywords: ['jira', '(?-i:[A-Z][A-Z0-9]+-\\d{2,})']}\n",
        encoding="utf-8",
    )
    return path


def test_live_sources_are_not_ingested(tmp_path: Path):
    from arlo.registry import load_registry

    registry = load_registry(_registry_file(tmp_path))
    assert [s.name for s in registry.ingested()] == ["docs"]
    assert [s.name for s in registry.live()] == ["jira-live"]


def test_source_on_off_is_kept_in_the_database(tmp_path: Path):
    from arlo.registry import load_registry

    path, db = _registry_file(tmp_path), _FakeDb()
    load_registry(path, db).set_enabled("blog", True, db)
    _registry_file(tmp_path)
    # a redeploy brings back the packaged file (blog off): the database copy still wins
    assert load_registry(path, db).get("blog").enabled is True
    assert load_registry(path).get("blog").enabled is False


def test_live_rules_route_by_keywords(tmp_path: Path):
    from arlo.registry import load_registry
    from arlo.understand import Understanding, _live_rules

    live = load_registry(_registry_file(tmp_path)).live()
    for question, wanted in [("How many Jira bugs were opened in November?", True), ("What is BTS-2609 about?", True),
                             ("What is new for GPT-5 in AutoGraph?", False), ("How do I create an index?", False)]:
        u = Understanding()
        _live_rules(u, question, live)
        assert bool(u.live_sources()) is wanted, question


def test_retriever_no_data_answer_is_recognised():
    from arlo.query import NO_DATA_RE

    assert NO_DATA_RE.match("No relevant data found for your query.")
    assert not NO_DATA_RE.match("There is no relevant data in 3.12 for this.")


def test_orchestrate_files_skips_unclustered_documents():
    """AutoGraph answers 409 NoMatchingFilesError when no file is in a cluster: skip, don't fail the load."""
    from types import SimpleNamespace

    from arango_ai_sdk.exceptions import ServiceError

    from arlo.cdp import Platform

    p = object.__new__(Platform)
    settings = SimpleNamespace(chat_secret_profile_id="c", embedding_secret_profile_id="e")
    p.project = lambda: SimpleNamespace(
        refresh=lambda: None, model_settings=settings, autograph=SimpleNamespace(service_path="/ag")
    )
    p.settings, p.log = SimpleNamespace(project="proj"), lambda *_: None

    def no_match(*_a, **_k):
        raise ServiceError("No requested file_ids match ... [Error: NoMatchingFilesError, HTTP: 409]", status_code=409)

    p.comm = SimpleNamespace(send_request=no_match)
    assert p.orchestrate_files(["f1"]) == {"status": "nothing to orchestrate", "unmatched_file_ids": ["f1"]}


# ---------------------------------------------------------------------------- sources by kind of load
def _link_settings(tmp_path: Path, links: list[dict]):
    from types import SimpleNamespace

    links_file = tmp_path / "curated_links.json"
    links_file.write_text(json.dumps(links))
    # No database here (no require_platform): the approved links come from the file.
    return SimpleNamespace(atlassian_base_url="https://x.atlassian.net", curated_links_file=links_file)


FAQ = {"url": "https://x.atlassian.net/wiki/spaces/TS/pages/1858961409/FAQ", "doc_id": "confluence:1858961409",
       "title": "FAQ", "category": "internal", "source": "confluence"}


def test_confluence_page_id():
    from arlo.fetchers import confluence_page_id

    assert confluence_page_id(FAQ["url"]) == "1858961409"
    assert confluence_page_id("https://x.atlassian.net/wiki/pages/viewpage.action?pageId=42") == "42"
    assert confluence_page_id("https://x.atlassian.net/browse/BTS-1") == ""
    assert confluence_page_id("https://example.com/pages/12") == ""


def test_approved_links_go_to_the_source_of_their_kind(tmp_path: Path):
    from arlo.connectors.simple import LinksConnector
    from arlo.connectors.systems import ConfluenceConnector
    from arlo.registry import Source

    settings = _link_settings(tmp_path, [FAQ, {"url": "https://example.com/a", "title": "A"}])  # A: from before "source"
    links = LinksConnector(Source(name="curated-links", type="links", options={
        "urls": [{"url": "https://arango.ai/legal/x/", "category": "trust", "internal": False}]}), settings, {}, {})
    assert [(e["url"], e.get("internal")) for e in links.entries()] == [
        ("https://arango.ai/legal/x/", False), ("https://example.com/a", True)]  # approved links are internal

    conf = ConfluenceConnector(Source(name="confluence", type="confluence", internal=True, options={
        "title_match": "^Release", "spaces": ["TUP", {"key": "AQA", "modified_within_days": 365}],
        "pages": [{"id": 7, "include_children": True, "category": "internal"}]}), settings, {}, {})
    entries = conf.entries()
    assert [(e["kind"], e.get("key") or e.get("id")) for e in entries] == [
        ("space", "TUP"), ("space", "AQA"), ("page", "7"), ("page", "1858961409")]
    assert entries[1]["title_match"] == "^Release" and entries[1]["modified_within_days"] == 365  # defaults + own
    assert "title_match" not in entries[3] and entries[3]["category"] == "internal"  # approved: picked, unfiltered
    assert conf._wanted({"title": "Notes", "version": {}}, entries[3])
    assert not conf._wanted({"title": "Notes", "version": {}}, entries[0])


def test_admin_source_links(tmp_path: Path):
    from arlo.api import _source_links
    from arlo.registry import Source

    settings = _link_settings(tmp_path, [FAQ, {"url": "https://example.com/a", "title": "A"}, {"url": "not a url"}])
    get = lambda type_, docs=None, **opt: _source_links(Source(name="confluence" if type_ == "confluence" else "s",
                                                               type=type_, internal=True, options=opt), settings, docs)

    assert get("git", repo="https://github.com/o/r.git") == [{"kind": "repo", "url": "https://github.com/o/r", "label": "Repository"}]
    assert get("web", urls=["https://a.test/"])[0]["url"] == "https://a.test/"
    assert [(l["label"], l["internal"]) for l in get("links")] == [("A", True)]  # bad URLs left out, FAQ is confluence's
    docs = {f"confluence:{i}": {"url": f"https://x.atlassian.net/wiki/spaces/TUP/pages/{i}/p", "title": "p"} for i in (1, 2)}
    docs["confluence:1858961409"] = {"url": FAQ["url"], "title": "Frequently Asked"}
    got = get("confluence", docs, spaces=["TUP", {"key": "AQA", "title_match": "x"}])
    assert [(l["kind"], l["label"], l.get("pages"), l.get("scope")) for l in got] == [
        ("space", "Space TUP", 2, "all pages"), ("space", "Space AQA", 0, "filtered pages"), ("page", "FAQ", None, None)]
    assert got[2]["approved"] and got[2]["url"] == FAQ["url"]
    assert get("dropfolder") == [] and get("mcp", url="https://mcp.test/") == []


def test_document_moved_to_another_source_keeps_its_file_and_is_unchanged(tmp_path: Path):
    corpus = Corpus(tmp_path)
    assert corpus.upsert(doc(doc_id="confluence:1", source="confluence-product-plans")) == "added"
    assert corpus.upsert(doc(doc_id="confluence:1", source="confluence")) == "unchanged"
    meta = corpus.documents["confluence:1"]
    assert meta["source"] == "confluence" and corpus.path_for(meta).is_file()
    assert not (tmp_path / "confluence-product-plans" / meta["file_name"]).exists()
    assert corpus.documents_of("confluence-product-plans") == {}


def test_sync_moves_a_document_between_sources_without_removing_it(tmp_path: Path, monkeypatch):
    from arlo import sync
    from arlo.connectors import CollectResult, Connector
    from arlo.registry import Category, Registry, Source

    class Fake(Connector):
        type_name = "fake"

        def collect(self):
            mine = [doc(doc_id=d, source=self.source.name, category="cdp") for d in self.opt("docs")]
            return CollectResult(documents=mine, present_ids={d.doc_id for d in mine})

    monkeypatch.setitem(sync.CONNECTORS, "fake", Fake)
    corpus = Corpus(tmp_path)
    corpus.upsert(doc(doc_id="x:1", source="a", category="cdp"))
    corpus.upsert(doc(doc_id="x:2", source="a", category="cdp"))
    registry = Registry(path=tmp_path / "s.yaml", categories={"cdp": Category("cdp")}, entity_presets={}, raw={},
                        sources=[Source("a", "fake", options={"docs": ["x:2"]}),  # x:1 left a ...
                                 Source("b", "fake", options={"docs": ["x:1"]})])  # ... for b, which runs later
    a, b = sync.collect(None, registry, corpus, log=lambda _m: None)
    assert a.removed == [] and b.added == [] and b.unchanged == 1
    assert corpus.documents["x:1"]["source"] == "b"

    registry.sources[1].options["docs"] = []  # now really gone
    a, b = sync.collect(None, registry, corpus, log=lambda _m: None)
    assert b.removed == ["x:1"] and "x:1" not in corpus.documents


# ---------------------------------------------------------------------------- facts-only pages
def test_facts_only_page_is_not_loaded_and_answers_version_questions(tmp_path: Path):
    from arlo.documents import FACTS_ONLY
    from arlo.facts import versions_page_facts

    corpus = Corpus(tmp_path)
    page = doc("git:o/r:#versions", body="| 3.12 | 3.12.14 | current stable release |\n" * 3, title="Versions",
               url="https://docs.example/", extra={FACTS_ONLY: "1"})
    plain = doc("git:o/r:plain.md")
    assert page.content_hash == doc("git:o/r:#versions", body=page.body, title="Versions", url=page.url).content_hash
    corpus.upsert(page)
    corpus.upsert(plain)
    corpus.save()

    # Never loaded; one that was inserted earlier (and never placed in a cluster) is removed.
    inserted = {"doc_id": page.doc_id, "category": "cdp", "status": "inserted", "hash": "h", "_key": "k"}
    p = plan_load(corpus, {page.doc_id: inserted}, built={"cdp"}, categories=None, max_new=None)["cdp"]
    assert p.add == [plain.doc_id] and [r["doc_id"] for r in p.remove] == [page.doc_id]
    p = plan_load(corpus, {}, built={"cdp"}, categories=["cdp"], max_new=None)["cdp"]
    assert p.add == [plain.doc_id] and p.remove == []

    facts = versions_page_facts(tmp_path, "Which ArangoDB versions are deprecated?")
    assert len(facts) == 1 and facts[0].startswith("Versions (from https://docs.example/):") and "3.12.14" in facts[0]
    assert versions_page_facts(tmp_path, "How do I create a graph?") == []


def test_thin_partition_fallback_is_a_note_not_an_error():
    from arlo import loader

    class Db:
        def __init__(self):
            self.docs = {}

        def collection(self, name):
            db = self

            class C:
                def get(self, key):
                    return db.docs.get(key)

                def insert(self, d, overwrite_mode=None):
                    db.docs.setdefault(d["_key"], {}).update(d)

                def update(self, d):
                    db.docs.setdefault(d["_key"], {}).update(d)
            return C()

    class P:
        calls = 0

        def imported_file_ids(self, db, ids):
            return set(ids) if self.calls >= 2 else set()

        def apply_strategy(self, *a, **k):
            pass

        def orchestrate_files(self, ids):
            self.calls += 1
            return {}

        def strategy_failures(self, status):
            return [] if self.calls >= 2 else [{"partition": "p_0_a", "strategy": "FullGraphRAG",
                                                "error": "Insufficient data quality: No relationships were extracted"}]

    from arlo.registry import Category, Registry

    registry = Registry(path=Path("x"), sources=[], categories={"cdp": Category("cdp")}, entity_presets={}, raw={})
    lines = []
    original = loader._file_id
    loader._file_id = lambda db, d: "f-" + d
    try:
        loaded, todo = loader.import_documents(P(), Db(), registry, "cdp", ["d1"], lines.append)
    finally:
        loader._file_id = original
    assert loaded == ["d1"] and todo == []
    assert not any(l.lstrip().startswith("!") for l in lines), lines
    assert any("too thin" in l for l in lines)


# ---------------------------------------------------------------------------- Confluence spaces and page trees from the admin page
from arlo.connectors.atlassian import AtlassianClient as _RealAtlassianClient  # noqa: E402

_REAL_DESCENDANTS = _RealAtlassianClient.confluence_descendants


class _FakeConfluence:
    """Space PMC: home (1) > a (2) > b (3); listings without versions, as the children endpoint answers."""
    base = "https://x.atlassian.net"
    pages = {"1": ("Home", 4), "2": ("A", 2), "3": ("B", 7)}
    tree = {"1": ["2"], "2": ["3"], "3": []}

    def __init__(self, settings=None):
        self.page_reads = []

    def confluence_space(self, key):
        return {"id": "99", "key": key, "name": "Product Management Communications"}

    def confluence_space_pages(self, key):
        return [{"id": i, "title": t, "version": {"number": v, "createdAt": "2026-12-01T00:00:00Z"}} for i, (t, v) in self.pages.items()]

    def confluence_children(self, page_id):
        return [{"id": c, "title": self.pages[c][0], "status": "current"} for c in self.tree[str(page_id)]]

    def confluence_descendants(self, page_id, limit=5000):
        return _REAL_DESCENDANTS(self, page_id, limit)  # the real walk, over this fake's children

    def confluence_page(self, page_id):
        self.page_reads.append(str(page_id))
        title, version = self.pages[str(page_id)]
        return {"id": str(page_id), "title": title, "version": {"number": version, "createdAt": "2026-12-01T00:00:00Z"},
                "body": {"storage": {"value": f"<p>{title} text</p>"}}, "_links": {"webui": f"/spaces/PMC/pages/{page_id}"}}

    def confluence_page_markdown(self, page):
        return page["title"], page["body"]["storage"]["value"]

    def confluence_url(self, page):
        return f"{self.base}/wiki/spaces/PMC/pages/{page['id']}"


def test_confluence_space_key():
    from arlo.fetchers import confluence_space_key

    assert confluence_space_key("https://x.atlassian.net/wiki/spaces/PMC/overview?xpis=eyJ") == "PMC"
    assert confluence_space_key("https://x.atlassian.net/wiki/spaces/PMC") == "PMC"
    assert confluence_space_key("https://x.atlassian.net/wiki/spaces/PMC/pages/123/Title") == ""  # a page
    assert confluence_space_key("https://example.com/wiki/spaces/PMC") == ""


def test_approved_space_and_page_tree_are_confluence_entries(tmp_path: Path, monkeypatch):
    from arlo.connectors import systems
    from arlo.connectors.systems import ConfluenceConnector
    from arlo.registry import Source

    settings = _link_settings(tmp_path, [
        {"url": "https://x.atlassian.net/wiki/spaces/PMC", "doc_id": "confluence-space:PMC", "title": "Space PMC",
         "category": "productplans", "source": "confluence", "scope": "space", "space": "PMC"},
        {"url": "https://x.atlassian.net/wiki/spaces/TUP", "source": "confluence", "scope": "space", "space": "TUP"},
        {"url": "https://x.atlassian.net/wiki/spaces/PMC/pages/1/Home", "doc_id": "confluence:1", "title": "Home",
         "category": "internal", "source": "confluence", "scope": "tree", "include_children": True},
    ])
    source = Source(name="confluence", type="confluence", internal=True, options={"spaces": ["TUP"], "category": "productplans"})
    entries = ConfluenceConnector(source, settings, {}, {}).entries()
    assert [(e["kind"], e.get("key") or e.get("id"), e.get("approved", False)) for e in entries] == [
        ("space", "TUP", False), ("space", "PMC", True), ("page", "1", True)]  # TUP: the registry's own entry wins
    assert entries[2]["include_children"] and entries[2]["category"] == "internal"

    # The page tree: every page below the page, each read once to learn its version; tagged with its entry.
    fake = _FakeConfluence()
    monkeypatch.setattr(systems, "AtlassianClient", lambda _s: fake)
    tree_only = Source(name="confluence", type="confluence", internal=True, options={})
    settings_tree = _link_settings(tmp_path, [{"url": "https://x.atlassian.net/wiki/spaces/PMC/pages/1/Home",
                                               "source": "confluence", "scope": "tree", "include_children": True}])
    result = ConfluenceConnector(tree_only, settings_tree, {}, {}).collect()
    assert sorted(d.doc_id for d in result.documents) == ["confluence:1", "confluence:2", "confluence:3"]
    assert {d.extra["Confluence version"] for d in result.documents} == {"4", "2", "7"}
    assert {d.extra["_entry"] for d in result.documents} == {"page:1"}
    assert "_entry" not in result.documents[0].render()  # bookkeeping, not content

    # Next sync: nothing changed, so nothing is re-read beyond the version check.
    known = {d.doc_id: d.metadata() for d in result.documents}
    fake.page_reads.clear()
    again = ConfluenceConnector(tree_only, settings_tree, {}, known).collect()
    assert again.documents == [] and again.present_ids == set(known)


def test_review_lists_a_space_and_a_page_tree(tmp_path: Path, monkeypatch):
    import pytest

    from arlo import review
    from arlo.connectors import atlassian

    monkeypatch.setattr(atlassian, "AtlassianClient", _FakeConfluence)
    settings = _link_settings(tmp_path, [])
    space = review._confluence_listing("https://x.atlassian.net/wiki/spaces/PMC/overview?x=1", False, settings)
    assert (space["scope"], space["space"], space["pages"], space["native_id"]) == ("space", "PMC", 3, "confluence-space:PMC")
    assert space["title"] == "Confluence space PMC: Product Management Communications" and "- B" in space["preview"]
    tree = review._confluence_listing("https://x.atlassian.net/wiki/spaces/PMC/pages/1/Home", True, settings)
    assert (tree["scope"], tree["page_id"], tree["pages"], tree["native_id"]) == ("tree", "1", 3, "confluence:1")
    assert review._confluence_listing("https://x.atlassian.net/wiki/spaces/PMC/pages/1/Home", False, settings) is None
    with pytest.raises(review.ReviewError):
        review._confluence_listing("https://example.com/page", True, settings)
