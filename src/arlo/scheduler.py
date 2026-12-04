"""
The weekly sync inside the query service (`arlo serve`), for platforms that run
long-lived services but no scheduled jobs (the CDP Container Manager).

    ARLO_SYNC_SCHEDULE="0 8 * * 6"     cron syntax, UTC: Saturday 08:00 ("" = off)

Each run is `python -m arlo.bootstrap sync --trigger schedule` in a child process:
the latest code from GitHub (falling back to the service's own), with the corpus
state restored from and saved to the database (state.py). A run that was missed
because the service was down (an upgrade, a restart) starts shortly after the
service comes back. The database lock in run_sync keeps runs from overlapping,
also with a sync started elsewhere (a laptop, the admin page).
"""
from __future__ import annotations

import subprocess
import sys
import threading
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

Log = Callable[[str], None]

CATCH_UP_DELAY = 120  # seconds after startup, so a crash loop does not start a sync every time
FIELD_RANGES = [(0, 59), (0, 23), (1, 31), (1, 12), (0, 7)]  # minute hour day month weekday (0 and 7 = Sunday)


# ---------------------------------------------------------------------------- cron
def _field(spec: str, low: int, high: int) -> set[int]:
    values: set[int] = set()
    for part in spec.split(","):
        part, _, step = part.partition("/")
        if part == "*":
            start, end = low, high
        elif "-" in part:
            start, end = (int(x) for x in part.split("-", 1))
        else:
            start = end = int(part)
        values.update(range(start, end + 1, int(step) if step else 1))
    if not values or min(values) < low or max(values) > high:
        raise ValueError(f"cron field {spec!r} out of range {low}-{high}")
    return values


def parse_cron(expression: str) -> list[set[int]]:
    fields = expression.split()
    if len(fields) != 5:
        raise ValueError(f"cron expression needs 5 fields (minute hour day month weekday): {expression!r}")
    parsed = [_field(f, lo, hi) for f, (lo, hi) in zip(fields, FIELD_RANGES)]
    parsed[4] = {d % 7 for d in parsed[4]}
    return parsed


def _matches(cron: list[set[int]], t: datetime) -> bool:
    minute, hour, day, month, weekday = cron
    return (t.minute in minute and t.hour in hour and t.day in day and t.month in month
            and (t.isoweekday() % 7) in weekday)


def next_run(cron: list[set[int]], after: datetime) -> datetime:
    t = after.replace(second=0, microsecond=0) + timedelta(minutes=1)
    for _ in range(60 * 24 * 366):
        if _matches(cron, t):
            return t
        t += timedelta(minutes=1)
    raise ValueError("cron expression never matches")


def previous_run(cron: list[set[int]], before: datetime) -> datetime:
    t = before.replace(second=0, microsecond=0)
    for _ in range(60 * 24 * 366):
        if _matches(cron, t):
            return t
        t -= timedelta(minutes=1)
    raise ValueError("cron expression never matches")


# ---------------------------------------------------------------------------- scheduler
class Scheduler:
    def __init__(self, expression: str, log: Log = print, command: list[str] | None = None,
                 on_finish: Callable[[], None] | None = None):
        self.expression = expression
        self.cron = parse_cron(expression)
        self.log = log
        self.command = command or [sys.executable, "-m", "arlo.bootstrap", "sync", "--trigger", "schedule"]
        self.on_finish = on_finish
        self.running = False
        self.last: dict = {}
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()

    def status(self) -> dict:
        now = datetime.now(UTC)
        return {
            "schedule": self.expression + " (UTC)",
            "next_run": next_run(self.cron, now).isoformat(),
            "running": self.running,
            "last": self.last,
        }

    def start(self) -> None:
        if self._thread:
            return
        self._thread = threading.Thread(target=self._loop, name="arlo-scheduler", daemon=True)
        self._thread.start()
        self.log(f"scheduler: sync on '{self.expression}' (UTC), next {next_run(self.cron, datetime.now(UTC)).isoformat()}")

    def stop(self) -> None:
        self._stop.set()

    def _missed(self, now: datetime) -> bool:
        """True when the last scheduled time passed without a scheduled run starting after it."""
        slot = previous_run(self.cron, now)
        try:
            from .store import get_db

            db = get_db(create=False)
            rows = list(db.aql.execute(
                "FOR r IN arlo_sync_runs FILTER r.trigger == 'schedule' SORT r.started_at DESC LIMIT 1 RETURN r.started_at"))
        except Exception as exc:  # no database yet: nothing to catch up on
            self.log(f"scheduler: cannot check past runs ({exc})")
            return False
        if not rows:
            return False  # never ran on a schedule: wait for the first slot
        last = datetime.fromisoformat(rows[0].replace("Z", "+00:00"))
        return last < slot

    def _loop(self) -> None:
        now = datetime.now(UTC)
        due = now + timedelta(seconds=CATCH_UP_DELAY) if self._missed(now) else next_run(self.cron, now)
        if due < next_run(self.cron, now):
            self.log(f"scheduler: the run of {previous_run(self.cron, now).isoformat()} was missed; starting at {due.isoformat()}")
        while not self._stop.is_set():
            wait = (due - datetime.now(UTC)).total_seconds()
            if wait > 0:
                self._stop.wait(min(wait, 60))
                continue
            self.run()
            due = next_run(self.cron, datetime.now(UTC))

    def run(self) -> int:
        """One sync in a child process; its output goes to this service's log."""
        if self.running:
            return -1
        self.running = True
        started = datetime.now(UTC)
        self.log(f"scheduler: sync started ({' '.join(self.command[1:])})")
        try:
            process = subprocess.Popen(self.command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            assert process.stdout is not None
            for line in process.stdout:
                self.log(f"sync | {line.rstrip()}")
            code = process.wait()
        except Exception as exc:
            self.log(f"scheduler: sync could not start: {exc}")
            code = -2
        finally:
            self.running = False
        self.last = {"started_at": started.isoformat(), "finished_at": datetime.now(UTC).isoformat(), "exit_code": code}
        if self.on_finish:
            try:
                self.on_finish()
            except Exception:
                pass
        self.log(f"scheduler: sync finished with exit code {code}; next {next_run(self.cron, datetime.now(UTC)).isoformat()}")
        return code


_scheduler: Scheduler | None = None


def start_scheduler(expression: str, log: Log = print, on_finish: Callable[[], None] | None = None) -> Scheduler | None:
    global _scheduler
    if not expression.strip():
        return None
    if _scheduler is None:
        _scheduler = Scheduler(expression.strip(), log, on_finish=on_finish)
        _scheduler.start()
    return _scheduler


def current() -> Scheduler | None:
    return _scheduler
