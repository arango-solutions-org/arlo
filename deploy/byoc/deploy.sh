#!/usr/bin/env bash
# Deploy Arlo to the data platform's Container Manager as an App.
#
# Two ways, both documented by the platform; use the one your platform accepts:
#   code upload (default)   deploy/byoc/package.sh builds Arlo for the platform's Python runtime
#                           (py12base); this script uploads it and deploys it
#   container image         set ARLO_IMAGE (e.g. ghcr.io/arango-solutions-org/arlo:latest). Platforms
#                           whose Container Manager rejects image_url for 'arango-user-defined'
#                           installations only take code uploads.
#
#   deploy/byoc/deploy.sh --dry-run     show the request (secrets masked), send nothing
#   deploy/byoc/deploy.sh               deploy
#   deploy/byoc/deploy.sh --list        show the deployed services
#
# Reads .env from the repository root. Required there (or in the environment):
#   ARANGO_URL, OPENAI_API_KEY
#   ARANGO_USERNAME, ARANGO_PASSWORD             Arlo's own user (arlo_user, from `arlo setup-user`): the service runs as it
#   ARANGO_ADMIN_USERNAME, ARANGO_ADMIN_PASSWORD  the login that deploys (Container Manager; `ai-developer` with RBAC)
# Optional:
#   ARLO_IMAGE                     deploy this container image instead of uploading code
#   ARLO_PLATFORM_ARCH=linux/amd64 the platform's CPU architecture, for the code package
#   GITHUB_TOKEN                   only while the arlo repository is private (read access to it)
#   ATLASSIAN_BASE_URL, ATLASSIAN_EMAIL, ATLASSIAN_API_TOKEN   for Jira / Confluence sources and live Jira (jira-live)
#   ATLASSIAN_MCP_TOKEN            a scoped Atlassian API token, for the atlassian-rovo-mcp live source
#   ARLO_SERVICE_NAME=arlo         route: /_service/uds/_db/<ARLO_DB_NAME>/<ARLO_SERVICE_NAME>/
#   ARLO_SERVICE_ARANGO_URL        the database URL as the service sees it (default: ARANGO_URL)
#   ARLO_IMAGE_PULL_SECRET         Kubernetes secret for a private registry
#   ARLO_DB_NAME=arlo, ARLO_PROJECT=arlokb, ARLO_SYNC_SCHEDULE="0 8 * * 6", ARLO_CODE_REF=main
set -euo pipefail
cd "$(dirname "$0")/../.."

MODE="${1:-deploy}"
if [[ -f .env ]]; then set -a; source .env >/dev/null 2>&1; set +a; fi

: "${ARANGO_URL:?set ARANGO_URL}" "${ARANGO_USERNAME:?set ARANGO_USERNAME}" "${ARANGO_PASSWORD:?set ARANGO_PASSWORD}"
ADMIN_USER="${ARANGO_ADMIN_USERNAME:-$ARANGO_USERNAME}"
ADMIN_PASSWORD="${ARANGO_ADMIN_PASSWORD:-$ARANGO_PASSWORD}"
PLATFORM="$(python3 -c 'import sys; from urllib.parse import urlsplit; u=urlsplit(sys.argv[1].split(" #")[0].strip()); print(f"{u.scheme}://{u.netloc}")' "$ARANGO_URL")"
CURL=(curl -sS --fail-with-body)
[[ "${ARANGO_VERIFY_TLS:-true}" =~ ^(false|0|no)$ ]] && CURL+=(-k)

token() {
  python3 - "$ADMIN_USER" "$ADMIN_PASSWORD" <<'PY' | "${CURL[@]}" -X POST "$PLATFORM/_open/auth" -H "Content-Type: application/json" -d @- \
    | python3 -c 'import json,sys; print(json.load(sys.stdin)["jwt"])'
import json, sys
print(json.dumps({"username": sys.argv[1], "password": sys.argv[2]}))
PY
}

if [[ "$MODE" == "--list" ]]; then
  "${CURL[@]}" -X POST "$PLATFORM/_platform/acp/v1/list_services" -H "Authorization: Bearer $(token)" \
    -H "Content-Type: application/json" -d '{}' | python3 -m json.tool
  exit 0
fi

export KIND="code"
[[ -n "${ARLO_IMAGE:-}" ]] && KIND="image"
export APP_VERSION="$(python3 -c 'import tomllib; print(tomllib.load(open("pyproject.toml","rb"))["project"]["version"])')-$(date -u +%Y%m%d%H%M)"
: "${OPENAI_API_KEY:?set OPENAI_API_KEY}"
if [[ "$ARANGO_USERNAME" == "root" || "$ARANGO_USERNAME" == "$ADMIN_USER" && -n "${ARANGO_ADMIN_USERNAME:-}" ]]; then
  echo "! The service would run as '$ARANGO_USERNAME'. Create Arlo's own user first: arlo setup-user --write-env" >&2
  [[ "$MODE" == "--dry-run" ]] || exit 1
fi
NAME="${ARLO_SERVICE_NAME:-arlo}"
DB="${ARLO_DB_NAME:-arlo}"
ROUTE="$PLATFORM/_service/uds/_db/$DB/$NAME"

SETTINGS_FILE="$(mktemp)"
trap 'rm -f "$SETTINGS_FILE"' EXIT
PAYLOAD="$(MODE="$MODE" NAME="$NAME" DB="$DB" ROUTE="$ROUTE" SETTINGS_FILE="$SETTINGS_FILE" python3 <<'PY'
import json, os
e = os.environ
if e["KIND"] == "image":
    platform = {"service_type": "derived_type", "image_url": e["ARLO_IMAGE"], "container_port": "8000"}
else:  # the package from deploy/byoc/package.sh, on the Python runtime of the platform
    platform = {"service_type": "base_type", "base_image": "py12base"}
env = {
    # Container Manager
    **platform,
    "app_instance_name": e["NAME"],
    "db_name": e["DB"],
    "has_ui": "true",
    "display_name": "Arlo",
    "description": "Ask Arlo: answers about ArangoDB and the data platform from the docs, release notes and roadmap, with sources.",
    # Arlo: the container's environment (image), or the package's .env (code: the platform
    # passes only its own keys of this map to code-based services)
    "ARANGO_URL": e.get("ARLO_SERVICE_ARANGO_URL") or e["ARANGO_URL"].split(" #")[0].strip(),
    "ARANGO_USERNAME": e["ARANGO_USERNAME"],
    "ARANGO_PASSWORD": e["ARANGO_PASSWORD"],
    "ARANGO_VERIFY_TLS": e.get("ARANGO_VERIFY_TLS", "true"),
    "OPENAI_API_KEY": e["OPENAI_API_KEY"],
    "ARLO_DB_NAME": e["DB"],
    "ARLO_PROJECT": e.get("ARLO_PROJECT", "arlokb"),
    "ARLO_PUBLIC_URL": e["ROUTE"],
    "ARLO_SYNC_SCHEDULE": e.get("ARLO_SYNC_SCHEDULE", "0 8 * * 6"),
    "ARLO_CODE_REF": e.get("ARLO_CODE_REF", "main"),
    "ARLO_CORPUS_IN_DB": "true",
}
if e.get("GITHUB_TOKEN"):  # only needed while the repository is private
    env["GITHUB_TOKEN"] = e["GITHUB_TOKEN"]
for key in ("ATLASSIAN_BASE_URL", "ATLASSIAN_EMAIL", "ATLASSIAN_API_TOKEN", "ATLASSIAN_MCP_TOKEN"):  # Jira / Confluence, Atlassian MCP
    if e.get(key):
        env[key] = e[key].split(" #")[0].strip()
if e.get("ARLO_IMAGE_PULL_SECRET"):
    env["imagePullSecrets"] = [e["ARLO_IMAGE_PULL_SECRET"]]
if e["MODE"] == "--dry-run":
    secret = ("PASSWORD", "KEY", "TOKEN")
    env = {k: ("***" if any(s in k for s in secret) and v else v) for k, v in env.items()}
body = {"env": env}
if e["KIND"] == "code":
    settings = {k: env.pop(k) for k in list(env) if k.isupper()}
    if e["MODE"] != "--dry-run":
        with open(os.open(e["SETTINGS_FILE"], os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
            f.writelines(f"{k}={json.dumps(v)}\n" for k, v in settings.items())
    else:
        print("package .env: " + ", ".join(f"{k}={v}" for k, v in settings.items()), file=__import__("sys").stderr)
    body = {"app_name": e["NAME"], "app_version": e["APP_VERSION"], **body}
print(json.dumps(body, indent=1))
PY
)"

if [[ "$MODE" == "--dry-run" ]]; then
  [[ "$KIND" == "code" ]] && echo "deploy/byoc/package.sh, then upload it: POST $PLATFORM/_platform/filemanager/global/byoc/ (name=$NAME, version=$APP_VERSION)"
  echo "POST $PLATFORM/_platform/acp/v1/uds"
  echo "$PAYLOAD"
  echo
  echo "Arlo would be at:  $ROUTE/       (Ask Arlo; admin: $ROUTE/admin)"
  exit 0
fi

TOKEN="$(token)"
if [[ "$KIND" == "code" ]]; then
  PACKAGE="dist/arlo-platform.tar.gz"
  ARLO_PACKAGE_ENV="$SETTINGS_FILE" deploy/byoc/package.sh "$PACKAGE"
  echo "Uploading $PACKAGE as $NAME $APP_VERSION ..."
  "${CURL[@]}" -X POST "$PLATFORM/_platform/filemanager/global/byoc/" -H "Authorization: Bearer $TOKEN" \
    -F "name=$NAME" -F "version=$APP_VERSION" -F "language=python" -F "type=Service" -F "file=@$PACKAGE" \
    | python3 -m json.tool
  # No update endpoint: replace the running instance of this name in this database, if any.
  OLD="$("${CURL[@]}" -X POST "$PLATFORM/_platform/acp/v1/list_services" -H "Authorization: Bearer $TOKEN" \
    -H "Content-Type: application/json" -d '{}' | NAME="$NAME" DB="$DB" python3 -c '
import json, os, sys
for s in json.load(sys.stdin).get("services", []):
    meta = s.get("serviceMeta", {}).get("udsMeta", {})
    if meta.get("appInstanceName") == os.environ["NAME"] and s.get("dbName") == os.environ["DB"]:
        print(s["serviceId"])')"
  for id in $OLD; do
    echo "Removing the running instance $id ..."
    "${CURL[@]}" -X DELETE "$PLATFORM/_platform/acp/v1/service/$id" -H "Authorization: Bearer $TOKEN" >/dev/null
  done
  echo "Deploying $NAME $APP_VERSION (py12base) as '$NAME' in database '$DB' ..."
else
  echo "Deploying $ARLO_IMAGE as '$NAME' in database '$DB' ..."
fi
# The payload carries secrets: through stdin, never on a command line.
# A replaced instance is removed in the background; until its resources are gone the platform
# refuses the new install ("... exists and cannot be imported into the current release").
for attempt in 1 2 3 4 5 6 7 8; do
  if RESULT="$(printf '%s' "$PAYLOAD" | "${CURL[@]}" -X POST "$PLATFORM/_platform/acp/v1/uds" \
      -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" -d @- 2>&1)"; then
    printf '%s' "$RESULT" | python3 -m json.tool
    break
  fi
  if [[ "$RESULT" != *"cannot be imported into the current release"* || $attempt == 8 ]]; then
    echo "$RESULT" >&2
    exit 1
  fi
  echo "The previous instance is still being removed; retrying in 15 s ..."
  sleep 15
done
echo
echo "Ask Arlo:  $PLATFORM/_db/$DB/arlo/   (sign-in page that shows Arlo: deploy/login/install.sh, once and after changing it)"
echo "Admin:     $PLATFORM/_db/$DB/arlo/admin"
echo "Service:   $ROUTE/   (API and MCP; needs a platform login)"
echo "Also in the platform's Apps catalog as 'Arlo'."
