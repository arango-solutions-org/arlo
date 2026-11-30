# Arlo on the data platform (Container Manager, bring your own container)

Arlo runs as one long-lived service of the platform, registered as an App:

| | |
|---|---|
| Ask Arlo (search-style) | `https://<platform>:8529/_service/uds/_db/arlo/arlo/ask` |
| Chat | `https://<platform>:8529/_service/uds/_db/arlo/arlo/` |
| Admin (sources, sync, review) | `https://<platform>:8529/_service/uds/_db/arlo/arlo/admin` |
| Apps catalog | **Applications → All apps → Arlo** |
| Weekly sync | inside the service, Saturday 00:00 UTC (`ARLO_SYNC_SCHEDULE`) |
| Claude Code (MCP) | `arlo mcp` on your laptop, pointed at the service (below) |

No volume, no Kubernetes access: the corpus state lives in the `arlo` database, and each
weekly sync runs the latest code from GitHub (`main`), falling back to the image's code.
A sync missed while the service was down (an upgrade, a restart) runs ~2 minutes after it
comes back. A database lock keeps a sync from overlapping another one or an `arlo load`,
wherever they run.

## 1. Before the first deploy

- **Arlo's own database user.** With an administrator login in `.env`, run
  `arlo setup-user --write-env`: it creates `arlo_user` (read/write on the `arlo` database only),
  makes it `ARANGO_USERNAME` and moves the administrator login to `ARANGO_ADMIN_*`. The service
  runs as `arlo_user`; the administrator login only deploys.
- **The image.** GitHub Actions builds it on every push to `main`
  ([.github/workflows/image.yml](../../.github/workflows/image.yml)) and publishes
  `ghcr.io/arango-solutions-org/arlo:latest`. Make the package **public** once (repository →
  Packages → arlo → Package settings → Change visibility) so the platform can pull it without a
  pull secret. (A private image needs a pull secret in the platform's Kubernetes namespace,
  `ARLO_IMAGE_PULL_SECRET`, which someone with cluster access has to create.)
- **The code on `main`.** The weekly sync runs `main` from GitHub. While the repository is
  private, add `GITHUB_TOKEN` (*Contents: read-only* on the repository) to `.env`; a public
  repository needs none.

## 2. The image

Nothing to do after a push to `main`: check the **image** workflow run under the repository's
**Actions** tab. To pin a deployment, use `ghcr.io/arango-solutions-org/arlo:sha-<commit>` or a
`v*` release tag instead of `latest`. To build one yourself instead:

```bash
docker buildx build --platform linux/amd64,linux/arm64 -t <registry>/arlo:1.1.0 --push .
export ARLO_IMAGE=<registry>/arlo:1.1.0
```

## 3. Deploy

```bash
deploy/byoc/deploy.sh --dry-run           # the request, secrets masked; sends nothing
deploy/byoc/deploy.sh                     # deploy
deploy/byoc/deploy.sh --list              # what is deployed
```

The script logs in to the platform as `ARANGO_ADMIN_USERNAME` (`ai-developer` role if RBAC is
on) and calls `POST /_platform/acp/v1/uds`; it refuses to give the service the administrator or
`root` login. It passes Arlo's
settings and secrets as the service's environment variables. The platform's Secrets Manager
would be the better home for them, but its interface for services is not documented yet.

## 4. Check it

1. Open `.../_service/uds/_db/arlo/arlo/ask` (or **Apps → Arlo**) and ask a question.
2. On the admin page, next to **Sync now**: `Scheduled: 0 0 * * 6 (UTC), next <Saturday>`.
3. After the first Saturday: **Recent runs** on the admin page lists a run with trigger
   `schedule`; its log is in the service's log as lines starting with `sync |`.

## 5. Claude Code (MCP)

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
| update the service itself (UI, API, scheduler) | build a new image tag and deploy it |
| stop the weekly sync, keep the UI | deploy with `ARLO_SYNC_SCHEDULE=""` |
| run a sync now | admin page → **Sync now** |
