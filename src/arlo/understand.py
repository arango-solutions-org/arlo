"""
Understanding a question before searching: what kind of question it is, which product it
is about, and which versions it covers, as a scope over the product's release lines.

    u = understand(question, catalogs, settings)
    u.intent    changes | release_info | roadmap | how_to | explain | other
    u.product   a product key from config/sources.yaml, or "" (none / several)
    u.scope     exact | previous | since | future | current | range | all | none
    u.anchor    the release line the scope is relative to ("3.12"), u.end for a range
    u.lines     the release lines the scope covers, oldest first (versions.Catalog)
    u.live      {live source name: probability the question needs it} (registry type mcp)
    u.docs      probability the documents and release history can answer it

Two ways, chosen by ARLO_UNDERSTANDING:
  decisions  OpenAI's Decisions API: choice questions answered in one call (~1 s, input
             tokens only). The choices are built from the configuration and the release
             history (the products, their release lines), so nothing is product-specific here.
  rules      text patterns; also the fallback when the Decisions call fails.

A new kind of question (people and owners, customers) is a new intent plus what answers
it; the version scope stays as it is.

Live sources (Jira, ...) are routed in the same call: one predicate per enabled live source,
from its `use_for` text, plus one for the documents. The rules use the source's `keywords`.
"""
from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from datetime import date

from .versions import Catalog

INTENTS = {
    "changes": "What was added, changed, deprecated or removed in a version or between versions; what is new; "
               "what one version has that others do not.",
    "release_info": "Releases themselves: which version is current or latest, release dates, version history, "
                    "support or end of life.",
    "roadmap": "Planned or upcoming work: the roadmap, future releases, what is coming next, features in development.",
    "how_to": "How to do, configure, use, migrate or fix something.",
    "explain": "What something is or how it works, or a comparison of features or concepts.",
    "other": "Anything else.",
}
SCOPES = {
    "exact": "Only the version(s) the question names.",
    "previous": "The versions before the named one (e.g. 'that no previous version had', 'in earlier versions').",
    "since": "The versions after the named one, up to the current release ('since 3.10', 'after 3.11').",
    "future": "Unreleased versions after the current release: the roadmap, upcoming or planned releases.",
    "current": "The current (latest stable) release, without naming its number.",
    "range": "The versions between two named or implied versions ('between 3.11 and 3.12', 'from X to the current').",
    "all": "Every version (the whole history).",
    "none": "No particular version.",
}

# Rules (and the fallback): versions as written, and words that set the scope.
VERSION_RE = re.compile(r"(?<![\w.-])(?:v(?:ersion)?\s*)?(\d{1,2})\.(\d{1,2}|x)(?:\.(\d{1,3}))?\b", re.I)
CURRENT_RE = re.compile(r"\b(?:current|latest|newest|most\s+recent)(?:\s+stable)?\s+(?:\w+\s+)?(?:version|release)\b"
                        r"|\bthe\s+stable\s+(?:version|release)\b", re.I)
PREVIOUS_RE = re.compile(r"\b(?:previous|earlier|older|prior)\s+(?:\w+\s+)?(?:versions?|releases?)\b"
                         r"|\bbefore\s+(?:v(?:ersion)?\s*)?\d", re.I)
FUTURE_RE = re.compile(r"\b(?:roadmap|upcoming|future|planned|coming\s+(?:soon|next|up)|in\s+development"
                       r"|next\s+(?:major\s+|minor\s+)?(?:version|release))\b", re.I)
SINCE_RE = re.compile(r"\b(?:since|after)\s+(?:v(?:ersion)?\s*)?\d", re.I)
RANGE_RE = re.compile(r"\b(?:between|from)\b.*\b(?:and|to)\b", re.I)
CHANGES_RE = re.compile(r"\b(?:changed?|changes|new|added|introduced|removed|deprecated|difference|differ|"
                        r"compare|have that|had)\b", re.I)
RELEASE_RE = re.compile(r"\b(?:released?|release date|when was|end of life|eol|supported)\b", re.I)
HOW_RE = re.compile(r"^\s*(?:how\s+(?:do|can|to|should)|what(?:'s| is) the (?:best )?way)\b", re.I)


@dataclass
class Understanding:
    intent: str = "other"
    product: str = ""
    scope: str = "none"
    anchor: str = ""
    end: str = ""
    lines: list[str] = field(default_factory=list)
    explicit: list[str] = field(default_factory=list)  # release lines written in the question
    source: str = "rules"
    confidence: dict = field(default_factory=dict)
    live: dict = field(default_factory=dict)  # live source name -> probability the question needs it
    docs: float = 1.0  # probability the documents / release history can answer it

    def live_sources(self, threshold: float = 0.5) -> list[str]:
        return [name for name, p in self.live.items() if p >= threshold]

    def as_dict(self) -> dict:
        return asdict(self)


def understand(question: str, catalogs: dict[str, Catalog], settings, today: str | None = None,
               live: list | None = None) -> Understanding:
    """`live`: the enabled live sources (registry.Source, type mcp) the question may need."""
    main = next(iter(catalogs), "")
    live = live or []
    u = None
    if settings.understanding == "decisions" and settings.openai_api_key and catalogs:
        try:
            u = _decide(question, catalogs, settings, today, live)
        except Exception:  # noqa: BLE001 - the rules still answer
            u = None
    if u is None:
        u = _rules(question, catalogs)
        _live_rules(u, question, live)
    if not u.product and u.scope != "none":
        u.product = main  # a version scope without a product named: the main product's versions
    catalog = catalogs.get(u.product or main)
    if catalog:
        _resolve(u, catalog)
    return u


# ---------------------------------------------------------------------------- shared
def _explicit(question: str, catalog: Catalog | None) -> list[str]:
    found = []
    for major, minor, _patch in VERSION_RE.findall(question):
        version = f"{major}.{minor.lower()}"
        line = catalog.line_of(version) if catalog else version
        if line:  # only release lines the product has ("1.5 GB" is not a version)
            found.append(line)
    return list(dict.fromkeys(found))


def _resolve(u: Understanding, catalog: Catalog) -> None:
    """Anchor and end as release lines of the catalog; the lines the scope covers."""
    if u.anchor == "current" or (not u.anchor and u.scope == "current"):
        u.anchor = catalog.current
    if u.end == "current":
        u.end = catalog.current
    if u.scope == "previous" and u.anchor:
        u.lines = catalog.previous(u.anchor)
    elif u.scope == "since" and u.anchor:
        u.lines = catalog.since(u.anchor)
    elif u.scope == "future":
        u.lines = catalog.future()
    elif u.scope == "range" and u.anchor and u.end:
        u.lines = catalog.between(u.anchor, u.end)
    elif u.scope == "all":
        u.lines = list(catalog.lines)
    elif u.scope in ("exact", "current") and u.anchor:
        u.lines = [u.anchor]


# ---------------------------------------------------------------------------- rules
def _product_rules(question: str, catalogs: dict[str, Catalog]) -> str:
    hits = []
    for key, catalog in catalogs.items():
        names = {key, catalog.product.name}
        names |= set(re.findall(r"\(([^)]+)\)", catalog.product.name))  # "Arango ... Platform (CDP)" -> CDP
        names = {re.sub(r"\s*\([^)]*\)", "", n).strip() for n in names} | names
        if any(n and re.search(r"(?<!\w)" + re.escape(n) + r"(?!\w)", question, re.I) for n in names):
            hits.append(key)
    return hits[0] if len(hits) == 1 else ""


def _rules(question: str, catalogs: dict[str, Catalog]) -> Understanding:
    product = _product_rules(question, catalogs)
    catalog = catalogs.get(product or next(iter(catalogs), ""))
    explicit = _explicit(question, catalog)
    u = Understanding(product=product, explicit=explicit, source="rules")
    current = bool(CURRENT_RE.search(question))
    if FUTURE_RE.search(question):
        u.intent, u.scope = "roadmap", "future"
    elif CHANGES_RE.search(question):
        u.intent = "changes"
    elif RELEASE_RE.search(question) or current:
        u.intent = "release_info"
    elif HOW_RE.search(question):
        u.intent = "how_to"
    if u.scope == "none":
        named = explicit + (["current"] if current else [])
        if len(named) >= 2 and RANGE_RE.search(question):
            u.scope, u.anchor, u.end = "range", named[0], named[1]
        elif named and PREVIOUS_RE.search(question):
            u.scope, u.anchor = "previous", named[0]
        elif named and SINCE_RE.search(question):
            u.scope, u.anchor = "since", named[0]
        elif current and not explicit:
            u.scope, u.anchor = "current", "current"
        elif named:
            u.scope, u.anchor = "exact", named[0]
            if len(named) > 1:
                u.end = named[1]
    return u


def _live_rules(u: Understanding, question: str, live: list) -> None:
    for source in live:
        words = source.options.get("keywords") or []
        hit = any(re.search(r"(?<!\w)" + w + r"(?!\w)", question, re.I) for w in words)
        u.live[source.name] = 0.9 if hit else 0.0
    if u.live_sources():
        u.docs = 0.5  # unknown: ask both


# ---------------------------------------------------------------------------- decisions
def _choices(spec: dict[str, str]) -> list[dict]:
    return [{"value": k, "description": d} for k, d in spec.items()]


DOCS_PREDICATE = ("The answer can be found in product documentation, release notes, the release history, product "
                  "plans or the roadmap of ArangoDB and the Arango Contextual Data Platform (features, how-tos, "
                  "versions), without live data from a work-tracking or other company system.")


def _live_predicate(source) -> str:
    use_for = source.options.get("use_for") or source.description
    return (f"Answering this question needs live data from {source.options.get('label') or source.name}: {use_for} "
            "(true only if that system holds the answer, not the product documentation).")


def _decide(question: str, catalogs: dict[str, Catalog], settings, today: str | None, live: list) -> Understanding:
    from openai import OpenAI

    main = next(iter(catalogs))
    products = {key: f"{c.product.name}" for key, c in catalogs.items()}
    products["none"] = "No particular product, or several."
    versions: dict[str, str] = {"current": "The current stable release, named without its number.",
                                "none": "No version."}
    for key, c in catalogs.items():
        for line in c.lines:
            state = "current release" if line == c.current else "unreleased" if c.is_future(line) else "released"
            versions[f"{key} {line}"] = f"{c.product.name} {line} ({state})"
    context = "Today is {}. ".format(today or date.today().isoformat()) + " ".join(
        f"{c.product.name}: current release {c.current or 'unknown'}"
        + (f", unreleased lines {', '.join(c.future())}" if c.future() else "") + "."
        for c in catalogs.values()
    )
    questions = [
        {"type": "choice", "name": "intent", "instructions": "What kind of question is this?",
         "choices": _choices(INTENTS)},
        {"type": "choice", "name": "product", "instructions": "Which product is the question about?",
         "choices": _choices(products)},
        {"type": "choice", "name": "scope",
         "instructions": "Which versions does the question cover? Choose relative to the version it names or implies.",
         "choices": _choices(SCOPES)},
        {"type": "choice", "name": "anchor",
         "instructions": "Which release line does the question name or imply first (the one the scope is relative "
                         "to; for a range, its start)? A patch release counts as its line (3.12.4 is 3.12).",
         "choices": _choices(versions)},
        {"type": "choice", "name": "end",
         "instructions": "For a range between two versions: the release line at its end. Otherwise 'none'.",
         "choices": _choices(versions)},
    ]
    if live:
        questions.append({"type": "predicate", "name": "docs", "instructions": DOCS_PREDICATE})
        questions += [{"type": "predicate", "name": f"live:{s.name}", "instructions": _live_predicate(s)} for s in live]
    client = OpenAI(api_key=settings.openai_api_key, timeout=20)
    decision = client.decisions.create(
        model=settings.decision_model,
        input=[{"role": "developer", "content": context}, {"role": "user", "content": question}],
        questions=questions,
    )
    got = {a.name: a for a in decision.answers if a.type == "choice"}
    predicates = {a.name: round(a.probability, 2) for a in decision.answers if a.type == "predicate"}
    pick = lambda name, default: str(got[name].choice) if name in got else default  # noqa: E731
    product = pick("product", "none")
    u = Understanding(
        intent=pick("intent", "other"),
        product="" if product == "none" else product,
        scope=pick("scope", "none"),
        source="decisions",
        confidence={name: round(a.confidence, 2) for name, a in got.items() if a.confidence is not None},
        live={s.name: predicates.get(f"live:{s.name}", 0.0) for s in live},
        docs=predicates.get("docs", 1.0),
    )
    for name in ("anchor", "end"):
        value = pick(name, "none")
        if value == "none":
            continue
        if value != "current":
            key, _, line = value.partition(" ")
            u.product = u.product or key
            value = line
        setattr(u, name, value)
    catalog = catalogs.get(u.product or main)
    u.explicit = _explicit(question, catalog)
    # A version written in the question wins over the model's reading of it.
    if u.explicit and u.anchor not in u.explicit + ["current"] and u.scope != "future":
        u.anchor = u.explicit[0]
    if u.scope != "range":
        u.end = ""  # only a range has an end
    elif not u.end or u.end == u.anchor:
        # the other end: a second written version, or "the current release" (rewritten as "(3.12)")
        others = [v for v in u.explicit if v != u.anchor]
        u.end = others[0] if others else "current"
    return u
