"""
Capabilities: one arlo_feature_groups node per capability of a product (vector index,
role-based access control, SmartGraphs ...), with an edge to each feature that is
part of it. The timeline's features are fine-grained (an AQL function, a startup
option, a metric); a capability gathers them:

    arlo_feature_groups {_key: "arangodb_vector_index", slug, name, description, product}
      --arlo_feature_group_members--> arlo_features --arlo_feature_events--> arlo_versions

Every feature with a timeline event belongs to exactly one group of its own product;
features that are only named as a replacement ("use X instead") have none. Groups and
memberships are only ever added, so hand-made corrections and extra properties on a
group (such as required_all_demos, set by the demo platform) survive every sync.
update_groups() runs
at the end of every timeline update and only handles features without a group:
  - a product without groups yet: an LLM first proposes the product's capabilities
    from all its feature names, then features are assigned to them;
  - otherwise new features are assigned to the existing groups, and the LLM may add
    a group when none fits.
"""
from __future__ import annotations

import json
import re
from collections.abc import Callable

from .store import key_for

Log = Callable[[str], None]

BATCH = 250
PRODUCT_LABELS = {"arangodb": "ArangoDB (the database)", "cdp": "the Arango Contextual Data Platform (CDP)"}

TAXONOMY_PROMPT = """Below are the named features of {product}, one per line as "kind | name", taken from its
release notes and reference documentation (AQL functions, HTTP APIs, startup options, metrics, services ...).

Group them into the product's capabilities: the units a customer would name when asking "does it have X?" or
"how many capabilities does it have?". Examples: "Vector indexes", "SmartGraphs", "Role-based access control",
"Backup and restore", "AQL graph traversals", "Query result cache". A capability usually covers several features
(its AQL functions, options, metrics and APIs). Aim for {target} capabilities; use "Server configuration (general)"
and "Monitoring (general)" style groups only for features that belong to no specific capability.

Return JSON: {{"groups": [{{"slug": "lower_snake_case_id", "name": "Capability name", "description": "one sentence"}}]}}

FEATURES:
{features}"""

ASSIGN_PROMPT = """Assign each feature of {product} below to the capability it belongs to.

CAPABILITIES (slug: name - description):
{groups}

FEATURES (number | kind | name | note):
{features}

Use an existing slug whenever one fits. Only if none fits, define a new capability (lower_snake_case slug, a
capability a customer would name, not a single option), list it under the "new_groups" key of the answer, and assign
the feature to that capability's own slug. "new_groups" is only the name of that list, never a slug to assign to.
Return JSON: {{"assignments": {{"<number>": "<slug>"}}, "new_groups": [{{"slug": "...", "name": "...", "description": "..."}}]}}
Every number must be assigned."""

# Slugs an LLM uses for "none of these": never a capability (a "New groups" bucket once collected 49 features).
RESERVED_SLUGS = {"new_groups", "new_group", "other", "none", "misc", "miscellaneous", "unknown", "uncategorized"}


def _slug(text: str) -> str:
    return re.sub(r"_+", "_", re.sub(r"[^a-z0-9]+", "_", str(text).lower())).strip("_")[:60] or "other"


def group_key(product: str, slug: str) -> str:
    return f"{product}_{_slug(slug)}"


def _ask(client, model: str, prompt: str) -> dict:
    response = client.chat.completions.create(
        model=model,
        response_format={"type": "json_object"},
        messages=[{"role": "system", "content": "You return only JSON."}, {"role": "user", "content": prompt}],
    )
    try:
        return json.loads(response.choices[0].message.content or "{}")
    except ValueError:
        return {}


def _group_doc(product: str, g: dict) -> dict | None:
    slug = _slug(g.get("slug") or g.get("name") or "")
    name = str(g.get("name") or "").strip()
    if not name or slug in RESERVED_SLUGS:
        return None
    return {"_key": group_key(product, slug), "slug": slug, "name": name[:120],
            "description": str(g.get("description") or "")[:300], "product": product}


def ungrouped_features(db, product: str) -> list[dict]:
    return list(
        db.aql.execute(
            """
            FOR f IN arlo_features
              FILTER f.product == @product
              FILTER LENGTH(FOR g IN 1 INBOUND f arlo_feature_group_members LIMIT 1 RETURN 1) == 0
              FILTER LENGTH(FOR v IN 1 OUTBOUND f arlo_feature_events LIMIT 1 RETURN 1) > 0
              LET note = FIRST(FOR v, e IN 1 OUTBOUND f arlo_feature_events FILTER e.note != "" LIMIT 1 RETURN e.note)
              SORT f.kind, f.name_lower
              RETURN {id: f._id, name: f.name, kind: f.kind, note: note}
            """,
            bind_vars={"product": product},
        )
    )


def update_groups(db, client, model: str, log: Log) -> dict:
    """Put every feature without a capability group into one."""
    summary = {"assigned": 0, "new_groups": 0, "unassigned": 0}
    for product in ("arangodb", "cdp"):
        features = ungrouped_features(db, product)
        if not features:
            continue
        groups = {g["_key"]: g for g in db.aql.execute(
            "FOR g IN arlo_feature_groups FILTER g.product == @p RETURN g", bind_vars={"p": product})}
        log(f"   capabilities: grouping {len(features)} {product} features ({len(groups)} groups so far) ...")
        if not groups:
            target = "between 150 and 300" if len(features) > 1000 else "between 10 and 60"
            lines = "\n".join(f"{f['kind']} | {f['name']}" for f in features)
            data = _ask(client, model, TAXONOMY_PROMPT.format(product=PRODUCT_LABELS[product], target=target, features=lines))
            for g in data.get("groups", []):
                doc = _group_doc(product, g)
                if doc:
                    groups[doc["_key"]] = doc
            db.collection("arlo_feature_groups").insert_many(list(groups.values()), overwrite_mode="ignore")
            summary["new_groups"] += len(groups)
            log(f"   capabilities: {len(groups)} {product} capabilities proposed")
        for attempt in range(2):  # a second pass for features a batch left out
            features = ungrouped_features(db, product) if attempt else features
            for i in range(0, len(features), BATCH):
                assigned, added = _assign(db, client, model, product, features[i : i + BATCH], groups)
                summary["assigned"] += assigned
                summary["new_groups"] += added
            if not features:
                break
        summary["unassigned"] += len(ungrouped_features(db, product))
    if summary["assigned"] or summary["unassigned"]:
        log(f"   capabilities: {summary['assigned']} features assigned, {summary['new_groups']} new groups, "
            f"{summary['unassigned']} left without a group")
    return summary


def _assign(db, client, model: str, product: str, batch: list[dict], groups: dict[str, dict]) -> tuple[int, int]:
    group_lines = "\n".join(f"{g['slug']}: {g['name']} - {g.get('description', '')[:90]}" for g in groups.values())
    feature_lines = "\n".join(
        f"{n} | {f['kind']} | {f['name']} | {(f.get('note') or '')[:90]}" for n, f in enumerate(batch, 1))
    data = _ask(client, model, ASSIGN_PROMPT.format(product=PRODUCT_LABELS[product], groups=group_lines, features=feature_lines))
    proposed = {}
    for g in data.get("new_groups", []) or []:
        doc = _group_doc(product, g)
        if doc and doc["_key"] not in groups:
            proposed[doc["_key"]] = doc
    added = 0
    edges = []
    for number, slug in (data.get("assignments") or {}).items():
        if not str(number).isdigit() or not 1 <= int(number) <= len(batch):
            continue
        key = group_key(product, slug)
        if key in proposed:  # a new group is stored only once a feature is assigned to it: no empty groups
            groups[key] = proposed.pop(key)
            db.collection("arlo_feature_groups").insert(groups[key], overwrite_mode="ignore")
            added += 1
        if key not in groups:
            continue
        feature_id = batch[int(number) - 1]["id"]
        group_id = f"arlo_feature_groups/{key}"
        edges.append({"_key": key_for(f"{group_id}>{feature_id}"), "_from": group_id, "_to": feature_id})
    if edges:
        db.collection("arlo_feature_group_members").insert_many(edges, overwrite_mode="ignore")
    return len(edges), added


# ---------------------------------------------------------------------------- reading
CAPABILITIES_QUERY = """
FOR g IN arlo_feature_groups
  FILTER g.product == @product
  LET members = (
    FOR f IN 1 OUTBOUND g arlo_feature_group_members
      LET events = (FOR v, e IN 1 OUTBOUND f arlo_feature_events
                      FILTER v.order != null SORT v.order, v.prerelease DESC
                      RETURN {event: e.event, order: v.order, version: v.name, prerelease: v.prerelease})
      LET first = FIRST(FOR e IN events FILTER e.event == "introduced" RETURN e)
      // A feature first seen in a pre-release dates from the first final release after it.
      LET release = first == null OR !first.prerelease ? first : FIRST(
        FOR v IN arlo_versions
          FILTER v.product == g.product AND !v.prerelease AND v.name != v.line AND v.order >= first.order
          SORT v.order LIMIT 1 RETURN {version: v.name, order: v.order})
      LET last = LAST(events)
      RETURN {removed: last.event == "removed", since: release.version, since_order: release.order}
  )
  FILTER LENGTH(members) > 0
  LET current = LENGTH(members[* FILTER !CURRENT.removed]) > 0
  LET since = FIRST(FOR m IN members FILTER m.since_order != null SORT m.since_order RETURN m.since)
  SORT g.name
  RETURN {key: g._key, name: g.name, description: g.description, features: LENGTH(members), current, since}
"""


def capabilities(db, product: str) -> list[dict]:
    """Every capability of a product with its feature count, whether it is still current, and its first version."""
    if not db.has_collection("arlo_feature_groups"):
        return []
    return list(db.aql.execute(CAPABILITIES_QUERY, bind_vars={"product": product}))
