#!/bin/bash
# Runs inside the platform's base image (arangodb/py12base), called by package.sh:
# installs Arlo's dependencies the way the platform's ServiceMaker does, keeps only the
# files they add to the runtime's environment, and writes the archive to /stage/out.
set -euo pipefail

# git, for the dependency installed from GitHub (arango-ai-sdk); only in this build container.
apt-get update -qq && apt-get install -y -qq git >/dev/null
cp -r /stage/arlo /project/arlo
chown -R user:user /project

su user -s /bin/bash -c '
set -euo pipefail
curl -LsSf https://astral.sh/uv/install.sh | sh >/dev/null 2>&1
. /home/user/.local/bin/env
. /home/user/the_venv/bin/activate
cd /project/arlo
UV_HTTP_TIMEOUT=600 uv pip install --quiet -c /home/user/constraints.txt -r pyproject.toml

# The base environment must be unchanged; what was added moves to /project/the_venv,
# where the platform puts it on PYTHONPATH.
cd /home/user
sha256sum --quiet -c sums_sha256
find the_venv -type f -print0 | xargs -0 sha256sum | sort > /tmp/after
sort sums_sha256 | comm -13 - /tmp/after | cut -c67- > /tmp/new
mkdir -p /project/the_venv
while IFS= read -r f; do
  mkdir -p "/project/$(dirname "$f")"
  cp "$f" "/project/$f"
done < /tmp/new
echo "/project/arlo/platform_main.py" > /project/entrypoint
cd /project
tar czf /tmp/arlo.tar.gz the_venv entrypoint arlo
'
mkdir -p /stage/out
cp /tmp/arlo.tar.gz /stage/out/arlo.tar.gz
