#!/usr/bin/env bash
# Build Arlo's code package for the data platform's Python runtime (Container Manager,
# "bring your own code", base image py12base):
#
#   deploy/byoc/package.sh [output.tar.gz]      default: dist/arlo-platform.tar.gz
#
# Needs Docker. The package is built inside the platform's own base image, so the compiled
# dependencies match it. It holds Arlo's code and config from this working tree, the
# dependencies the base image lacks (the_venv/), and the entry point (platform_main.py).
# ARLO_PLATFORM_ARCH=linux/amd64 (default) or linux/arm64: the platform's CPU architecture.
# ARLO_PACKAGE_ENV=<file>: settings to bundle as the service's .env (deploy.sh writes it).
set -euo pipefail
cd "$(dirname "$0")/../.."

OUT="${1:-dist/arlo-platform.tar.gz}"
ARCH="${ARLO_PLATFORM_ARCH:-linux/amd64}"
BASE="${ARLO_BASE_IMAGE:-arangodb/py12base:latest}"

STAGE="$(mktemp -d)"
trap 'rm -rf "$STAGE"' EXIT
mkdir -p "$STAGE/arlo"
tar -c --exclude __pycache__ --exclude '*.egg-info' --exclude '.DS_Store' \
  pyproject.toml README.md platform_main.py src config | tar -x -C "$STAGE/arlo"
cp deploy/byoc/prepare.sh "$STAGE/prepare.sh"
# The service's settings, when given: the platform does not pass the deploy request's env to
# code-based services, so they travel in the package as arlo/.env (the package is then a secret).
if [[ -n "${ARLO_PACKAGE_ENV:-}" ]]; then
  install -m 600 "$ARLO_PACKAGE_ENV" "$STAGE/arlo/.env"
fi

echo "Building the package in $BASE ($ARCH) ..." >&2
docker run --rm --platform "$ARCH" -u root -v "$STAGE:/stage" --entrypoint bash "$BASE" /stage/prepare.sh >&2

mkdir -p "$(dirname "$OUT")"
install -m 600 "$STAGE/out/arlo.tar.gz" "$OUT"
echo "$OUT ($(du -h "$OUT" | cut -f1))" >&2
