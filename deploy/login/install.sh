#!/usr/bin/env bash
# Install (or replace) Arlo's public sign-in page as a Foxx service at /_db/<ARLO_DB_NAME>/arlo/.
#
#   deploy/login/install.sh             install or replace
#   deploy/login/install.sh --remove    uninstall
#
# Why: the platform gateway answers {"message":"Unauthorized"} for Arlo's route without a platform
# login, so people had to sign in to the platform UI first. ArangoDB serves Foxx routes without a
# login, so the sign-in page lives there and forwards to Arlo. Uses ARANGO_URL and Arlo's own
# login (ARANGO_USERNAME / ARANGO_PASSWORD, rw on the database) from .env.
set -euo pipefail
cd "$(dirname "$0")/../.."
if [[ -f .env ]]; then set -a; source .env >/dev/null 2>&1; set +a; fi
: "${ARANGO_URL:?set ARANGO_URL}" "${ARANGO_USERNAME:?set ARANGO_USERNAME}" "${ARANGO_PASSWORD:?set ARANGO_PASSWORD}"
PLATFORM="$(python3 -c 'import sys; from urllib.parse import urlsplit; u=urlsplit(sys.argv[1].split(" #")[0].strip()); print(f"{u.scheme}://{u.netloc}")' "$ARANGO_URL")"
DB="${ARLO_DB_NAME:-arlo}"
MOUNT="/arlo"
CURL=(curl -sS --fail-with-body)
[[ "${ARANGO_VERIFY_TLS:-true}" =~ ^(false|0|no)$ ]] && CURL+=(-k)

TOKEN="$(python3 -c 'import json,os; print(json.dumps({"username": os.environ["ARANGO_USERNAME"], "password": os.environ["ARANGO_PASSWORD"]}))' \
  | "${CURL[@]}" -X POST "$PLATFORM/_open/auth" -H "Content-Type: application/json" -d @- \
  | python3 -c 'import json,sys; print(json.load(sys.stdin)["jwt"])')"
API="$PLATFORM/_db/$DB/_api/foxx"
installed() { "${CURL[@]}" -o /dev/null "$API/service?mount=$MOUNT" -H "Authorization: Bearer $TOKEN" 2>/dev/null; }

if [[ "${1:-}" == "--remove" ]]; then
  installed && "${CURL[@]}" -X DELETE "$API/service?mount=$MOUNT" -H "Authorization: Bearer $TOKEN"
  echo "Removed $PLATFORM/_db/$DB$MOUNT/"
  exit 0
fi

ZIP="$(mktemp -d)/arlo-login.zip"
(cd deploy/login && zip -q "$ZIP" manifest.json index.js login.html)
if installed; then
  "${CURL[@]}" -X PUT "$API/service?mount=$MOUNT" -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/zip" --data-binary @"$ZIP" >/dev/null
else
  "${CURL[@]}" -X POST "$API?mount=$MOUNT" -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/zip" --data-binary @"$ZIP" >/dev/null
fi
rm -f "$ZIP"
echo "Sign in to Arlo at:  $PLATFORM/_db/$DB$MOUNT/"
