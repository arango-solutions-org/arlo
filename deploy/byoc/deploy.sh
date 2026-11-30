#!/usr/bin/env bash
# Deploy Arlo to the data platform's Container Manager ("bring your own container") as an App.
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
#   ARLO_IMAGE=ghcr.io/arango-solutions-org/arlo:latest   built by .github/workflows/image.yml on every push to main
#   GITHUB_TOKEN                   only while the arlo repository is private (read access to it)
#   ARLO_SERVICE_NAME=arlo         route: /_service/uds/_db/<ARLO_DB_NAME>/<ARLO_SERVICE_NAME>/
#   ARLO_SERVICE_ARANGO_URL        the database URL as the service sees it (default: ARANGO_URL)
#   ARLO_IMAGE_PULL_SECRET         Kubernetes secret for a private registry
#   ARLO_DB_NAME=arlo, ARLO_PROJECT=arlokb, ARLO_SYNC_SCHEDULE="0 0 * * 6", ARLO_CODE_REF=main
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

export ARLO_IMAGE="${ARLO_IMAGE:-ghcr.io/arango-solutions-org/arlo:latest}"
: "${OPENAI_API_KEY:?set OPENAI_API_KEY}"
if [[ "$ARANGO_USERNAME" == "root" || "$ARANGO_USERNAME" == "$ADMIN_USER" && -n "${ARANGO_ADMIN_USERNAME:-}" ]]; then
  echo "! The service would run as '$ARANGO_USERNAME'. Create Arlo's own user first: arlo setup-user --write-env" >&2
  [[ "$MODE" == "--dry-run" ]] || exit 1
fi
NAME="${ARLO_SERVICE_NAME:-arlo}"
DB="${ARLO_DB_NAME:-arlo}"
ROUTE="$PLATFORM/_service/uds/_db/$DB/$NAME"

PAYLOAD="$(MODE="$MODE" NAME="$NAME" DB="$DB" ROUTE="$ROUTE" python3 <<'PY'
import json, os
e = os.environ
env = {
    # Container Manager
    "service_type": "derived_type",
    "image_url": e["ARLO_IMAGE"],
    "app_instance_name": e["NAME"],
    "db_name": e["DB"],
    "container_port": "8000",
    "has_ui": "true",
    "display_name": "Arlo",
    "description": "Ask Arlo: answers about ArangoDB and the data platform from the docs, release notes and roadmap, with sources.",
    # Arlo (passed to the container as environment variables)
    "ARANGO_URL": e.get("ARLO_SERVICE_ARANGO_URL") or e["ARANGO_URL"].split(" #")[0].strip(),
    "ARANGO_USERNAME": e["ARANGO_USERNAME"],
    "ARANGO_PASSWORD": e["ARANGO_PASSWORD"],
    "ARANGO_VERIFY_TLS": e.get("ARANGO_VERIFY_TLS", "true"),
    "OPENAI_API_KEY": e["OPENAI_API_KEY"],
    "ARLO_DB_NAME": e["DB"],
    "ARLO_PROJECT": e.get("ARLO_PROJECT", "arlokb"),
    "ARLO_PUBLIC_URL": e["ROUTE"],
    "ARLO_SYNC_SCHEDULE": e.get("ARLO_SYNC_SCHEDULE", "0 0 * * 6"),
    "ARLO_CODE_REF": e.get("ARLO_CODE_REF", "main"),
    "ARLO_CORPUS_IN_DB": "true",
}
if e.get("GITHUB_TOKEN"):  # only needed while the repository is private
    env["GITHUB_TOKEN"] = e["GITHUB_TOKEN"]
if e.get("ARLO_IMAGE_PULL_SECRET"):
    env["imagePullSecrets"] = [e["ARLO_IMAGE_PULL_SECRET"]]
if e["MODE"] == "--dry-run":
    secret = ("PASSWORD", "KEY", "TOKEN")
    env = {k: ("***" if any(s in k for s in secret) and v else v) for k, v in env.items()}
print(json.dumps({"env": env}, indent=1))
PY
)"

if [[ "$MODE" == "--dry-run" ]]; then
  echo "POST $PLATFORM/_platform/acp/v1/uds"
  echo "$PAYLOAD"
  echo
  echo "Arlo would be at:  $ROUTE/       (Ask Arlo: $ROUTE/ask, admin: $ROUTE/admin)"
  exit 0
fi

echo "Deploying $ARLO_IMAGE as '$NAME' in database '$DB' ..."
TOKEN="$(token)"
# The payload carries secrets: through stdin, never on a command line.
printf '%s' "$PAYLOAD" | "${CURL[@]}" -X POST "$PLATFORM/_platform/acp/v1/uds" -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" -d @- | python3 -m json.tool
echo
echo "Arlo:      $ROUTE/"
echo "Ask Arlo:  $ROUTE/ask"
echo "Admin:     $ROUTE/admin"
echo "Also in the platform's Apps catalog as 'Arlo'."
