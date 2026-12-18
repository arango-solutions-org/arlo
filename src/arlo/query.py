"""
The query service (Part 3): question in, answer + sources out.

For each question it:
  1. works out which version the question is about (or defaults to the latest
     stable release), and limits retrieval to that version's partitions plus
     the unversioned ones (CDP, drivers, internal, roadmap);
  2. looks up the feature timeline for anything the question names (an AQL
     function, a startup option, an API) and hands those facts to the model,
     so "why does X fail on 3.12?" gets "it was removed in Y; use Z";
  3. asks the CDP retriever (GraphRAG), streaming or not;
  4. maps the citations back to Arlo's documents, with version and last-updated date.

Questions that only a live system can answer ("how many Jira bugs were opened in November?")
go to the live sources (registry type mcp, live.py) the understanding step picks; when the
documents cannot help, their findings are the answer and the knowledge graph is not asked.
"""
from __future__ import annotations

import re
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass, field

from .cdp import Platform
from .documents import version_key
from .settings import Settings, get_settings
from .store import get_db, key_for
from .facts import capability_facts, marker_facts, range_facts, release_facts, scope_facts, versions_page_facts
from .timeline import timeline_facts

# ArangoDB versions: 2.x, 3.x, 4.x (so "GPT-5.4" or "1.5 GB" are not taken for versions).
VERSION_RE = re.compile(r"(?<![\w.-])(?:v(?:ersion)?\s*)?([234])\.(\d{1,2}|x)(?:\.(\d{1,2}))?\b", re.I)
# Questions about the managed cloud platform go to the `amp` category (it has no version number).
# "the current stable version", "latest release", ...: the latest stable release, by name.
LATEST_RE = re.compile(
    r"\b(?:(?:current|latest|newest|most\s+recent)(?:\s+stable)?|(?<=\bthe\s)stable)\s+(?:(?:arangodb|arango)\s+)?(?:version|release)\b"
    r"(?!\s*\()",
    re.I,
)
AMP_RE = re.compile(r"(?:\bAMP\b)|(?i:\barango\s+managed\s+platform\b|\bmanaged\s+platform\b|\boasis\b|\barangograph\b)")
# The retriever's answer when its search finds nothing (it then ignores the live facts it was given).
NO_DATA_RE = re.compile(r"^\s*No relevant (?:data|information|context) (?:was )?found", re.I)
URL_RE = re.compile(r"https?://[^\s\)\]\"'<>]+")
FILE_RE = re.compile(r"[a-z0-9-]+-[0-9a-f]{10}\.md")
DOC_LINK_RE = re.compile(r"/doc/([0-9a-f]{40})")
HEADER_LINE_RE = re.compile(r"^(#\s|Product: |Source: |URL: |Last updated: |\S+ \| )")


STOP_WORDS = {"the", "a", "an", "of", "in", "on", "for", "to", "and", "or", "is", "are", "was", "what", "which", "how",
              "does", "do", "with", "between", "that", "this", "it", "can", "i", "you", "arango", "arangodb"}


def snippet(content: str, size: int = 280, question: str = "") -> str:
    """
    A cited chunk as a search-result snippet: without Arlo's page header and Markdown marks,
    the passage with the most words of the question (chunks start anywhere, even mid-word).
    """
    lines = [re.sub(r"^[#>\-\s]+", "", l.strip()) for l in (content or "").splitlines()
             if l.strip() and not HEADER_LINE_RE.match(l.strip())]
    text = re.sub(r"[`*|]+|\s_|_\s", " ", " ".join(lines))
    text = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", text)
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) <= size:
        return text
    words = text.split(" ")
    terms = {w for w in re.findall(r"[a-z0-9_]+", question.lower()) if w not in STOP_WORDS and len(w) > 2}
    best, best_score = 1, -1  # never the first word: it may be cut off
    if terms:
        starts = [i for i in range(1, len(words)) if words[i - 1].endswith((".", ":", ";")) or i == 1]
        for i in starts or [1]:
            window = " ".join(words[i : i + 45]).lower()
            score = sum(1 for t in terms if t in window)  # distinct words; on a tie the later start is closer
            if score >= best_score and score > 0:
                best, best_score = i, score
    out = ""
    for w in words[best:]:
        if len(out) + len(w) + 1 > size:
            break
        out += (" " if out else "") + w
    return ("… " if best > 1 else "") + out + (" …" if len(out) < len(" ".join(words[best:])) else "")

BASE_INSTRUCTIONS = """You are Arlo, answering Arango employees' questions about ArangoDB and the Arango Contextual Data Platform (CDP).
- {version_rule}
- Each source starts with a header giving its Product, Version, Lifecycle and "Last updated" date. Use it.
- If content is planned (Lifecycle: planned, a Roadmap status, or "in development"), say clearly that it is a plan, not a commitment, and give the date it was last updated.
- If a feature was removed or deprecated, say in which version, and what to use instead.
- Internal sources (marked "Internal: yes") are for Arango employees; say when an answer relies on them.
- Give code examples (AQL, arangosh, HTTP, drivers) when they help. Be accurate and concise; use Markdown.
- Release notes ("What's new in 3.2", "Incompatible changes in 3.9", ...) describe the version in their title, even when they sit in a newer version's documentation. Treat them as history: never present an older version's release notes as the current feature set.
- If the sources do not answer the question, say so instead of guessing.
- End with the answer itself: no offers of further help and no follow-up questions."""


@dataclass
class Route:
    """Where a question is searched, and how."""
    categories: list[str]
    partition_ids: list[str] | None
    mode: str
    reason: str
    live: list[str] = field(default_factory=list)  # live sources to ask (registry type mcp)
    live_only: bool = False  # the documents cannot help: the live findings are the answer


@dataclass
class VersionChoice:
    asked: list[str] = field(default_factory=list)  # versions named in the question
    used: list[str] = field(default_factory=list)  # versions whose docs are searched
    default: bool = False  # no version named: the latest stable release is used
    missing: list[str] = field(default_factory=list)  # asked, but no docs loaded for it
    notes: list[str] = field(default_factory=list)  # the version scope, for the model (apply_scope)
    understanding: dict = field(default_factory=dict)  # understand.Understanding, for the UI and logs


class QueryService:
    def __init__(self, settings: Settings | None = None):
        self.settings = settings or get_settings()
        self.platform = Platform(self.settings, log=lambda _m: None)
        self._cache: dict[str, tuple[float, object]] = {}
        self._lock = threading.Lock()

    # ------------------------------------------------------------------ cached lookups
    def _cached(self, name: str, ttl: float, compute):
        with self._lock:
            hit = self._cache.get(name)
            if hit and hit[0] > time.monotonic():
                return hit[1]
        value = compute()
        with self._lock:
            self._cache[name] = (time.monotonic() + ttl, value)
        return value

    def clear_cache(self) -> None:
        with self._lock:
            self._cache.clear()

    @property
    def db(self):
        return get_db(self.settings, create=False)  # answering only reads

    def partitions(self) -> dict[str, list[str]]:
        return self._cached("partitions", 60, lambda: self.platform.partitions_by_category(self.db))

    def version_map(self) -> dict:
        """
        {"categories": {category: version}, "spans": {category: [versions]}, "latest": "3.12",
         "versions": {version: [categories]}}

        A category has one version (arangodb312), several (arangodbhistory: release notes
        of 3.0 - 3.9, listed in "spans"), or none (cdp, internal, roadmap).
        """

        def compute():
            rows = list(
                self.db.aql.execute(
                    """FOR d IN arlo_documents FILTER d.status == 'loaded'
                         COLLECT category = d.category, version = d.version, lifecycle = d.lifecycle,
                                 status = d.extra["Release status"] WITH COUNT INTO n
                         RETURN {category, version, lifecycle, status, n}"""
                )
            )
            # A category is "versioned" only when all its documents share one version
            # (arangodb312 ...). Mixed or unversioned categories (cdp, internal, roadmap)
            # are searched for every question.
            per_category: dict[str, set[str]] = {}
            latest = ""
            for row in rows:
                per_category.setdefault(row["category"], set()).add(row["version"] or "")
                if row["version"] and str(row.get("status") or "").startswith("current stable"):
                    latest = row["version"]
            categories, spans, versions = {}, {}, {}
            for category, found in per_category.items():
                version = next(iter(found)) if len(found) == 1 else ""
                categories[category] = version
                if version:
                    versions.setdefault(version, set()).add(category)
                elif "" not in found:
                    # Every document has a version, but not the same one.
                    spans[category] = sorted(found, key=_version_key)
                    for v in found:
                        versions.setdefault(v, set()).add(category)
            if not latest:
                released = [v for v in versions if not v.endswith("x")]
                latest = max(released, key=_version_key) if released else ""
            product, current = self.current_release()
            if current in versions:  # its documentation is loaded: the default for questions without a version
                latest = current
            return {"categories": categories, "spans": spans, "latest": latest,
                    "current": current or latest, "product": product,
                    "versions": {k: sorted(v) for k, v in versions.items()}}

        return self._cached("versions", 60, compute)

    def catalogs(self) -> dict:
        """The products in sources.yaml (the first is the main one), each with its release lines in order."""
        from .registry import load_registry
        from .versions import load_catalogs

        return self._cached("catalogs", 60, lambda: load_catalogs(
            self.db, load_registry(self.settings.sources_file).products))

    def current_release(self) -> tuple[str, str]:
        """
        (name, release line) of the main product's current stable release: the `current` setting,
        or with "auto" the newest released line in the release history. ("", "") when unknown.
        """
        catalogs = self.catalogs()
        if not catalogs:
            return "", ""
        main = next(iter(catalogs.values()))
        return main.product.name, main.current

    def earlier_docs(self, product: str, lines: list[str]):
        """mentioned_in() over the local documentation of these release lines (None: none on disk)."""
        from .corpus import Corpus
        from .facts import mentioned_in

        def compute():
            corpus = Corpus(self.settings.corpus_dir)
            wanted = set(lines)
            parts = []
            for doc_id, meta in corpus.documents.items():
                if meta.get("product") == product and meta.get("version") in wanted:
                    try:
                        parts.append(corpus.read_text(doc_id).lower())
                    except OSError:
                        pass
            return mentioned_in("\n".join(parts)) if parts else None

        key = f"earlier:{product}:{','.join(lines)}"
        seen = self._cached(key, 600, compute)
        if seen is None:  # nothing on disk yet (still being restored): ask again next time
            with self._lock:
                self._cache.pop(key, None)
        return seen

    def live_sources(self) -> list:
        """The enabled live sources (type mcp), with on/off from the admin page."""
        from .registry import load_registry

        def compute():
            try:
                db = self.db
            except Exception:  # noqa: BLE001 - the file still answers
                db = None
            return load_registry(self.settings.sources_file, db).live()

        return self._cached("live_sources", 60, compute)

    def understand(self, question: str):
        from .understand import understand

        return understand(question, self.catalogs(), self.settings, live=self.live_sources())

    def apply_scope(self, choice: VersionChoice, u, version: str | None) -> None:
        """The understood version scope: which versions' docs to search, and what to tell the model."""
        choice.understanding = u.as_dict()
        catalogs = self.catalogs()
        catalog = catalogs.get(u.product)
        if not catalog:
            return
        name = catalog.product.name
        main = u.product == next(iter(catalogs))
        docs = set(self.version_map()["versions"]) if main else set()
        span = f"{u.lines[0]} to {u.lines[-1]}" if len(u.lines) > 1 else (u.lines[0] if u.lines else "")
        if u.scope == "previous" and u.anchor:
            choice.notes.append(f"The question compares {name} {u.anchor} with all earlier release lines"
                                + (f" ({span})." if span else " (none recorded)."))
        elif u.scope == "future":
            choice.notes.append(
                f"The question is about unreleased {name} versions (the roadmap): "
                + (", ".join(u.lines) if u.lines else "none recorded")
                + f". The current release is {catalog.current}. Present planned work as plans, not commitments.")
        elif u.scope in ("since", "range") and u.lines:
            choice.notes.append(f"The question covers {name} release lines {span}.")
        if version or not docs:
            return  # a version picked in the UI wins; other products' docs are not per version
        wanted = {"previous": [u.anchor], "future": u.lines, "since": [u.anchor, catalog.current],
                  "range": [u.anchor, u.end], "current": [catalog.current]}.get(u.scope, [])
        add = [v for v in wanted if v and v in docs and v not in choice.used]
        if add:
            if choice.default:
                choice.used, choice.default = [], False
            choice.used += add

    # ------------------------------------------------------------------ version handling
    def choose_versions(self, question: str, version: str | None = None) -> VersionChoice:
        vm = self.version_map()
        known = vm["versions"]
        asked = []
        if version:
            asked = [version.strip()]
        else:
            for major, minor, _patch in VERSION_RE.findall(question):
                asked.append(f"{major}.{minor.lower()}")
        choice = VersionChoice(asked=list(dict.fromkeys(asked)))
        for v in choice.asked:
            match = v if v in known else f"{v.split('.')[0]}.x" if f"{v.split('.')[0]}.x" in known else None
            if match:
                choice.used.append(match)
            else:
                choice.missing.append(v)
        if not choice.used:
            choice.default = not choice.asked
            if vm["latest"]:
                choice.used = [vm["latest"]]
        choice.used = list(dict.fromkeys(choice.used))
        return choice

    def partition_ids_for(self, choice: VersionChoice) -> list[str] | None:
        vm = self.version_map()
        partitions = self.partitions()
        if not partitions:
            return None
        wanted = [c for c in vm["categories"] if _matches(vm, c, choice.used) or _unversioned(vm, c)]
        ids = [p for c in wanted for p in partitions.get(c, [])]
        return ids or None

    def instructions(self, choice: VersionChoice, facts: list[str], extra: str = "", question: str = "") -> str:
        from .facts import products_in

        vm = self.version_map()
        product, current = vm.get("product", ""), vm.get("current", "")

        if choice.default and products_in(question) == ["cdp"]:
            rule = (
                "The question is about the Arango Contextual Data Platform (CDP). Its releases (such as 4.3.0) are "
                "numbered separately from ArangoDB's: answer for the current CDP release, and name an ArangoDB "
                "version only if the question asks about the database itself."
            )
        elif choice.default and choice.used:
            rule = (
                f"No version was named, so answer for the latest stable release, {product + ' ' if product else ''}"
                f"{choice.used[0]}. Mention it when behaviour differs in other versions."
            )
        elif choice.used:
            rule = f"The question is about version {', '.join(choice.used)}. Prefer sources for that version."
            if current:
                rule += f" The current stable release of {product or 'the product'} is {current}."
                catalog = next(iter(self.catalogs().values()), None)
                unreleased = [v for v in choice.used if catalog and catalog.is_future(v)]
                if unreleased:
                    rule += f" {', '.join(unreleased)} {'is' if len(unreleased) == 1 else 'are'} in development (planned, not released)."
            if choice.missing:
                rule += (
                    f" Arlo has no full documentation for {', '.join(choice.missing)}; rely on the release notes "
                    "and the feature timeline below for it, and say so."
                )
        else:
            rule = "Answer for the latest release unless the question names a version."
        if choice.notes:
            rule += " " + " ".join(choice.notes)
        text = BASE_INSTRUCTIONS.format(version_rule=rule)
        if facts:
            text += ("\n\nFacts from Arlo's feature timeline, release history and capability graph (built from release notes, "
                     "reference data and CHANGELOGs; authoritative for release dates, counts, and which version added, "
                     "deprecated or removed something). Answer from these facts first and state them exactly (an exact "
                     "release such as 3.12.1 with its date, not only its release line); the documents add detail. When "
                     "the documents are less specific or disagree, the facts win. Cite them as \"Arlo release history\" "
                     "or \"Arlo feature timeline\"; lines starting with \"Docs:\" are the documentation's own version markers:\n")
            text += "\n".join(f"- {f}" for f in facts)
        if extra:
            text += "\n\n" + extra
        return text

    # ------------------------------------------------------------------ asking
    def strategies(self) -> dict[str, str]:
        from .registry import load_registry

        return self._cached("strategies", 60, lambda: {
            name: c.strategy for name, c in load_registry(self.settings.sources_file).categories.items()
        })

    def route(self, question: str, choice: VersionChoice, mode: str | None) -> Route:
        """
        Choose the categories and the search mode.

        Graph categories (FullGraphRAG) answer best in local mode, which searches entities.
        Embeddings-only categories (VectorRAG) have no entities, so local mode finds nothing
        there; they are searched alone, in unified mode (chunk search), so near-identical
        pages of other versions cannot crowd them out.
        """
        vm, parts, strategy = self.version_map(), self.partitions(), self.strategies()
        loaded = [c for c in vm["categories"] if parts.get(c)]
        vector = {c for c in loaded if strategy.get(c) == "VectorRAG"}
        if not loaded:
            return Route([], None, mode or self.settings.query_mode, "nothing loaded: search everything")
        if AMP_RE.search(question) and "amp" in loaded and not choice.asked:
            categories, reason = ["amp"], "question about the managed platform"
        else:
            versioned = [c for c in loaded if _matches(vm, c, choice.used)]
            if versioned and all(c in vector for c in versioned):
                categories, reason = versioned, f"embeddings-only docs for {', '.join(choice.used)}, searched alone"
            else:
                unversioned = [c for c in loaded if _unversioned(vm, c) and c not in vector]
                categories, reason = versioned + unversioned, "knowledge-graph categories"
        if categories and all(c in vector for c in categories):
            mode = "unified"
        ids = [p for c in categories for p in parts.get(c, [])]
        return Route(categories, ids or None, mode or self.settings.query_mode, reason)

    def resolve_latest(self, question: str) -> str:
        """
        Name the latest stable release where the question only describes it ("what changed between
        4.x and the current stable version?" -> "... the current stable version (3.12)"), so the
        version choice, the feature-timeline facts and the model all see the version itself.
        CDP questions keep their wording: CDP releases are numbered separately.
        """
        from .facts import products_in

        current = self.version_map().get("current")
        if not current or products_in(question) == ["cdp"]:
            return question
        return LATEST_RE.sub(lambda m: f"{m.group(0)} ({current})", question, count=1)

    def prepare(self, question: str, version: str | None, mode: str | None = None):
        question = self.resolve_latest(question)
        u = self.understand(question)
        choice = self.choose_versions(question, version)
        self.apply_scope(choice, u, version)
        names = {key: c.product.short for key, c in self.catalogs().items()}
        facts = timeline_facts(self.db, question, product_names=names)
        for extra in (release_facts, range_facts, capability_facts):
            try:
                facts += extra(self.db, question)
            except Exception:  # a fact source must never break answering
                pass
        catalog = self.catalogs().get(u.product)
        if catalog and not (u.scope == "range" and any(f.startswith("Feature timeline,") for f in facts)):
            try:
                seen = self.earlier_docs(u.product, u.lines) if u.scope == "previous" else None
                facts += scope_facts(self.db, question, u, catalog.product.name, seen_before=seen)
            except Exception:
                pass
        try:
            facts += marker_facts(self.settings.corpus_dir, question)
        except Exception:
            pass
        try:
            facts += versions_page_facts(self.settings.corpus_dir, question)
        except Exception:
            pass
        route = self.route(question, choice, mode)
        if route.categories == ["amp"]:
            choice = VersionChoice()  # the managed platform has no ArangoDB version of its own
        route.live = u.live_sources()
        route.live_only = bool(route.live) and u.docs < 0.5
        if route.live:
            route.reason = f"live: {', '.join(route.live)}" + ("" if route.live_only else f"; {route.reason}")
        return question, choice, facts, route

    def live_labels(self, names: list[str]) -> list[str]:
        labels = {s.name: s.options.get("label") or s.name for s in self.live_sources()}
        return [labels.get(n, n) for n in names]

    def investigate(self, question: str, route: Route):
        """Ask the live sources the route names (live.py)."""
        from .live import investigate

        sources = [s for s in self.live_sources() if s.name in route.live]
        return investigate(question, sources, self.settings, answer_alone=route.live_only)

    @staticmethod
    def live_extra(findings) -> str:
        """The live findings, for the documents' answer."""
        if not findings or not findings.answer:
            return ""
        return ("Live data from company systems (Jira and others), fetched for this question just now. It is "
                "authoritative for counts, statuses and people; state it exactly, keep its search (JQL) and links, and "
                "cite it as \"live Jira data\":\n" + findings.answer)

    @staticmethod
    def live_failed(findings, route: Route) -> str:
        reason = findings.error or "no answer"
        return (f"Arlo could not get an answer from {', '.join(route.live)}: {reason}\n\n"
                "The question needs live data that the documentation does not hold.")

    def ask(self, question: str, version: str | None = None, mode: str | None = None, style: str = "") -> dict:
        question = question.strip()
        if not question:
            raise ValueError("Empty question")
        original = question
        question, choice, facts, route = self.prepare(question, version, mode)
        findings = self.investigate(original, route) if route.live else None
        if route.live_only:
            text = findings.answer or self.live_failed(findings, route)
            return self._finish(original, text, None, None, choice, facts, route, findings)
        extra = "\n\n".join(x for x in (style, self.live_extra(findings)) if x)
        answer = self.platform.ask(question, route.mode, self.instructions(choice, facts, extra, question), route.partition_ids)
        return self._finish(original, answer["answer"], answer["metadata"], answer["run_id"], choice, facts, route, findings)

    def ask_stream(self, question: str, version: str | None = None, mode: str | None = None, style: str = "") -> Iterator[dict]:
        question = question.strip()
        if not question:
            raise ValueError("Empty question")
        original = question
        question, choice, facts, route = self.prepare(question, version, mode)
        yield {"type": "context", "version": {} if route.live_only else choice.__dict__,
               "timeline": [] if route.live_only else facts, "route": route.__dict__ | {"partition_ids": None}}
        findings = None
        if route.live:
            yield {"type": "progress", "text": f"Asking {', '.join(self.live_labels(route.live))}…"}
            findings = self.investigate(original, route)
        if route.live_only:
            text = findings.answer or self.live_failed(findings, route)
            yield {"type": "delta", "text": text}
            yield {"type": "final", **self._finish(original, text, None, None, choice, facts, route, findings)}
            return
        extra = "\n\n".join(x for x in (style, self.live_extra(findings)) if x)
        text = ""
        for chunk in self.platform.ask_stream(question, route.mode, self.instructions(choice, facts, extra, question), route.partition_ids):
            if "delta" in chunk:
                text += chunk["delta"]
                yield {"type": "delta", "text": chunk["delta"]}
            elif "progress" in chunk:
                yield {"type": "progress", "text": chunk["progress"]}
            elif "final" in chunk:
                final = chunk["final"] or text
                yield {"type": "final", **self._finish(original, final, chunk.get("metadata"), chunk.get("run_id"), choice, facts, route, findings)}

    def _finish(self, question, answer, metadata, run_id, choice: VersionChoice, facts, route: Route, findings=None) -> dict:
        docs_found = not route.live_only
        if findings and findings.answer and NO_DATA_RE.match(answer or ""):
            answer, docs_found = findings.answer, False  # the documents found nothing: the live answer stands alone
        docs = self.sources_for(answer, metadata, question) if docs_found else []
        live = findings.sources if findings else []
        return {
            "question": question,
            "answer": answer,
            "sources": live + docs,
            "live": {"sources": self.live_labels(route.live), "calls": findings.calls, "error": findings.error}
                    if findings else None,
            # an answer from live data alone: no documentation version or release facts behind it
            "version": choice.__dict__ if docs_found or not findings else {},
            "timeline": facts if docs_found or not findings else [],
            "mode": route.mode,
            "categories": route.categories,
            "route": route.reason,
            "run_id": run_id,
        }

    # ------------------------------------------------------------------ sources
    def sources_for(self, answer: str, metadata, question: str = "") -> list[dict]:
        """Arlo documents behind an answer: the retriever's citations, in citation order, then URLs in the text."""
        urls: list[str] = []
        files: list[str] = []
        snippets: dict[str, str] = {}  # url or file name -> the cited passage (search-result style pages)
        mapping = (metadata or {}).get("citation_mapping") if isinstance(metadata, dict) else None
        if isinstance(mapping, dict):
            for _key, cited in sorted(mapping.items(), key=lambda kv: int(kv[0]) if str(kv[0]).isdigit() else 999):
                if isinstance(cited, dict):
                    content = cited.get("content") or ""
                    if cited.get("citable_url"):
                        urls.append(cited["citable_url"])
                        snippets.setdefault(cited["citable_url"], snippet(content, question=question))
                    # No URL (internal documents): the chunk's text starts with our header, find the file by title.
                    elif content:
                        for name in FILE_RE.findall(content[:400]):
                            files.append(name)
                            snippets.setdefault(name, snippet(content, question=question))
        urls.extend(u.rstrip(".,;:") for u in URL_RE.findall(answer or ""))
        urls = list(dict.fromkeys(urls))
        files = list(dict.fromkeys(files))
        if not urls and not files:
            return []
        keys = list(dict.fromkeys(m for u in urls for m in DOC_LINK_RE.findall(u)))
        rows = self.db.aql.execute(
            """FOR d IN arlo_documents
                 FILTER d.url IN @urls OR d.file_name IN @files OR d._key IN @keys
                 RETURN KEEP(d, "doc_id", "title", "url", "version", "product", "lifecycle",
                             "last_modified", "category", "internal", "extra", "file_name")""",
            bind_vars={"urls": urls, "files": files, "keys": keys},
        )
        found = {r["url"] or r["doc_id"]: r for r in rows}
        for r in found.values():
            text = snippets.get(r["url"] or "") or snippets.get(r.get("file_name") or "")
            if text:
                r["snippet"] = text
        ordered = [found[u] for u in urls if u in found]
        for r in found.values():  # Arlo document links for internal documents
            if not r["url"]:
                r["url"] = f"{self.settings.public_url}/doc/{key_for(r['doc_id'])}"
        ordered += [r for r in found.values() if r not in ordered]
        return ordered[:12]

    # ------------------------------------------------------------------ documents
    def get_document(self, ident: str, max_chars: int = 60000) -> dict | None:
        db = self.db
        record = db.collection("arlo_documents").get(key_for(ident)) or db.collection("arlo_documents").get(ident)
        if not record:
            rows = list(
                db.aql.execute(
                    "FOR d IN arlo_documents FILTER d.url == @x OR d.file_name == @x OR d.doc_id == @x LIMIT 1 RETURN d",
                    bind_vars={"x": ident},
                )
            )
            record = rows[0] if rows else None
        if not record:
            return None
        text = ""
        path = self.settings.corpus_dir / record.get("source", "") / record.get("file_name", "")
        if path.is_file():
            text = path.read_text(encoding="utf-8")
        else:  # running somewhere without the corpus folder: read it from the graph
            col = self.platform.collection("Documents")
            if db.has_collection(col):
                rows = list(db.aql.execute(f"FOR d IN {col} FILTER d.file_name == @f LIMIT 1 RETURN d.content",
                                           bind_vars={"f": record.get("file_name")}))
                text = rows[0] if rows else ""
        clean = {k: v for k, v in record.items() if not k.startswith("_")}
        clean["text"] = text[:max_chars]
        clean["truncated"] = len(text) > max_chars
        return clean

    def find_documents(self, query: str, version: str | None = None, limit: int = 20) -> list[dict]:
        words = [w for w in re.findall(r"[A-Za-z0-9_.-]{2,}", query.lower())][:6]
        if not words:
            return []
        return list(
            self.db.aql.execute(
                """FOR d IN arlo_documents
                     FILTER d.status == 'loaded'
                     FILTER @version == null OR d.version == @version OR d.version == ''
                     LET hay = LOWER(CONCAT(d.title, " ", d.url, " ", d.section))
                     LET score = SUM(FOR w IN @words RETURN CONTAINS(hay, w) ? 1 : 0)
                     FILTER score > 0
                     SORT score DESC, d.title
                     LIMIT @limit
                     RETURN KEEP(d, "doc_id", "title", "url", "version", "category", "last_modified", "lifecycle")""",
                bind_vars={"words": words, "version": version, "limit": limit},
            )
        )


def _matches(vm: dict, category: str, versions: list[str]) -> bool:
    """The category holds documents of one of these versions."""
    own = vm["categories"].get(category)
    return bool(own and own in versions) or any(v in vm.get("spans", {}).get(category, []) for v in versions)


def _unversioned(vm: dict, category: str) -> bool:
    return not vm["categories"].get(category) and category not in vm.get("spans", {})


_version_key = version_key


_service: QueryService | None = None


def get_service() -> QueryService:
    global _service
    if _service is None:
        _service = QueryService()
    return _service
