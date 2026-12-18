"""
Arlo's entry point on the data platform's Python runtime (Container Manager, code upload):
the platform unpacks the archive built by deploy/byoc/package.sh into /project and runs
`python /project/arlo/platform_main.py`. It starts the web service and its weekly sync
scheduler, as the container image does with `arlo serve`.
"""
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
SRC = HERE / "src"

# Arlo's code is not installed into the runtime's environment, only its dependencies:
# put it on the path for this process and for the sync subprocesses it starts.
sys.path.insert(0, str(SRC))
os.environ["PYTHONPATH"] = os.pathsep.join(p for p in (str(SRC), os.environ.get("PYTHONPATH", "")) if p)
# git, bundled by deploy/byoc/prepare.sh (the runtime has none): for the git sources and release dates.
GITBIN = HERE.parent / "gitbin"
if (GITBIN / "git").is_file():
    os.environ["PATH"] = os.pathsep.join((str(GITBIN), os.environ.get("PATH", "")))  # gitbin/git sets up the rest
os.environ.setdefault("ARLO_DATA_DIR", "/tmp/arlo-data")  # scratch only: the corpus state lives in the database
os.environ.setdefault("ARLO_SOURCES_FILE", str(HERE / "config" / "sources.yaml"))

from arlo.cli import main  # noqa: E402

sys.exit(main(["serve", "--host", "0.0.0.0", "--port", os.environ.get("PORT", "8000")]))
