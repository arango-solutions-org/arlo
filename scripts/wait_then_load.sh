#!/bin/sh
# Wait for the project's running import to finish on the server, then finish the category with `arlo load`.
# Detached with nohup so an editor or terminal restart does not stop it.
#   scripts/wait_then_load.sh CATEGORY LOGFILE
cd "$(dirname "$0")/.." || exit 1
CATEGORY=$1; LOG=$2
{
  echo "== waiting for the running import on the server ($(date '+%H:%M'))"
  PYTHONUNBUFFERED=1 .venv/bin/python - <<'PY'
import time
from arlo.cdp import Platform
p = Platform(log=print)
last = None
while True:
    try:
        s = p._importer_orchestration()
    except Exception as exc:  # transient network errors: keep waiting
        print(f"   ! status check failed: {exc}", flush=True); time.sleep(60); continue
    line = f"   . knowledge graph: {s.get('status')} {s.get('completed')}/{s.get('totalJobs')} partitions, {s.get('failed')} failed"
    if line != last:
        print(line, flush=True); last = line
    if s.get("status") not in ("running", "pending", "starting"):
        break
    time.sleep(60)
PY
  echo "== finishing with arlo load --category $CATEGORY ($(date '+%H:%M'))"
  PYTHONUNBUFFERED=1 .venv/bin/arlo load --category "$CATEGORY"
  echo "EXIT CODE: $?"
} >>"$LOG" 2>&1
