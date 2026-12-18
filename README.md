# Arlo

Ask natural-language questions about **ArangoDB** and the **Arango Contextual Data Platform (CDP)**, answered with
GraphRAG on CDP, from a web page or from Claude (MCP).

Arlo collects the public documentation from source (all versions), release notes, reference data, and optionally
approved internal documents; loads them into CDP with **AutoGraph** (a knowledge graph per product/version) and
answers with the **AutoRAG** retriever. Next to that it keeps exact data the documents only describe:

- a **feature timeline**: when each AQL function, API, startup option, metric or feature was introduced,
  deprecated or removed, so Arlo can answer *"does this work on 3.11?"* and *"it was removed in Y, use Z"*;
- **release history**: every ArangoDB and CDP release with its date (*"what was current in July 2024?"*);
- **capabilities**: the features grouped into the capabilities a customer would name (*"how many capabilities
  does CDP have?"*).

It runs on a laptop, in Docker, or on the data platform itself as a Container Manager service (an App in the
platform's catalog) with its weekly sync built in. See [docs/v1.00_build_plan.md](docs/v1.00_build_plan.md) for the
original plan.

```
 sources ──► collect ──► corpus (+ manifest; state also in the DB) ──► load ──► CDP: File Manager → AutoGraph
 (git, drop folder,       normalise, hash,                                      (Incremental Graph Updates)
  links, Jira, Confluence, change detection                                              │
  Drive, web)                    │                                                       ▼
                                 └──► timeline, release dates, capabilities          AutoRAG retriever
                                      (arlo_timeline graph)                                │
                                                  query service (version filter, exact facts, sources)
                                                    ├── web UI: Ask Arlo, admin (+ weekly sync scheduler)
                                                    └── MCP server ──► Claude Desktop / Claude Code
```

## Quick start (laptop)

You need Python 3.12+, git, and a CDP with the AI Suite (the local platform from
`demos/demo-autograph/0_optional_docker` works: `https://127.0.0.1:8529` through the kubectl port-forward).

```bash
python3 -m venv .venv && .venv/bin/pip install -e ".[dev]"
cp .env.example .env        # then fill in ARANGO_URL, an administrator login, OPENAI_API_KEY
source .venv/bin/activate

arlo setup-user --write-env # create arlo_user (read/write on the Arlo database only) and switch .env to it
arlo collect                # pull the docs into data/corpus (local, free, ~10 s)
arlo load --dry-run         # what would be loaded per category, and how many tokens
arlo sync                   # collect + load into CDP + smoke test + feature timeline
arlo serve                  # http://127.0.0.1:8080/ (Ask Arlo), /admin
arlo ask "Does FULLTEXT() still work in 3.12?"
```

The first full load builds the knowledge graphs and is the long, paid step (see [Costs](#costs)). To try it on a
few documents first, use a throwaway database and project:

```bash
ARLO_DB_NAME=arlodev ARLO_PROJECT=arlodev arlo load --category cdp --max-new 10
ARLO_DB_NAME=arlodev ARLO_PROJECT=arlodev arlo teardown --yes
```

### With Docker

```bash
docker compose up -d --build            # query service + UI + admin on http://localhost:8080
docker compose run --rm sync            # one sync
docker compose run --rm sync status     # any arlo command
```

Compose uses `ARANGO_URL` from `.env`. Inside a container, a `127.0.0.1`/`localhost` URL (the port-forward of a
local platform) is turned into `host.docker.internal`, which reaches the host. `data/` and `config/` are mounted.

The image (`Dockerfile`) is built by GitHub Actions on every push to `main` and published as
`ghcr.io/arango-solutions-org/arlo` (`:latest`, `:sha-<commit>`, and `:<version>` for `v*` tags); see
[.github/workflows/image.yml](.github/workflows/image.yml).

## Run it on the data platform (recommended)

Arlo runs as one long-lived Container Manager service ("bring your own container"), registered as an App:
the web UI at `https://<platform>:8529/_db/arlo/arlo/` (a sign-in page that shows Arlo), the API and MCP under
`https://<platform>:8529/_service/uds/_db/arlo/arlo/`, and the **weekly sync built in**
(Saturday 08:00 UTC (midnight Pacific)). It needs no volume and no Kubernetes access: the corpus state is kept in the `arlo`
database, and each sync runs the latest code from `main`. See **[deploy/byoc/README.md](deploy/byoc/README.md)**:

```bash
deploy/byoc/deploy.sh --dry-run     # the request, secrets masked
deploy/byoc/deploy.sh               # deploy (as ARANGO_ADMIN_USERNAME; the service runs as arlo_user)
```

### Other ways to schedule the sync

Every sync, wherever it runs, restores the newest corpus state from the database first, and a database lock
keeps two syncs (or a sync and an `arlo load`) from overlapping.

| Where | How |
|---|---|
| `arlo serve` anywhere | `ARLO_SYNC_SCHEDULE="0 8 * * 6"` (cron syntax, UTC; the image sets this) |
| a Linux host | cron: `0 8 * * 6 docker run --rm --env-file /path/.env --entrypoint python ghcr.io/arango-solutions-org/arlo -m arlo.bootstrap sync --trigger schedule` |
| Kubernetes with `kubectl` access | the CronJob in [deploy/k8s/arlo-sync.yaml](deploy/k8s/arlo-sync.yaml) ([guide](deploy/k8s/README-sync.md)) |

A missed scheduled run (the service was down) starts about two minutes after the service is back.

## Claude (MCP)

The MCP server runs locally over stdio and calls the query service over HTTP (`ARLO_API_URL`), so it needs no
database or LLM credentials of its own.

**Claude Code**, Arlo on your laptop:

```bash
claude mcp add arlo --env ARLO_API_URL=http://127.0.0.1:8080 -- /path/to/arlo/.venv/bin/arlo mcp
```

**Claude Code**, Arlo on the data platform, **direct** (nothing runs on your laptop): the service serves the same
tools at `/mcp` (MCP streamable HTTP), and `scripts/arlo-mcp-auth.sh` gets Claude Code a platform login token when
it connects and whenever one expires. See [deploy/byoc/README.md](deploy/byoc/README.md#4-claude-code-mcp).

```bash
claude mcp add-json arlo --scope user '{"type": "http",
  "url": "https://<platform>:8529/_service/uds/_db/arlo/arlo/mcp",
  "headersHelper": "/path/to/arlo/scripts/arlo-mcp-auth.sh"}'
```

**Claude Code**, Arlo on the data platform, through a local stdio server (~60 MB per open Claude Code session): the
platform checks a login on every request; `arlo mcp` logs in with the user you give it and renews the token when it
expires.

```bash
claude mcp add arlo \
  -e ARLO_API_URL=https://<platform>:8529/_service/uds/_db/arlo/arlo \
  -e ARLO_API_USERNAME=<platform user> -e ARLO_API_PASSWORD=<password> \
  -- /path/to/arlo/.venv/bin/arlo mcp
```

**Claude Desktop** (`~/Library/Application Support/Claude/claude_desktop_config.json`):

```json
{
  "mcpServers": {
    "arlo": {
      "command": "/path/to/arlo/.venv/bin/arlo",
      "args": ["mcp"],
      "env": { "ARLO_API_URL": "http://127.0.0.1:8080" }
    }
  }
}
```

Tools: `search_arango_docs(question, version?, mode?)`, `get_document(id)`, `find_documents(query, version?)`,
`feature_history(name)`, `list_versions()`.

## How it works

### Sources and the registry (`config/sources.yaml`)

**Products** (`products:`) name what Arlo answers about. The first is the main product: its `current` release line is what "the current stable version" or "the latest release" means in a question, and lines after it are the future ones (unreleased, the roadmap). `current: auto` (the default) takes the newest released line from Arlo's release history (`arlo_versions`); a value such as `"3.12"` pins it. `version_order` sorts the release lines: `numeric_sequential` (3.9 < 3.12), `alpha_sequential` (by name) or `arbitrary` (a `versions:` list, then release dates).

**Understanding a question** (`understand.py`) comes before the search: its intent (changes, release info, roadmap, how-to, explanation), its product, and its **version scope**: exact, previous ("what does 3.12 have that no previous version had?"), since, future ("what's on the roadmap?"), current, or a range. The product's version catalog (`versions.py`) turns the scope into release lines; the scope picks the documentation searched and the feature-timeline facts given to the model (items new in a line are also checked against the earlier lines' documentation). By default this is OpenAI's [Decisions API](https://developers.openai.com/api/docs/guides/decisions) (`ARLO_UNDERSTANDING=decisions`, `ARLO_DECISION_MODEL=gpt-6-luna`: one call of choice questions, ~0.3 s, input tokens only, about $0.00003 a question), whose choices come from the configured products and their release lines; `ARLO_UNDERSTANDING=rules` uses text patterns only, which are also the fallback.

Only sources in the registry are synced; each has an owner and a schedule. A source is one way of loading
(one connector and its credentials), not one topic: all of Confluence is one source, its spaces and pages are
entries in it, each with its own category and filters. A document that moves between sources keeps its file
and is not reloaded. Types:

| Type | What | Change detection |
|---|---|---|
| `git` | Markdown in a repository, split into **sections** (path → product, version, category). `flavor: hugo` cleans Hugo shortcodes and expands reference tables (startup options, metrics, error codes, optimizer rules). | commits since the last sync (`git diff`, including pages built from changed data files), then the change key |
| `dropfolder` | PDFs, Word, Markdown, text, HTML in `data/dropbox/`; approved uploads land here | file size/time, then content hash |
| `links` | single URLs, each fetched on its own: listed in `urls` (with their own category, product, `internal`) and approved on the admin page (kept in the database; Confluence pages go to the confluence source) | content hash |
| `jira` | issues matching a JQL query, e.g. roadmap epics, with roadmap status and target release | `updated` |
| `confluence` | spaces and picked pages (optionally their children), each with its own filters (`title_match` regex, `modified_within_days`) and category; plus Confluence pages approved on the admin page | page version |
| `gdrive` | picked Drive files and folders only, never the whole drive (service account) | `modifiedTime` |
| `web` | listed URLs or a sitemap filtered by prefix, only for content not available from source | content hash |
| `mcp` | **live**, not synced: asked at question time (see below) | – |

A page only counts as changed when its **change key** changes: the content without its "Last updated" date and
without tooling-only edits (code-fence labels, test markers, whitespace). That keeps date bumps and docs-build
changes from triggering paid reloads.

Every document has a stable identity: its system plus its native ID (`git:arangodb/docs-hugo:<path>`,
`jira:KEY-1`, `confluence:<page id>`, `gdrive:<file id>`, `upload:<id>`, `url:<url>`). A new connector is a small
class in `src/arlo/connectors/` that returns `Document`s; add it to `CONNECTORS`.

The default registry loads docs.arango.ai from [arangodb/docs-hugo](https://github.com/arangodb/docs-hugo):
ArangoDB 3.12 (stable), 4.x (in development: lifecycle *planned*), 3.11 and 3.10 (*deprecated*), the CDP docs,
the ecosystem (drivers, SDKs, MCP server) and AMP, plus a generated **versions page** (current ArangoDB and CDP
releases). Each version's lifecycle comes from the repo's `versions.yaml`. Jira, Confluence, Drive and web
examples are included but disabled until credentials and scope are agreed.

### Live sources (`type: mcp`)

Some questions have their answer only in a live system: "how many Jira bugs were opened in November 2026?". Sources
of type `mcp` are asked at question time and never loaded (`live.py`). The understanding step decides per question,
in the same Decisions call: one predicate per enabled live source (from its `use_for`) and one for the documents.
A source the question needs (probability ≥ 0.5) is asked through a short tool loop (OpenAI function calling,
`ARLO_CHAT_MODEL`, read-only tools only). When the documents cannot help (documents predicate < 0.5) its findings
are the answer; otherwise they are given to the knowledge-graph answer as facts. Without the Decisions API the
source's `keywords` route instead. Ask Arlo's **Data loaded** pop-up lists them under *MCP tools*.

- `jira-live` (`builtin: jira`, enabled): Arlo's own Jira tools over the Jira REST API with the `ATLASSIAN_*` login:
  `jira_search(jql)` (exact counts up to 2,000 matches, grouped by project, status, type, priority, assignee) and
  `jira_issue(key)`.
- `atlassian-rovo-mcp` (`url: https://mcp.atlassian.com/v2/mcp`, disabled): Atlassian's own MCP server (Jira,
  Confluence, people). It needs a **scoped** API token in `ATLASSIAN_MCP_TOKEN`; a classic token connects, but every
  Jira/Confluence tool answers "missing the scope claim".

A remote MCP server: `url`, `auth: {type: basic, username_env, password_env}` or `{type: bearer, token_env}`,
`headers_env`, `tools` (an allow-list; only tools the server marks read-only are ever used), `instructions`
(notes for the model). Secrets stay in the environment; the registry names the variables.

On/off on the admin page is saved in the database (`arlo_categories/source_settings`) and wins over the file, so
it survives a redeploy; the platform service's copy of `sources.yaml` comes from the deployed package.

### Categories and strategies

Each product/version is an AutoGraph **category**, so a question about one version can be limited to that
version's partitions. Per category, `strategy` is `FullGraphRAG` (knowledge graph: an LLM reads every chunk) or
`VectorRAG` (chunks and vectors only, cheap), and `entity_types` forces the ontology (the strategizer's own
proposal is kept with `auto`). By default the stable release, CDP, ecosystem, internal and roadmap content get
knowledge graphs; older and in-development versions get vectors. A partition too thin for a graph gets a
VectorRAG override (`arlo_categories.<category>.partition_overrides`).

### Loading and updates

`arlo load` compares the manifest (what was collected) with `arlo_documents` (what is loaded) per category:

- **new category**: upload to the File Manager (scope `[arlokb, <category>]`, with `citable_url` and metadata),
  build the corpus graph, run the strategizer, apply the configured strategy and entity types, import;
- **existing category**: AutoGraph **Incremental Graph Updates**: `insert` new documents, `update` changed ones
  in batches of 25 (their old chunks, entities and links are replaced), `delete` removed ones, then import only
  the new and changed documents (`orchestrate` with `file_ids`).

It is idempotent and resumable: each document goes `uploaded → inserted → loaded`. A failed update batch is marked
for replacement on the next run. `arlo resume` finishes an import interrupted by a crash; `arlo recluster
--flagged` (or `arlo recluster <partition>...`) rebuilds the communities of partitions that changed a lot (the
loader prints which), one at a time. Every change is recorded in `arlo_changes`, every run in `arlo_sync_runs`.

Loads and reclusters end with `arlo mark_updated`, which keeps the platform's knowledge graph card from showing
"out of date" when nothing is waiting to import. AutoGraph calls the graph stale while it holds records of a
partition that no strategy has any more (left behind by reclusters and partition removals); `mark_updated`
removes those, after saving them to `backups/kg-orphans-*.json`, and records categories that are already imported
as built. It never imports anything. Don't use the platform's own refresh button on the project: it re-runs the
strategizer and overrides the strategies in `config/sources.yaml`.

### Answering

For each question the query service:
1. picks the version: the one named in the question (or the `version` parameter), else the **latest stable**;
   retrieval is limited to that version's partitions plus the unversioned ones (CDP, ecosystem, internal, roadmap);
2. adds **exact facts** from AQL queries on the timeline graph, which the model is told to answer from first:
   - the timeline of anything the question names (`FULLTEXT()`, `--query.max-runtime`, `/_api/cursor`, metrics);
   - the releases current at a date (*"in July 2024"*, *"current"*) and the release dates of named versions;
   - the changes between two versions (*"between 3.11 and 3.12"*, *"3.10.3 and 3.12.14"*), counted by event and
     capability, with the notable ones listed;
   - the number and names of a product's current capabilities;
3. asks the retriever (streaming), with instructions to state versions, label roadmap content as a plan with its
   date, and say what replaces removed features;
4. returns the sources with their version, lifecycle, last-updated date and a snippet of the cited passage.

### Feature timeline, releases and capabilities

`arlo timeline` (also run by `arlo sync`):
- **reference data**: every startup option and metric with `introducedIn` / `deprecatedIn` from the docs repo's
  data files; an option missing from the next version's reference is recorded as removed there;
- **release notes** (ArangoDB and CDP): an LLM reads each release-notes page once (re-read only when its content
  changes) and lists what was introduced, deprecated, removed or changed, and what replaces it. Facts dated to a
  release line (*"removed in 3.12"*) are stored on its first release (3.12.0); the line node (3.12) stands for
  all its releases;
- **release dates**: from the CHANGELOG of every release branch of `arangodb/arangodb` and the CDP release notes;
- **capabilities**: new features are assigned to a capability group by an LLM (`arlo capabilities` lists them).

```
arlo_feature_groups --arlo_feature_group_members--> arlo_features --arlo_feature_events{event}--> arlo_versions
                                                    arlo_features --arlo_feature_links{replaced_by}--> arlo_features
arlo_versions {name, product, line, order, release_date, prerelease}
```

All in the named graph `arlo_timeline`, with vertex-centric indexes on the event edges.

### Web UI

| Page | |
|---|---|
| `/` (also `/ask`) | **Ask Arlo**: a search-page layout: one question box, the answer streamed right below it, the facts used, the sources as search results with snippets; **Sample questions** and **Data loaded** (data sets, last refreshed, documents and chunks) pop-ups; the question is in the URL (`?q=`) to share |
| `/admin` | status, **Sync now** and the weekly schedule, **Add document** (a link or a file upload), the **review queue** (preview, near-duplicate warnings, approve/reject), the **source registry**, recent syncs and changes |

Pages use relative paths, so they also work under the platform's service prefix. Links are fetched with Arlo's
configured credentials for GitHub, Jira, Confluence and Drive. *Limitation:* the plan calls for each user's own
OAuth access; that comes with single sign-on.

## Data and collections

| Where | What |
|---|---|
| `data/corpus/` | one Markdown file per document + `manifest.json` (metadata, hash, change key, sync cursors) |
| `data/cache/git/`, `data/cache/changelog/` | partial clones of the git sources; CHANGELOGs of ArangoDB release branches |
| `data/dropbox/`, `data/uploads/`, `data/curated_links.json` | internal documents, pending uploads, a copy of the approved links (kept in the database, `arlo_categories/curated_links`) |
| `data/sync_log.jsonl` | every sync, also when the platform is down |
| database `arlo` | `arlokb_*`: AutoGraph's corpus and knowledge graph; `arlo_*`: loaded documents, categories, sync runs, changes, review queue, timeline, release history, capabilities; `arlo_corpus_files`: the corpus state (`arlo corpus-state`) |
| `backups/` | `arlo backup` folders (git-ignored) |

### Backups

The knowledge graph is the expensive part: rebuilding it means paying the LLM again. After a big load, keep a copy:

```bash
arlo backup                       # -> backups/arlo-YYYYmmdd-HHMMSS/  (or --out DIR, or ARLO_BACKUP_DIR)
```

Each folder has `dump/` (an `arangodump` of the whole Arlo database: AutoGraph's collections with chunks,
entities, relations, communities and embeddings, plus views, analyzers, graph definitions and Arlo's `arlo_*`
collections), `corpus.tar.gz` (the local corpus that was loaded), `sources.yaml`, and `backup.json` (server,
collection counts, and the restore command). It uses `arangodump` if installed, otherwise the one in the
`arangodb:3.12` Docker image; the password goes through an environment variable, not the command line.

Restore into a database of the same name:

```bash
arangorestore --server.endpoint ssl://HOST:8529 --server.username USER --server.database arlo \
  --create-database true --include-system-collections true --input-directory backups/<folder>/dump
```

Not in the dump: the AI Suite project, its AutoGraph and retriever services, the secret profile and the platform's
copies of the uploaded files. On the same platform (a dropped or damaged database) the restore is enough. Moving to a
new platform also needs the project and services recreated around the restored collections; that path is untested.

## Costs

LLM calls go to OpenAI with your key, from inside the platform. The default corpus is ~6 M tokens; the
FullGraphRAG categories (3.12, CDP, ecosystem) are ~2 M tokens that an LLM reads chunk by chunk, plus community
reports. With `gpt-5.4-mini` that is several hours on the first load. VectorRAG categories only cost embeddings.
Later syncs process only documents whose change key changed. The timeline reads ~0.4 M tokens of release notes
once, then only changed pages; grouping new features into capabilities is a few thousand tokens per sync.
`arlo load --dry-run` shows the volume per category before you spend.

## Security

- **Least privilege.** Arlo runs as its own database user (`arlo_user`, `arlo setup-user`) with read/write on the
  Arlo database only and no access to `_system` or other databases. An administrator login (`ARANGO_ADMIN_*`) is
  only used to create the database and that user, for `arlo teardown`, and to deploy to the Container Manager.
- **Secrets** only in `.env` (git-ignored; `.env.example` lists the names), Kubernetes Secrets, or the
  service's environment on the Container Manager. The OpenAI key is sent once to the platform's secret store and
  referred to by ID afterwards.
- **Access.** On a laptop the API binds to localhost (compose publishes on `127.0.0.1` only): network access is
  the access control. On the data platform, the platform authenticates every request to the service. Admin
  authorization within Arlo and single sign-on come before any wider rollout.
- Internal documents are marked internal in answers and sources.

## Commands

```
arlo sync [--source NAME] [--full] [--no-load] [--no-timeline] [--no-smoke] [--max-new N]
arlo collect [--source NAME] [--full]
arlo load [--category C] [--dry-run] [--max-new N] [--no-smoke]
arlo status | smoke | timeline [--full] | resume | deploy-retriever | mark_updated
arlo recluster PARTITION... | --flagged
arlo capabilities [--product arangodb|cdp] [--json]
arlo ask "QUESTION" [--version 3.11] [--mode unified|local|global] [--json]
arlo serve [--host 127.0.0.1] [--port 8080]
arlo mcp
arlo setup-user [--write-env] [--reset-password]   # Arlo's own database user (administrator login)
arlo corpus-state status|save|restore              # the corpus state kept in the database
arlo backup [--out DIR] [--no-corpus]              # arangodump of the Arlo database to this machine
arlo teardown [--yes]       # removes the project, services, uploaded files, database and secret profile
```

Tests: `pytest`.
