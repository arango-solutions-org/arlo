"""
Run Arlo from the latest code on GitHub instead of the code baked into the image:

    python -m arlo.bootstrap sync --trigger schedule

  1. shallow-clone ARLO_CODE_REPO at ARLO_CODE_REF (default: main) into /tmp, or
     download GitHub's archive of it where there is no git (the platform's Python runtime)
  2. run its code from there when its dependencies are the ones already installed;
     otherwise install it with its dependencies into /tmp/arlo-code (needs pip).
     Use its config/ (sources.yaml, smoke questions)
  3. run `arlo <args>` with that code

If any step fails, the image's own code runs instead, so a bad push or an
unreachable GitHub never skips the weekly sync. ARLO_CODE_REF="" turns the
update off. GITHUB_TOKEN (contents: read) is needed for a private repository.
"""
from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tomllib
import urllib.request
from pathlib import Path

WORK = Path(os.environ.get("ARLO_CODE_DIR", "/tmp/arlo-src"))
TARGET = Path(os.environ.get("ARLO_CODE_TARGET", "/tmp/arlo-code"))
DEFAULT_REPO = "https://github.com/arango-solutions-org/arlo.git"


def say(message: str) -> None:
    print(f"[bootstrap] {message}", file=sys.stderr, flush=True)


def _run(cmd: list[str], **kwargs) -> str:
    return subprocess.run(cmd, check=True, capture_output=True, text=True, timeout=600, **kwargs).stdout


def _requirements(pyproject: Path) -> set[str]:
    project = tomllib.loads(pyproject.read_text(encoding="utf-8"))["project"]
    deps = set(project.get("dependencies", []))
    deps |= set(project.get("optional-dependencies", {}).get("gdrive", []))
    return {d.replace(" ", "") for d in deps}


def _image_requirements() -> set[str]:
    """The dependencies the image was built with (its pyproject.toml, copied to /app)."""
    for candidate in (Path("/app/pyproject.toml"), Path(__file__).resolve().parents[2] / "pyproject.toml"):
        if candidate.is_file():
            return _requirements(candidate)
    return set()


def _github(repo: str) -> str:
    """owner/name of a github.com repository URL."""
    path = repo.split("github.com", 1)[1].lstrip(":/")
    return path[:-4] if path.endswith(".git") else path


def _download(repo: str, ref: str, token: str) -> str:
    """Unpack GitHub's archive of repo@ref into WORK; a description of the commit."""
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    name = _github(repo)

    def get(url: str, accept: str = "") -> bytes:
        request = urllib.request.Request(url, headers={**headers, **({"Accept": accept} if accept else {})})
        with urllib.request.urlopen(request, timeout=120) as response:
            return response.read()

    commit = json.loads(get(f"https://api.github.com/repos/{name}/commits/{ref}", "application/vnd.github+json"))
    sha = commit["sha"]
    with tarfile.open(fileobj=io.BytesIO(get(f"https://api.github.com/repos/{name}/tarball/{sha}")), mode="r:gz") as tar:
        tar.extractall(WORK.parent / "arlo-download", filter="data")
    (top,) = (WORK.parent / "arlo-download").iterdir()
    top.rename(WORK)
    (WORK.parent / "arlo-download").rmdir()
    info = commit["commit"]
    return f"{sha[:7]} {info['committer']['date']} {info['message'].splitlines()[0]}"


def fetch() -> dict[str, str] | None:
    """Clone and install the latest code; the environment to run it with, or None to use the image's."""
    ref = os.environ.get("ARLO_CODE_REF", "main").strip()
    if not ref:
        say("ARLO_CODE_REF is empty: running the image's code")
        return None
    repo = os.environ.get("ARLO_CODE_REPO", DEFAULT_REPO)
    token = os.environ.get("GITHUB_TOKEN", "")
    git = ["git"]
    if token:  # passed as a header, never written to .git/config or shown in a URL
        git += ["-c", f"http.extraHeader=Authorization: Bearer {token}"]
    try:
        for path in (WORK, TARGET, WORK.parent / "arlo-download"):
            shutil.rmtree(path, ignore_errors=True)
        if shutil.which("git"):
            _run(git + ["clone", "--quiet", "--depth", "1", "--branch", ref, repo, str(WORK)])
            commit = _run(["git", "-C", str(WORK), "log", "-1", "--format=%h %cI %s"]).strip()
        else:
            commit = _download(repo, ref, token)
        same_deps = _requirements(WORK / "pyproject.toml") <= _image_requirements()
        if same_deps:  # nothing to install: run the code from the checkout
            code_path = WORK / "src"
        else:
            pip = [sys.executable, "-m", "pip", "install", "--quiet", "--disable-pip-version-check",
                   "--no-cache-dir", "--target", str(TARGET)]
            _run(pip + [f"{WORK}[gdrive]"])
            code_path = TARGET
        env = dict(os.environ)
        env["PYTHONPATH"] = str(code_path) + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
        env["ARLO_SOURCES_FILE"] = str(WORK / "config" / "sources.yaml")
        # The new code must at least import before the sync is handed to it.
        _run([sys.executable, "-c", "import arlo.cli"], env=env)
        say(f"running {repo.rsplit('/', 1)[-1]}@{ref}: {commit}" + ("" if same_deps else " (dependencies updated)"))
        return env
    except Exception as exc:
        detail = getattr(exc, "stderr", "") or str(exc)
        if token:
            detail = detail.replace(token, "***")
        say(f"could not use the latest code ({detail.strip()[-500:]}); running the image's code")
        return None


def main() -> None:
    args = sys.argv[1:]
    env = fetch()
    code = "import sys; from arlo.cli import main; sys.exit(main())"
    os.execvpe(sys.executable, [sys.executable, "-c", code, *args], env if env is not None else dict(os.environ))


if __name__ == "__main__":
    main()
