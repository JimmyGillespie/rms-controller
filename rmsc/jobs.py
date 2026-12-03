"""Long runs (location AAL, PLT / ELT) as background jobs.

The page no longer blocks while RMS is read: it shows live progress, a refresh or a closed tab does not lose the run, and the finished
result is still there when the user comes back (one job per user and feature is kept in the server process). No Streamlit in here.
"""
from __future__ import annotations

import threading
import time
import traceback
from typing import Callable, Optional

_JOBS: dict = {}
_LOCK = threading.Lock()


class Job:
    def __init__(self, feature: str, owner: str, title: str = ""):
        self.feature, self.owner, self.title = feature, owner, title
        self.state, self.frac, self.text = "pending", 0.0, "Starting..."
        self.result, self.error, self.trace = None, "", ""
        self.t0, self.t1 = time.time(), None
        self._lock = threading.Lock()

    # a Job can stand in for st.progress(): job.progress(0.4, text="...")
    def progress(self, frac, text: Optional[str] = None) -> None:
        with self._lock:
            self.frac = max(0.0, min(float(frac or 0.0), 1.0))
            if text is not None:
                self.text = text

    @property
    def running(self) -> bool:
        return self.state in ("pending", "running")

    @property
    def seconds(self) -> float:
        return (self.t1 or time.time()) - self.t0

    @property
    def elapsed_text(self) -> str:
        s = int(self.seconds)
        return f"{s // 60}:{s % 60:02d}"

    def start(self, fn: Callable, *args, **kw) -> None:
        self.state = "running"

        def run():
            try:
                self.result = fn(self, *args, **kw)
                self.state = "done"
            except Exception as exc:                                              # noqa: BLE001
                self.error = f"{type(exc).__name__}: {exc}"
                self.trace = "".join(traceback.format_exc().splitlines(True)[-8:])
                self.state = "failed"
            finally:
                self.t1 = time.time()
                self.frac = 1.0 if self.state == "done" else self.frac

        threading.Thread(target=run, daemon=True, name=f"job-{self.feature}").start()


def start(feature: str, owner: str, fn: Callable, *args, title: str = "", **kw) -> tuple:
    """-> (job, started). If one is already running for this user and feature, that one is returned and nothing new is started."""
    with _LOCK:
        cur = _JOBS.get((owner, feature))
        if cur is not None and cur.running:
            return cur, False
        job = Job(feature, owner, title)
        _JOBS[(owner, feature)] = job
    job.start(fn, *args, **kw)
    return job, True


def latest(owner: str, feature: str) -> Optional[Job]:
    return _JOBS.get((owner, feature))


def clear(owner: str, feature: str) -> None:
    with _LOCK:
        cur = _JOBS.get((owner, feature))
        if cur is not None and not cur.running:
            _JOBS.pop((owner, feature), None)
