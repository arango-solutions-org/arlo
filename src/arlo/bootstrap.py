"""
Run Arlo from the latest code on GitHub instead of the code baked into the image:

    python -m arlo.bootstrap sync --trigger schedule

  1. shallow-clone ARLO_CODE_REPO at ARLO_CODE_REF (default: main) into /tmp
  2. install it into /tmp/arlo-code (with its dependencies only when they differ
     from the image's), and use its config/ (sources.yaml, smoke questions)
  3. run `arlo <args>` with that code

If any step fails, the image's own code runs instead, so a bad push or an
unreachable GitHub never skips the weekly sync. ARLO_CODE_REF="" turns the
update off. GITHUB_TOKEN (contents: read) is needed for a private repository.
"""
from __future__ import annotations

import os
import subprocess
import sys
import tomllib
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
        subprocess.run(["rm", "-rf", str(WORK), str(TARGET)], check=True)
        _run(git + ["clone", "--quiet", "--depth", "1", "--branch", ref, repo, str(WORK)])
        commit = _run(["git", "-C", str(WORK), "log", "-1", "--format=%h %cI %s"]).strip()
        same_deps = _requirements(WORK / "pyproject.toml") <= _image_requirements()
        pip = [sys.executable, "-m", "pip", "install", "--quiet", "--disable-pip-version-check",
               "--no-cache-dir", "--target", str(TARGET)]
        _run(pip + (["--no-deps"] if same_deps else []) + [f"{WORK}[gdrive]"])
        env = dict(os.environ)
        env["PYTHONPATH"] = str(TARGET) + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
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
