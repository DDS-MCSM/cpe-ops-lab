"""``cpeops.launcher`` — the portal's single subprocess gateway (F-26,
D-25, S-10b contract §2).

Before this module, ``POST /api/jobs`` called ``subprocess.Popen``
directly: three clicks meant three ``cpeops batch`` processes racing over
a data root with one writer, against a local LM Studio that answers one
request at a time. The RAW-100 trial measured the ceiling: **2 workers
survive, the 3rd collapses** (timeouts in cascade, orphaned jobs).

``Launcher`` is the only place the portal spawns a subprocess. It keeps a
FIFO queue in memory (one instance per running server — this is a portal
concurrency limit, not a system-wide lock) and starts the next launch only
when fewer than ``policy.launch.max_concurrent`` are already running. A
session's own ``cpeops batch`` from the terminal is untouched and stays
responsible for its own concurrency (playbook §3).

No new thread: the queue is pumped — reap finished processes, then start
as many queued launches as the budget allows — on every call to
:meth:`Launcher.launch` or :meth:`Launcher.poll`, which ``cpeops.web``
calls from every ``POST /api/jobs`` and ``GET /api/jobs*`` request. This is
the same ``Popen.poll()`` pattern the Today view already uses for jobs
(no timer, nothing to leak if the server stops).

F-24 (complete, S-10b contract §3): every launch also gets a **state file**
(``data/jobs/launch-<ts>-<stage>.json``, next to its log) — the same
one-writer, atomic-rewrite discipline as :class:`cpeops.jobs.JobStore`
(``.tmp`` + ``os.replace``, F-23) — so the operator can see a launch that
failed or processed nothing without watching the terminal: a failed launch
always carries an ``error`` naming what happened plus the log's last few
lines."""

from __future__ import annotations

import json
import subprocess
import sys
import threading
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from .config import Paths
from .jobs import JobStore
from .records import atomic_write_text, utc_now

BATCH_STAGES = ("l0", "l1", "l2")
DEFAULT_LOG_TAIL = 40


class LauncherError(ValueError):
    """A launch is refused before anything is queued or spawned."""


def _default_clock() -> datetime:
    return datetime.now(timezone.utc)


def _file_stamp(now: datetime) -> str:
    return now.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def tail_lines(path: Path, n: int) -> list[str]:
    """The last ``n`` lines of ``path`` — read-only, never the whole file
    handed back to a caller (contract §3: ``GET .../log?tail=N``)."""
    if not path.is_file():
        return []
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    lines = text.splitlines()
    return lines[-n:] if n > 0 else []


@dataclass
class Launch:
    """One ``POST /api/jobs`` request, from ``queued`` to a terminal
    state. Everything the API/UI needs to show one row (contract §3 adds
    ``jobs``/``error`` on top of this at finalisation)."""

    launch_id: str
    batch_id: str
    stage: str
    record_ids: list[str]
    identity: str
    provider: str | None
    model: str | None
    log_path: Path
    state_path: Path
    queued_at: str
    state: str = "queued"                       # queued | running | done | skipped | failed
    started_at: str | None = None
    finished_at: str | None = None
    pid: int | None = None
    exit_code: int | None = None
    error: str | None = None
    jobs: dict[str, int] | None = None
    proc: Any = field(default=None, repr=False, compare=False)

    def to_api(self, *, position: int = 0) -> dict[str, Any]:
        out = {"launch_id": self.launch_id, "batch_id": self.batch_id, "stage": self.stage,
              "record_ids": self.record_ids, "log": str(self.log_path),
              "launched_at": self.queued_at, "state": self.state, "position": position,
              "pid": self.pid}
        if self.error is not None:
            out["error"] = self.error
        return out

    def to_state_dict(self) -> dict[str, Any]:
        """The full per-launch state file (contract §3): everything the
        ``GET /api/jobs/launches`` list and the Today UI's Launches table
        need, rewritten whole on every state change (F-23 discipline)."""
        return {"launch_id": self.launch_id, "batch_id": self.batch_id, "stage": self.stage,
               "record_ids": self.record_ids, "identity": self.identity, "provider": self.provider,
               "model": self.model, "state": self.state, "queued_at": self.queued_at,
               "started_at": self.started_at, "finished_at": self.finished_at, "pid": self.pid,
               "exit_code": self.exit_code, "log": str(self.log_path), "jobs": self.jobs,
               "error": self.error}


@dataclass
class Launcher:
    """One per running ``cpeops web`` server. ``jobs`` (the ``JobStore``)
    is optional only so a launcher can be built before a job counter
    exists in a test; ``cmd_web`` always supplies it — without it, a
    finished launch's ``jobs`` field stays ``None`` (contract §3 needs it
    to tell ``done`` from ``failed: zero records processed``). ``provider_config``
    is the server's own ``--provider-config`` (F-32): without it the child
    ``cpeops batch`` process falls back to the default ``config/providers.yml``
    instead of the one the server was started with, and ``index.*``
    (resolved relative to ``--data``) points at the wrong snapshot."""

    paths: Paths
    max_concurrent: int = 1
    jobs: "JobStore | None" = None
    provider_config: "str | None" = None
    clock: Callable[[], datetime] = _default_clock
    _queue: list[str] = field(default_factory=list)
    _launches: dict[str, Launch] = field(default_factory=dict)
    # The web server answers each request on its own thread and every poll
    # pumps the queue: two polls that saw the same finished process both
    # wrote its state file through the same ``.tmp`` name, and the second
    # ``os.replace`` failed (FileNotFoundError, seen live 2026-12-11 on a
    # launch that failed at once). One pump at a time.
    _lock: threading.RLock = field(default_factory=threading.RLock, repr=False, compare=False)

    def _now(self) -> datetime:
        return self.clock()

    def launches(self, limit: int = 50) -> list[dict[str, Any]]:
        """Most recent first (``queued_at`` desc, capped at ``limit``):
        every launch's **state file** on disk (contract §3 — a launch from
        an earlier server run is still there) merged with whatever this
        process still holds live (so a ``queued``/``running`` launch that
        has not been written yet, or a ``position`` this process alone
        knows, are not missed)."""
        self.poll()
        by_id: dict[str, dict[str, Any]] = {}
        directory = self.paths.under_data("data/jobs")
        if directory.is_dir():
            for p in directory.glob("launch-*.json"):
                try:
                    data = json.loads(p.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    continue
                if isinstance(data, dict) and data.get("launch_id"):
                    by_id[data["launch_id"]] = data
        for launch in self._launches.values():
            data = launch.to_state_dict()
            data["position"] = self.position_of(launch)
            by_id[launch.launch_id] = data
        items = list(by_id.values())
        items.sort(key=lambda d: d.get("queued_at") or "", reverse=True)
        return items[:limit]

    def get(self, launch_id: str) -> Launch | None:
        return self._launches.get(launch_id)

    def log_tail(self, launch_id: str, n: int = DEFAULT_LOG_TAIL) -> list[str] | None:
        """The last ``n`` lines of one launch's log, or ``None`` when the
        launch is unknown (this process's memory first, else its state
        file on disk — a launch from an earlier server run). The log and
        state file share ``launch_id`` as their basename (see
        :meth:`launch`), so a known id resolves without scanning."""
        launch = self._launches.get(launch_id)
        if launch is not None:
            return tail_lines(launch.log_path, n)
        state_path = self.paths.under_data(f"data/jobs/launch-{launch_id}.json")
        if not state_path.is_file():
            return None
        try:
            data = json.loads(state_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        log = data.get("log") if isinstance(data, dict) else None
        return tail_lines(Path(log), n) if log else None

    def position_of(self, launch: Launch) -> int:
        """0 = running now (or already terminal). A still-``queued`` launch
        counts every running slot ahead of it plus its own FIFO rank, so
        "how many launches are ahead of me" reads the same whether they are
        running or merely queued."""
        if launch.launch_id not in self._queue:
            return 0
        return len(self._running()) + self._queue.index(launch.launch_id)

    # ------------------------------------------------------------ launch

    def launch(self, *, record_ids: list[str], stage: str, identity: str,
              provider: str | None = None, model: str | None = None) -> Launch:
        with self._lock:
            return self._launch(record_ids=record_ids, stage=stage, identity=identity,
                                provider=provider, model=model)

    def _launch(self, *, record_ids: list[str], stage: str, identity: str,
                provider: str | None = None, model: str | None = None) -> Launch:
        """Queue one launch and pump immediately — with an empty queue and
        a free concurrency slot this starts the subprocess synchronously,
        same as before this module existed (§2: "no change to the
        subprocess itself"). Refuses a duplicate against a **queued**
        launch (double-click); never against a **running** one — a
        resolve-again relaunch of the same selection is legitimate."""
        if stage not in BATCH_STAGES:
            raise LauncherError(f"jobs: stage must be one of {BATCH_STAGES}, got {stage!r}")
        if not record_ids:
            raise LauncherError("jobs: record_ids is required")
        for queued_id in self._queue:
            existing = self._launches[queued_id]
            if existing.record_ids == record_ids and existing.stage == stage:
                raise LauncherError(
                    f"jobs: a {stage} launch for {record_ids} is already queued ({existing.launch_id})")
        now = self._now()
        stamp = _file_stamp(now)
        # The launch id carries its own random suffix (unlike the old F-24
        # partial fix, which named the log only "<ts>-<stage>" and collides
        # when two launches of the same stage land in the same wall-clock
        # second — observed live in this session's S-10b verification: the
        # second launch's state file silently overwrote the first's). Log
        # and state file share the launch id as their basename instead, so
        # "same prefix" (contract §3) also means "never the same file".
        launch_id = f"{stamp}-{stage}-{uuid.uuid4().hex[:6]}"
        batch_id = f"{stage}-web-{stamp}-{uuid.uuid4().hex[:6]}"
        log_path = self.paths.under_data(f"data/jobs/launch-{launch_id}.log")
        state_path = self.paths.under_data(f"data/jobs/launch-{launch_id}.json")
        launch = Launch(launch_id=launch_id, batch_id=batch_id, stage=stage,
                        record_ids=list(record_ids), identity=identity, provider=provider,
                        model=model, log_path=log_path, state_path=state_path, queued_at=utc_now(now))
        self._launches[launch_id] = launch
        self._queue.append(launch_id)
        self._write_state(launch)
        self.poll()
        return launch

    def _write_state(self, launch: Launch) -> None:
        """Rewrite ``launch.state_path`` whole — same atomic-tmp-rename
        discipline as :class:`cpeops.jobs.JobStore` (F-23: a reader mid-write
        must always see either the old or the new content, never a partial
        parse)."""
        atomic_write_text(launch.state_path, json.dumps(launch.to_state_dict(), ensure_ascii=False, indent=1) + "\n")

    # ------------------------------------------------------------ pump

    def poll(self) -> None:
        """Reap any launch whose process has exited, then start as many
        queued launches as the concurrency budget allows. Called from
        every request instead of a background thread (module doc)."""
        with self._lock:
            self._reap()
            self._start_next()

    def _running(self) -> list[Launch]:
        return [l for l in self._launches.values() if l.state == "running"]

    def _reap(self) -> None:
        for launch in self._running():
            if launch.proc is None:
                continue
            exit_code = launch.proc.poll()
            if exit_code is not None:
                self._finish(launch, exit_code)

    def _start_next(self) -> None:
        while len(self._running()) < self.max_concurrent and self._queue:
            launch = self._launches[self._queue.pop(0)]
            self._start(launch)

    def _command(self, launch: Launch) -> list[str]:
        cmd = [sys.executable, "-m", "cpeops", "--root", str(self.paths.root),
              "--data", str(self.paths.data_root), "batch", "--records", *launch.record_ids,
              "--stage", launch.stage, "--identity", launch.identity,
              "--render-every", "0", "--batch-id", launch.batch_id]
        if launch.provider:
            cmd += ["--provider", launch.provider]
        if launch.model:
            cmd += ["--model", launch.model]
        if self.provider_config:
            cmd += ["--provider-config", str(self.provider_config)]
        return cmd

    def _start(self, launch: Launch) -> None:
        launch.log_path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(launch.log_path, "ab")
        try:
            proc = subprocess.Popen(self._command(launch), cwd=str(self.paths.root), stdout=fh, stderr=fh)
        finally:
            fh.close()
        launch.proc = proc
        launch.pid = getattr(proc, "pid", None)
        launch.state = "running"
        launch.started_at = utc_now(self._now())
        self._write_state(launch)

    def _close_zombie_jobs(self, batch_id: str) -> None:
        """F-33: a batch subprocess that dies mid-step (crash, kill, an
        unhandled exception after retries are exhausted) can leave one of
        its own jobs stuck ``queued``/``running`` forever -- nothing else
        ever closes it, so it would sit there as a phantom "still working"
        entry. The process is already dead by the time this runs (``_reap``
        only calls ``_finish`` after ``proc.poll()`` returns), so any open
        job of this batch is definitely orphaned, not merely slow."""
        if self.jobs is None:
            return
        for j in self.jobs.iter_jobs(skip_unreadable=True):
            if (j.data.get("trigger") or {}).get("batch_id") != batch_id:
                continue
            if j.status in ("queued", "running"):
                j.close("failed", error="process exited", now=self._now())

    def _job_counts(self, batch_id: str) -> dict[str, int]:
        counts = {"done": 0, "failed": 0, "cancelled": 0, "open": 0}
        if self.jobs is None:
            return counts
        for j in self.jobs.iter_jobs(skip_unreadable=True):
            if (j.data.get("trigger") or {}).get("batch_id") != batch_id:
                continue
            if j.status in ("queued", "running"):
                counts["open"] += 1
            elif j.status in counts:
                counts[j.status] += 1
        return counts

    def _finish(self, launch: Launch, exit_code: int) -> None:
        """Terminal state from the exit code **and** the jobs the batch
        actually created (contract §3): ``done`` only when the process
        exited clean *and* left at least one job done/failed/cancelled.

        F-34 (S-12/F11.3): an ``exit_code == 0`` batch that processed
        nothing is no longer automatically ``failed`` -- ``cpeops batch``
        (``batch.py``, same session) now exits 0 with nothing settled
        *only* when every skip was accounted for by a legitimate reason
        (terminal, already done, or -- at L2 -- nothing askable because the
        dictionary already proposed everything and the record just needs a
        human verdict); that case reports ``skipped`` here, rendered
        grey/amber, never red. A batch that exits 0 with nothing settled
        for any other reason cannot happen any more (``batch.py`` raises
        instead), but the branch stays as the honest fallback rather than
        silently relabelling an unexpected shape as success. A nonzero
        exit is still unconditionally ``failed``. Either non-``done`` state
        names why, plus the log's last few lines, so the operator never has
        to open a terminal."""
        launch.exit_code = exit_code
        launch.finished_at = utc_now(self._now())
        self._close_zombie_jobs(launch.batch_id)
        launch.jobs = self._job_counts(launch.batch_id)
        settled = launch.jobs["done"] + launch.jobs["failed"] + launch.jobs["cancelled"]
        tail = tail_lines(launch.log_path, 5)
        if exit_code == 0 and settled > 0:
            launch.state = "done"
            launch.error = None
        elif exit_code == 0 and settled == 0:
            launch.state = "skipped"
            launch.error = "\n".join(tail) if tail else "nothing eligible"
        else:
            launch.state = "failed"
            reason = f"exited with {exit_code}" if exit_code != 0 else "zero records processed"
            launch.error = reason + ("\n" + "\n".join(tail) if tail else "")
        self._write_state(launch)
        self._start_next()


__all__ = ["BATCH_STAGES", "DEFAULT_LOG_TAIL", "Launch", "Launcher", "LauncherError", "tail_lines"]
