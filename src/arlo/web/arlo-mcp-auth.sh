#!/bin/sh
# Claude Code `headersHelper` for Arlo's MCP endpoint on the data platform (…/arlo/mcp).
#
# Why: the platform's gateway accepts only a platform JWT (no Basic auth) on every request, and a
# JWT lasts 1 hour. Claude Code runs this script when it connects, and again when a call gets
# 401 (then retries the call), so a fresh JWT is fetched exactly when one is needed. The script
# runs for a moment and exits: nothing stays running on the laptop, unlike `arlo mcp` (stdio,
# ~60 MB per open Claude Code session).
#
# Prints {"Authorization": "bearer <jwt>"} on stdout (Claude Code's headersHelper format; it
# allows 10 s). The platform is taken from the MCP server's URL, which Claude Code passes in
# CLAUDE_CODE_MCP_SERVER_URL; ARLO_PLATFORM_URL overrides it.
#
# The password is read from the macOS Keychain, so it is not stored in plain text in
# ~/.claude.json. Store it once:
#     security add-generic-password -U -s arlo-mcp -a arlo-reader -w
# Elsewhere (Linux), or to override, set ARLO_API_PASSWORD. ARLO_API_USERNAME defaults to
# arlo-reader.
#
# Register with Claude Code:
#     claude mcp add-json arlo --scope user '{"type": "http",
#       "url": "https://<platform>:8529/_service/uds/_db/arlo/arlo/mcp",
#       "headersHelper": "/path/to/arlo/scripts/arlo-mcp-auth.sh"}'
set -eu

user="${ARLO_API_USERNAME:-arlo-reader}"
url="${ARLO_PLATFORM_URL:-${CLAUDE_CODE_MCP_SERVER_URL:-}}"
[ -n "$url" ] || { echo "arlo-mcp-auth: no platform URL (CLAUDE_CODE_MCP_SERVER_URL or ARLO_PLATFORM_URL)" >&2; exit 1; }
# scheme://host[:port] of the MCP URL: the login endpoint is the platform's /_open/auth
platform=$(printf '%s' "$url" | sed -E 's#^(https?://[^/]+).*#\1#')

password="${ARLO_API_PASSWORD:-}"
if [ -z "$password" ] && command -v security >/dev/null 2>&1; then
  password=$(security find-generic-password -s arlo-mcp -a "$user" -w 2>/dev/null || true)
fi
[ -n "$password" ] || { echo "arlo-mcp-auth: no password for $user: run 'security add-generic-password -U -s arlo-mcp -a $user -w' or set ARLO_API_PASSWORD" >&2; exit 1; }

# The login body is built by python3 (in macOS and every Linux image) so a password with quotes
# or backslashes stays valid JSON, and the JWT is read from the answer the same way (no jq).
body=$(ARLO_U="$user" ARLO_P="$password" python3 -c 'import json, os; print(json.dumps({"username": os.environ["ARLO_U"], "password": os.environ["ARLO_P"]}))')
# Insecure TLS only when asked (Developer Edition's self-signed certificate), as for Arlo itself.
insecure=""
case "${ARANGO_VERIFY_TLS:-true}" in false|0|no) insecure="-k" ;; esac
answer=$(printf '%s' "$body" | curl -sS $insecure -m 8 -X POST -H 'Content-Type: application/json' --data-binary @- "$platform/_open/auth") \
  || { echo "arlo-mcp-auth: cannot reach $platform" >&2; exit 1; }
printf '%s' "$answer" | python3 -c '
import json, sys
try:
    jwt = json.load(sys.stdin)["jwt"]
except Exception:
    sys.exit("arlo-mcp-auth: login refused (check the user and password)")
print(json.dumps({"Authorization": "bearer " + jwt}))'
