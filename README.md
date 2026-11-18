# Arlo

Ask natural-language questions about **ArangoDB** and the **Arango Contextual Data Platform (CDP)**, answered with
GraphRAG on CDP, from a web page or from Claude (MCP). Internal to Arango.

Arlo collects the public documentation from source (all versions), release notes, reference data, and approved
internal documents; loads them into CDP with **AutoGraph** (knowledge graph per product/version) and answers with
the **AutoRAG** retriever. A **feature timeline** graph records when each AQL function, API, startup option, metric
or feature was introduced, deprecated or removed, so Arlo can answer *"does this work on 3.11?"* and *"why does
this fail? It was removed in Y, use Z"*.

See [docs/v1.00_build_plan.md](docs/v1.00_build_plan.md) for the plan this implements.

```
 sources ──► collect ──► data/corpus (+ manifest) ──► load ──► CDP: File Manager → AutoGraph → knowledge graph
 (git, drop folder,       normalise, hash,                     (Incremental Graph Updates for changes)
  links, Jira, Confluence, change detection                             │
  Drive, web)                    │                                      ▼
                                 └──► feature timeline ──► arlo_timeline graph      AutoRAG retriever
                                      (release notes + reference data)                     │
                                                        query service (version filter, timeline facts, sources)
                                                          ├── web UI: ask page + admin page
                                                          └── MCP server ──► Claude Desktop / Claude Code
```

## Quick start (laptop)

You need Python 3.12+, git, and a CDP with the AI Suite (the local platform from
`demos/demo-autograph/0_optional_docker` works: `https://127.0.0.1:8529` through the kubectl port-forward).

```bash
python3 -m venv .venv && .venv/bin/pip install -e ".[dev]"
cp .env.example .env        # then fill in ARANGO_* and OPENAI_API_KEY
source .venv/bin/activate

arlo collect                # pull the docs into data/corpus (local, free, ~10 s)
arlo load --dry-run         # what would be loaded per category, and how many tokens
arlo sync                   # collect + load into CDP + feature timeline + smoke test
arlo serve                  # http://127.0.0.1:8080 (ask) and /admin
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
docker compose run --rm sync            # one sync (what cron runs)
docker compose run --rm sync status     # any arlo command
```

Compose uses `ARANGO_URL` from `.env`. Inside a container, a `127.0.0.1`/`localhost` URL (the port-forward of a
local platform) is turned into `host.docker.internal`, which reaches the host. `data/` and `config/` are mounted.

### Scheduling

Arlo only does batch syncs; whatever runs it decides when. Weekly, Sunday midnight, from cron on the laptop:

```cron
0 0 * * 0  cd /path/to/arlo && .venv/bin/arlo sync --trigger schedule >> data/cron.log 2>&1
```

On Kubernetes, [deploy/k8s/arlo.yaml](deploy/k8s/arlo.yaml) has the API Deployment and a weekly `CronJob`.

## Claude (MCP)

The MCP server runs locally over stdio and calls the query service over HTTP (`ARLO_API_URL`, default
`http://127.0.0.1:8080`), so it needs no database or LLM credentials. Reaching the query service (laptop, VPN) is
the access control.

**Claude Code:**

```bash
claude mcp add arlo --env ARLO_API_URL=http://127.0.0.1:8080 -- /path/to/arlo/.venv/bin/arlo mcp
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

Only sources in the registry are synced; each has an owner and a schedule. Types:

| Type | What | Change detection |
|---|---|---|
| `git` | Markdown in a repository, split into **sections** (path → product, version, category). `flavor: hugo` cleans Hugo shortcodes and expands reference tables (startup options, metrics, error codes, optimizer rules). | commits since the last sync (`git diff`), then content hash |
| `dropfolder` | PDFs, Word, Markdown, text, HTML in `data/dropbox/`; approved uploads land here | file size/time, then content hash |
| `links` | URLs approved on the admin page (`data/curated_links.json`) | content hash |
| `jira` | issues matching a JQL query, e.g. roadmap epics, with roadmap status and target release | `updated` |
| `confluence` | spaces and/or picked pages (optionally their children) | page version |
| `gdrive` | picked Drive files and folders only, never the whole drive (service account) | `modifiedTime` |
| `web` | listed URLs or a sitemap filtered by prefix, only for content not available from source | content hash |

Every document has a stable identity: its system plus its native ID (`git:arangodb/docs-hugo:<path>`,
`jira:KEY-1`, `confluence:<page id>`, `gdrive:<file id>`, `upload:<id>`, `url:<url>`). A new connector is a small
class in `src/arlo/connectors/` that returns `Document`s; add it to `CONNECTORS`.

The default registry loads docs.arango.ai from [arangodb/docs-hugo](https://github.com/arangodb/docs-hugo):
ArangoDB 3.12 (stable), 4.x (in development: lifecycle *planned*), 3.11 and 3.10 (*deprecated*), the CDP docs,
the ecosystem (drivers, SDKs, MCP server) and AMP. Each version's lifecycle comes from the repo's `versions.yaml`.
Jira, Confluence, Drive and web examples are included but disabled until credentials and scope are agreed.

### Categories and strategies

Each product/version is an AutoGraph **category**, so a question about one version can be limited to that
version's partitions. Per category, `strategy` is `FullGraphRAG` (knowledge graph: an LLM reads every chunk) or
`VectorRAG` (chunks and vectors only, cheap), and `entity_types` forces the ontology (the strategizer's own
proposal is kept with `auto`). By default the stable release, CDP, ecosystem, internal and roadmap content get
knowledge graphs; older and in-development versions get vectors.

### Loading and updates

`arlo load` compares the manifest (what was collected) with `arlo_documents` (what is loaded) per category:

- **new category**: upload to the File Manager (scope `[arlokb, <category>]`, with `citable_url` and metadata),
  build the corpus graph, run the strategizer, apply the configured strategy and entity types, import;
- **existing category**: AutoGraph **Incremental Graph Updates**: `insert` new documents, `update` changed ones
  (their old chunks, entities and links are replaced), `delete` removed ones, then import only the new and
  changed documents (`orchestrate` with `file_ids`).

It is idempotent and resumable: each document goes `uploaded → inserted → loaded`. `arlo resume` finishes an
import interrupted by a crash; `arlo recluster <partition>` rebuilds communities of a partition that changed a lot
(the loader prints which). Every change is recorded in `arlo_changes`, every run in `arlo_sync_runs`.

### Answering

For each question the query service:
1. picks the version: the one named in the question (or the `version` parameter), else the **latest stable**;
   retrieval is limited to that version's partitions plus the unversioned ones (CDP, ecosystem, internal, roadmap);
2. looks up the **feature timeline** for anything the question names (`FULLTEXT()`, `--query.max-runtime`,
   `/_api/cursor`, metric names, quoted terms) and gives those facts to the model;
3. asks the retriever (streaming), with instructions to state versions, label roadmap content as a plan with its
   date, and say what replaces removed features;
4. returns the sources with their version, lifecycle and last-updated date (every document's text also starts with
   a header carrying these, so the model sees them too).

### Feature timeline

`arlo timeline` (also run by `arlo sync` for changed release notes):
- **reference data**: every startup option and metric with `introducedIn` / `deprecatedIn` from the docs repo's
  data files; an option missing from the next version's reference is recorded as removed there;
- **release notes**: an LLM reads each release-notes page once (re-read only when it changes) and lists what was
  introduced, deprecated, removed or changed, and what replaces it.

Graph `arlo_timeline`: `arlo_features --arlo_feature_events--> arlo_versions`, `arlo_features --arlo_feature_links
(replaced_by)--> arlo_features`.

### Admin page (`/admin`)

Status, **Sync now** (all sources or one; same code as `arlo sync`, with a live log), **Add document** (a link or a
file upload, optionally replacing an earlier upload), the **review queue** (preview, near-duplicate warnings,
approve/reject), the **source registry** (enable/disable), recent syncs and changes.

Links are fetched with Arlo's configured credentials for GitHub, Jira, Confluence and Drive. *v1 limitation:* the
plan calls for each user's own OAuth access; that comes with single sign-on.

## Data and collections

| Where | What |
|---|---|
| `data/corpus/` | one Markdown file per document + `manifest.json` (metadata, hash, sync cursors) |
| `data/cache/git/` | partial clones of the git sources |
| `data/dropbox/`, `data/uploads/`, `data/curated_links.json` | internal documents, pending uploads, approved links |
| `data/sync_log.jsonl` | every sync, also when the platform is down |
| database `arlo` | `arlokb_*`: AutoGraph's corpus and knowledge graph; `arlo_*`: loaded documents, categories, sync runs, changes, review queue, feature timeline |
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
reports. With `gpt-5.4-mini` that is several hours on the first load (the 10-K demo read 0.63 M tokens in ~47
minutes). VectorRAG categories only cost embeddings. Later syncs process only changed documents. The timeline
reads ~0.4 M tokens of release notes once. `arlo load --dry-run` shows the volume per category before you spend.

## Security

- Secrets only in `.env` (git-ignored; `.env.example` lists the names) or Kubernetes Secrets. The OpenAI key is
  sent once to the platform's secret store and referred to by ID afterwards.
- v1 has no login: the API binds to localhost (compose publishes on `127.0.0.1` only). Network access is the access
  control. Admin authorization, single sign-on and a security review come before any wider rollout.
- Internal documents are marked internal in answers and sources.

## Commands

```
arlo sync [--source NAME] [--full] [--no-load] [--no-timeline] [--no-smoke] [--max-new N]
arlo collect [--source NAME] [--full]
arlo load [--category C] [--dry-run] [--max-new N] [--no-smoke]
arlo status | smoke | timeline [--full] | resume | deploy-retriever | recluster PARTITION...
arlo ask "QUESTION" [--version 3.11] [--mode unified|local|global] [--json]
arlo serve [--host 127.0.0.1] [--port 8080]
arlo mcp
arlo backup [--out DIR] [--no-corpus]   # arangodump of the Arlo database to this machine
arlo teardown [--yes]       # removes the project, services, uploaded files, database and secret profile
```

Tests: `pytest`.
