# Weekly sync as a Kubernetes CronJob

> On the data platform, use **[deploy/byoc](../byoc/README.md)** instead: Arlo runs as a
> Container Manager service with the weekly sync built in, and needs no cluster access.
> This CronJob is for clusters where you have `kubectl` access.

`arlo-sync.yaml` runs `arlo sync` every **Saturday 08:00 UTC (midnight Pacific)** as an ephemeral CronJob.
Each run starts with an empty disk and:

1. fetches the latest Arlo code from GitHub (`ARLO_CODE_REF`, default `main`) and runs it;
   if that fails (GitHub unreachable, broken commit) the image's own code runs instead
2. restores the corpus state (manifest, sync cursors, page files, ~28 MB) from the `arlo` database
3. clones the docs repository and collects only the commits since the last sync
4. saves the corpus state back to the database
5. loads the changes into CDP, runs the smoke questions, updates the feature timeline,
   release dates and capability groups

Nothing is kept in the pod; a run that fails is picked up by the next one.

## What you need

| | |
|---|---|
| Image registry | one the cluster can pull from (`imagePullSecrets` if private) |
| Cluster access | `kubectl` to a namespace of the platform's cluster (the Container Manager deploys HTTP services, not scheduled jobs) |
| Network egress | `github.com`, `raw.githubusercontent.com`, `api.openai.com`, the platform's ArangoDB endpoint |
| Kubernetes | 1.27+ (for `timeZone` in the CronJob) |
| Secrets | `ARANGO_USERNAME`, `ARANGO_PASSWORD`, `OPENAI_API_KEY`, `GITHUB_TOKEN` |

`GITHUB_TOKEN`: a fine-grained token with **Contents: read-only** on `arango-solutions-org/arlo`
(private). The docs repositories are public; the same token raises GitHub's rate limits.

## Deploy

```bash
# 1. Build for the cluster (amd64) and push. From the repository root:
REGISTRY=<your-registry>            # e.g. ghcr.io/arango-solutions-org or <account>.dkr.ecr.<region>.amazonaws.com
docker buildx build --platform linux/amd64,linux/arm64 -t $REGISTRY/arlo:1.1.0 --push .

# 2. Edit deploy/k8s/arlo-sync.yaml:
#      image:      <REGISTRY>/arlo:1.1.0  -> $REGISTRY/arlo:1.1.0
#      ARANGO_URL: the platform's ArangoDB endpoint (inside the cluster: its internal service URL)
#      imagePullSecrets: uncomment for a private registry
sed -i.bak "s#<REGISTRY>#$REGISTRY#" deploy/k8s/arlo-sync.yaml

# 3. Secret (values from your .env; never commit them)
NS=<namespace>
kubectl -n $NS create secret generic arlo-sync-secrets \
  --from-literal=ARANGO_USERNAME="..." \
  --from-literal=ARANGO_PASSWORD="..." \
  --from-literal=OPENAI_API_KEY="..." \
  --from-literal=GITHUB_TOKEN="..."

# 4. Apply
kubectl -n $NS apply -f deploy/k8s/arlo-sync.yaml
kubectl -n $NS get cronjob arlo-sync
```

## Test it once, now

```bash
kubectl -n $NS create job --from=cronjob/arlo-sync arlo-sync-test
kubectl -n $NS logs -f job/arlo-sync-test
```

Expect, with no new doc commits:

```
[bootstrap] running arlo.git@main: <commit> ...
   corpus state: restored 1979 files from the database (...)
== arangodb-docs (git)
   arangodb-docs: +0 added, ~0 changed, -0 removed, 1 unchanged (no new commits (...))
...
sync ok (...)
```

`+0 added` matters: a run that reports ~2,000 added pages did not restore the corpus state
(check `ARLO_CORPUS_IN_DB` and the database login) and would reload everything. Stop it
(`kubectl delete job ...`) before the load starts.

Clean up: `kubectl -n $NS delete job arlo-sync-test`.

## Operate

| To | Do |
|---|---|
| see past runs | `kubectl -n $NS get jobs -l app=arlo-sync`; also `arlo_sync_runs` in the `arlo` database |
| pause | `kubectl -n $NS patch cronjob arlo-sync -p '{"spec":{"suspend":true}}'` |
| run the image's code only | set `ARLO_CODE_REF: ""` in the ConfigMap |
| run a tested version | set `ARLO_CODE_REF` to a tag, e.g. `v1.1.0` |
| change the schedule | `schedule:` in the CronJob (cron syntax, UTC) |

**Code updates.** Every push to `ARLO_CODE_REF` (default `main`) runs in the next weekly sync,
with the secrets above. Protect that branch, or point `ARLO_CODE_REF` at a release tag. A new
dependency in `pyproject.toml` is installed at run time; rebuild the image now and then so the
fallback code and the installed dependencies stay recent.

**One runner at a time.** The lock against overlapping syncs is per machine. Don't run
`arlo sync` on a laptop while the CronJob runs. Running both at different times is fine: each
restores the newer corpus state from the database first.
