# Arlo on the data platform (Container Manager, bring your own container)

Arlo runs as one long-lived service of the platform, registered as an App:

| | |
|---|---|
| Ask Arlo | `https://<platform>:8529/_db/arlo/arlo/` (the [sign-in page](#sign-in-page), which shows Arlo) |
| Admin (sources, sync, review) | `https://<platform>:8529/_db/arlo/arlo/admin` |
| Apps catalog | **Applications → All apps → Arlo** |
| Weekly sync | inside the service, Saturday 08:00 UTC (midnight Pacific) (`ARLO_SYNC_SCHEDULE`) |
| Claude Code (MCP) | `https://<platform>:8529/_service/uds/_db/arlo/arlo/mcp`, straight to the service (below) |

No volume, no Kubernetes access: the corpus state lives in the `arlo` database, and each
weekly sync runs the latest code from GitHub (`main`), falling back to the deployed code.
A sync missed while the service was down (an upgrade, a restart) runs ~2 minutes after it
comes back. A database lock keeps a sync from overlapping another one or an `arlo load`,
wherever they run.

## Two ways to deploy

The Container Manager documents two kinds of service; `deploy.sh` does both.

| | Code upload (default) | Container image (`ARLO_IMAGE=...`) |
|---|---|---|
| What runs | Arlo's code on the platform's Python runtime (`py12base`) | `ghcr.io/arango-solutions-org/arlo` (built by GitHub Actions) |
| Built by | `deploy/byoc/package.sh` (Docker, locally) | `.github/workflows/image.yml` on every push to `main` |
| Settings | bundled in the package as `.env` | the deploy request's `env` |
| Works where | every platform version | platforms that accept `image_url` |

Some platform versions reject image deployments ("The 'image_url' parameter must not be set for
'arango-user-defined' installations") and, for code uploads, do not pass the deploy request's
`env` to the service. Hence the code upload is the default and carries its settings inside the
package: **the package (`dist/arlo-platform.tar.gz`, mode 600, git-ignored) holds secrets** —
the platform keeps it in its File Manager.

## 1. Before the first deploy

- **Arlo's own database user.** With an administrator login in `.env`, run
  `arlo setup-user --write-env`: it creates `arlo_user` (read/write on the `arlo` database only),
  makes it `ARANGO_USERNAME` and moves the administrator login to `ARANGO_ADMIN_*`. The service
  runs as `arlo_user`; the administrator login only deploys.
- **Docker** on the machine that deploys (it builds the package inside the platform's base image,
  `arangodb/py12base`, for `linux/amd64`; set `ARLO_PLATFORM_ARCH=linux/arm64` for an ARM cluster).

## 2. Deploy

```bash
deploy/byoc/deploy.sh --dry-run           # the request and the bundled settings, secrets masked
deploy/byoc/deploy.sh                     # package, upload, replace the running instance, deploy
deploy/byoc/deploy.sh --list              # what is deployed
```

The script logs in to the platform as `ARANGO_ADMIN_USERNAME` (`ai-developer` role if RBAC is
on); it refuses to give the service the administrator or `root` login. There is no update call:
a redeploy uploads a new package version, removes the running instance and deploys the new one
(retrying while the old one's resources are still being removed). `DEPLOYED` means the pod
started; the first page answers about a minute later.

## 3. Check it

1. Open `.../_db/arlo/arlo/` (or **Apps → Arlo**) and ask a question.
2. On the admin page, next to **Sync now**: `Scheduled: 0 8 * * 6 (UTC), next <Saturday>`.
3. After the first Saturday: **Recent runs** on the admin page lists a run with trigger
   `schedule`; its log is in the service's log as lines starting with `sync |`.

### Sign-in page

The platform gateway answers `{"message":"Unauthorized"}` for Arlo's route until the browser has a
platform login, and Arlo cannot change that: the request never reaches it. So Arlo has its own
sign-in page, a small Foxx service in the Arlo database that ArangoDB serves without a login:

```bash
deploy/login/install.sh            # once, and after changing deploy/login/ (--remove to uninstall)
```

**`https://<platform>:8529/_db/arlo/arlo/`** is Arlo's address, and the only one people see: the
page shows Arlo in a frame (`/_db/arlo/arlo/<page>` shows Arlo's `<page>`, and a question keeps its
`?q=` link), so the address bar never holds the platform's route, which answers the bare
`Unauthorized` once the session is gone. It signs in with the platform's own `POST /_login` (the
same session cookie the platform UI uses), or shows Arlo at once if the browser is already signed
in. The session lasts an hour; after that, a reload or the next click shows the sign-in form at the
same address and returns to the same page. A page opened on the platform's route itself (an old
link, **Apps → Arlo**) moves to this address. Programs (MCP, the API) keep using the route.

After changing `src/arlo/web/nav.js` or `deploy/login/`, deploy the service first and then run
`deploy/login/install.sh`: Arlo's pages only move to the sign-in page when it is the current one.

## 4. Claude Code (MCP)

**Direct (recommended).** The service serves Arlo's MCP tools itself at `…/arlo/mcp` (streamable
HTTP), so nothing runs on your laptop. The platform wants a platform JWT (1 hour) on every
request: Claude Code's `headersHelper` runs `scripts/arlo-mcp-auth.sh`, which logs in and hands
Claude Code the token, when it connects and again whenever a call gets 401. The password stays in
the macOS Keychain (elsewhere: `ARLO_API_PASSWORD`; user: `ARLO_API_USERNAME`, default `arlo-reader`).

```bash
security add-generic-password -U -s arlo-mcp -a arlo-reader -w     # asks for the password, once
claude mcp add-json arlo --scope user '{"type": "http",
  "url": "https://<platform>:8529/_service/uds/_db/arlo/arlo/mcp",
  "headersHelper": "/path/to/arlo/scripts/arlo-mcp-auth.sh"}'
```

Set `ARANGO_VERIFY_TLS=false` for the helper only for a platform with a self-signed certificate.

**Local stdio server (the earlier way).** It costs ~60 MB per open Claude Code session.
The MCP server runs on your laptop (`arlo mcp`, from a checkout of this repository) and calls
the service over HTTPS. The platform checks a login on every request; `arlo mcp` logs in with
the user and password you give it (for example `arlo_user`) and renews the token when it expires.

```bash
claude mcp add arlo \
  -e ARLO_API_URL=https://<platform>:8529/_service/uds/_db/arlo/arlo \
  -e ARLO_API_USERNAME=<platform user> -e ARLO_API_PASSWORD=<password> \
  -- /path/to/arlo/.venv/bin/arlo mcp
```

Add `-e ARLO_API_VERIFY_TLS=false` only for a platform with a self-signed certificate.

## Operate

| To | Do |
|---|---|
| update the code the sync runs | push to `main` (or set `ARLO_CODE_REF` to a tag when deploying) |
| update the service itself (UI, API, scheduler, answers) | `deploy/byoc/deploy.sh` again |
| stop the weekly sync, keep the UI | `ARLO_SYNC_SCHEDULE="" deploy/byoc/deploy.sh` |
| run a sync now | admin page → **Sync now** |
