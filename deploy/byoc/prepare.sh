#!/bin/bash
# Runs inside the platform's base image (arangodb/py12base), called by package.sh:
# installs Arlo's dependencies the way the platform's ServiceMaker does, keeps only the
# files they add to the runtime's environment, and writes the archive to /stage/out.
set -euo pipefail

# git: for the dependency installed from GitHub (arango-ai-sdk), and bundled into the package
# (gitbin/): the runtime has no git and runs as a non-root user, but the git sources (docs-hugo)
# and the release dates (branches of arangodb/arangodb) need it. Bundled: git, its HTTPS helper,
# the libraries they need that the base image lacks (gitbin/lib), and a wrapper (gitbin/git)
# that gives only git those libraries.
find / -xdev -name "*.so*" -path "*lib*" 2>/dev/null | sort > /tmp/libs_before
apt-get update -qq && apt-get install -y -qq --no-install-recommends git ca-certificates >/dev/null
mkdir -p /project/gitbin/core /project/gitbin/lib
cp /usr/bin/git /usr/lib/git-core/git-remote-http /usr/lib/git-core/git-remote-https /project/gitbin/core/
cp -r /usr/share/git-core/templates /project/gitbin/templates
for bin in /usr/bin/git /usr/lib/git-core/git-remote-https; do
  ldd "$bin" | awk '$3 ~ /^\// {print $3}'
done | sort -u | while read -r lib; do
  real="$(readlink -f "$lib")"
  if ! grep -qxF "$real" /tmp/libs_before && ! grep -qxF "$lib" /tmp/libs_before; then
    cp -L "$lib" /project/gitbin/lib/
  fi
done
cat > /project/gitbin/git <<'WRAP'
#!/bin/sh
# Bundled git (deploy/byoc/prepare.sh): its own libraries for git only, not for the Python service.
here="$(dirname "$(readlink -f "$0")")"
export LD_LIBRARY_PATH="$here/lib${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
export GIT_EXEC_PATH="$here/core" GIT_TEMPLATE_DIR="${GIT_TEMPLATE_DIR:-$here/templates}"
exec "$here/core/git" "$@"
WRAP
chmod 755 /project/gitbin/git
echo "bundled git with $(ls /project/gitbin/lib | wc -l) libraries: $(ls /project/gitbin/lib | tr '\n' ' ')"
if LD_LIBRARY_PATH=/project/gitbin/lib ldd /project/gitbin/core/git-remote-https | grep -q "not found"; then
  echo "bundled git misses a library:" >&2; LD_LIBRARY_PATH=/project/gitbin/lib ldd /project/gitbin/core/git-remote-https | grep "not found" >&2; exit 1
fi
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
tar czf /tmp/arlo.tar.gz the_venv entrypoint arlo gitbin
'
mkdir -p /stage/out
cp /tmp/arlo.tar.gz /stage/out/arlo.tar.gz
