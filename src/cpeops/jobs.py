"""Jobs — one execution of a pipeline stage on one record (ARCHITECTURE.md §4.9, §6.10).

``data/jobs/<job_id>.json`` is the ledger: the Workers panel, progress and
usage are read from the job files, never from a separate counter. Jobs are
append-only facts: a job is created ``queued``, started (``running``),
annotated with steps and usage, and closed exactly once as ``done``,
``failed`` or ``cancelled``. A retry is a new job referencing ``retry_of``.

Rules this module enforces (the code, not the caller):

- Every write validates against ``lib/schemas/job.schema.json`` and goes
  through ``.tmp`` + ``os.replace`` — a job file is never half-written.
- Budget guards (``policy.budget``): ``tokens_per_record``,
  ``l2_calls_per_record`` and ``transport_failures_per_record`` are checked
  when a job starts and before every provider call; a job that would
  exceed them is closed ``cancelled`` with the reason and nothing is
  called. Token guards apply only to stages that call a provider (``l2``,
  ``generate``): an ``l0`` job is free and never cancelled by a budget.
  ``tokens_per_run`` belongs to the batch runner (:mod:`cpeops.batch`).
- Transport failures (decision 2026-08-24, session 3, ARCHITECTURE.md
  §11.12; scope narrowed 2026-09-09, D-26/F-25): a call that never reached
  the model (dead endpoint, 401, timeout) counts in
  ``usage.transport_failures``, not in ``usage.calls``, and is bounded by
  ``transport_failures_per_record`` **per launch — a fresh job starts at
  zero**. This supersedes §11.10.10 ("failed transport calls are
  charged"): a dead endpoint no longer burns the record's L2 budget, and a
  recovered endpoint unblocks the record without editing the policy or
  resetting anything — an infra outage cannot lock a record forever. The
  other two budgets (``tokens_per_record``, ``l2_calls_per_record``) are
  unchanged: they stay per-record and cumulative, because they protect
  cost, not availability.
- ``sweep_stale``: ``running`` jobs older than ``policy.job_timeout_s`` are
  marked ``failed: timeout`` by the next runner or by ``audit --integrity``.
- Only this module writes ``data/jobs/`` (AGENTS.md §2).
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterator

from . import schema as cs
from .config import Budget, Paths, Policy
from .records import atomic_write_text, utc_now

STAGES = ("l0", "l1", "l2", "generate", "ingest", "calibrate")
MODEL_STAGES = ("l2", "generate")            # stages whose jobs call a provider
STATUSES = ("queued", "running", "done", "failed", "cancelled")
OPEN_STATUSES = ("queued", "running")
CLOSED_STATUSES = ("done", "failed", "cancelled")
TRIGGER_KINDS = ("human", "batch", "policy")
COMPONENTS = ("vendor", "product", "part", "update", "target_sw", "target_hw")
GROUP_KEYS = ("provider", "task", "origin")

_JOB_ID = re.compile(r"^[0-9]{8}T[0-9]{6}Z-[0-9a-f]{8}-(l0|l1|l2|generate|ingest|calibrate)(-[a-z_]+)?$")
_SINCE = re.compile(r"^(\d+)([smhd])$")


class JobError(ValueError):
    """A job is invalid, unknown, or used out of order."""


class BudgetExceeded(JobError):
    """The job was cancelled by a budget guard before anything was called."""


def parse_since(value: str | None, now: datetime | None = None) -> str | None:
    """``24h`` / ``7d`` / ``30m`` / ISO-8601 → UTC ``YYYY-MM-DDTHH:MM:SSZ``.
    ``None`` or empty → no bound."""
    if not value:
        return None
    value = value.strip()
    m = _SINCE.match(value)
    if m:
        n, unit = int(m.group(1)), m.group(2)
        delta = {"s": timedelta(seconds=n), "m": timedelta(minutes=n),
                 "h": timedelta(hours=n), "d": timedelta(days=n)}[unit]
        base = now or datetime.now(timezone.utc)
        if base.tzinfo is None:
            base = base.replace(tzinfo=timezone.utc)
        return utc_now(base - delta)
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise JobError(f"--since: expected 24h / 7d / ISO-8601, got {value!r}") from exc
    return utc_now(parsed)


def _parse_utc(stamp: str) -> datetime:
    return datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


def tokens_of(usage: dict[str, Any] | None) -> int:
    usage = usage or {}
    return int(usage.get("in") or 0) + int(usage.get("out") or 0) + int(usage.get("reasoning") or 0)


def empty_usage() -> dict[str, Any]:
    return {"calls": 0, "in": 0, "out": 0, "reasoning": 0, "transport_failures": 0,
            "provider": None, "model": None, "latency_ms": None}


@dataclass
class Job:
    """Handle over one job file: the dict plus the store that persists it.
    Every mutation goes through the store (validated, atomic)."""

    data: dict[str, Any]
    store: "JobStore"

    @property
    def id(self) -> str:
        return self.data["job_id"]

    @property
    def status(self) -> str:
        return self.data["status"]

    @property
    def record(self) -> str:
        return self.data["record"]

    @property
    def stage(self) -> str:
        return self.data["stage"]

    @property
    def component(self) -> str | None:
        return self.data.get("component")

    @property
    def usage(self) -> dict[str, Any]:
        return self.data["usage"]

    @property
    def error(self) -> str | None:
        return self.data.get("error")

    @property
    def is_open(self) -> bool:
        return self.status in OPEN_STATUSES

    @property
    def last_step(self) -> str | None:
        steps = self.data.get("steps") or []
        return steps[-1]["name"] if steps else None

    # delegates -----------------------------------------------------------

    def start(self, *, now: datetime | None = None) -> "Job":
        return self.store.start(self, now=now)

    def step(self, name: str, progress: float | None = None, *, now: datetime | None = None) -> "Job":
        return self.store.step(self, name, progress, now=now)

    def add_usage(self, **kwargs: Any) -> "Job":
        return self.store.add_usage(self, **kwargs)

    def close(self, status: str, *, error: str | None = None, now: datetime | None = None) -> "Job":
        return self.store.close(self, status, error=error, now=now)

    def assert_within_budget(self, *, now: datetime | None = None) -> None:
        self.store.assert_within_budget(self, now=now)


@dataclass
class JobStore:
    """``data/jobs/`` as a store. ``clock`` is injectable for tests."""

    directory: Path
    schema: dict[str, Any]
    timeout_s: int = 900
    budget: Budget = field(default_factory=Budget)
    clock: Callable[[], datetime] | None = None

    @classmethod
    def open(cls, paths: Paths, policy: Policy | None = None,
             clock: Callable[[], datetime] | None = None) -> "JobStore":
        policy = policy or Policy()
        return cls(directory=paths.under_data(policy.jobs_dir),
                   schema=cs.load_schema(paths.job_schema),
                   timeout_s=policy.job_timeout_s, budget=policy.budget, clock=clock)

    # time ----------------------------------------------------------------

    def _now(self, now: datetime | None = None) -> datetime:
        if now is not None:
            return now
        if self.clock is not None:
            return self.clock()
        return datetime.now(timezone.utc)

    # persistence ---------------------------------------------------------

    def path_for(self, job_id: str) -> Path:
        return self.directory / f"{job_id}.json"

    def validate(self, data: dict[str, Any]) -> list[cs.ValidationError]:
        return cs.validate(data, self.schema)

    def save(self, job: Job) -> Path:
        errors = self.validate(job.data)
        if errors:
            raise JobError("job %s is invalid: %s" % (
                job.data.get("job_id"), "; ".join(str(e) for e in errors[:5])))
        path = self.path_for(job.id)
        atomic_write_text(path, json.dumps(job.data, ensure_ascii=False, indent=1) + "\n")
        return path

    def exists(self, job_id: str) -> bool:
        return self.path_for(job_id).is_file()

    def load(self, job_id: str) -> Job:
        path = self.path_for(job_id)
        if not path.is_file():
            raise JobError(f"no job {job_id} in {self.directory}")
        with open(path, encoding="utf-8") as fh:
            try:
                data = json.load(fh)
            except json.JSONDecodeError as exc:
                raise JobError(f"{path}: not JSON ({exc})") from exc
        if not isinstance(data, dict) or data.get("job_id") != job_id:
            raise JobError(f"{path}: job_id mismatch or not an object")
        return Job(data, self)

    def ids(self) -> list[str]:
        if not self.directory.is_dir():
            return []
        return sorted(p.stem for p in self.directory.glob("*.json") if _JOB_ID.match(p.stem))

    def iter_jobs(self, *, skip_unreadable: bool = False) -> Iterator[Job]:
        """Iterate every job on disk. With ``skip_unreadable`` (the web
        layer's poll, F-23), a job file that cannot be read *right now* —
        a concurrent worker holds it during ``.tmp`` + ``os.replace``
        (Windows locks the destination), or the JSON is mid-write — is
        retried once and then skipped for this pass: the next poll sees
        it. The default stays strict: ``audit --integrity`` and the usage
        ledger must fail loudly on a truly broken file, never undercount.
        """
        for job_id in self.ids():
            if not skip_unreadable:
                yield self.load(job_id)
                continue
            try:
                job = self.load(job_id)
            except (JobError, OSError):
                time.sleep(0.05)
                try:
                    job = self.load(job_id)
                except (JobError, OSError):
                    continue
            yield job

    def __len__(self) -> int:
        return len(self.ids())

    def for_record(self, input_id: str) -> list[Job]:
        """Jobs of one record. Job ids embed ``record[:8]``, so only the
        files carrying that prefix are read — a batch over 10k records
        stays O(n) instead of re-reading the whole ledger per record."""
        if not self.directory.is_dir():
            return []
        prefix = input_id[:8]
        out = []
        for p in sorted(self.directory.glob(f"*-{prefix}-*.json")):
            if not _JOB_ID.match(p.stem):
                continue
            job = self.load(p.stem)
            if job.record == input_id:
                out.append(job)
        return out

    # lifecycle -----------------------------------------------------------

    def job_id_for(self, record_id: str, stage: str, component: str | None,
                   at: datetime) -> str:
        """``<UTC %Y%m%dT%H%M%SZ>-<record[:8]>-<stage>[-<component>]``; when
        the id already exists (same second), the timestamp is bumped by one
        second so two jobs never share a file."""
        base = at
        for _ in range(3600):
            stamp = base.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            job_id = f"{stamp}-{record_id[:8]}-{stage}" + (f"-{component}" if component else "")
            if not self.exists(job_id):
                return job_id
            base = base + timedelta(seconds=1)
        raise JobError(f"cannot allocate a job id for {record_id} {stage} {component}")

    def create(self, record: dict[str, Any], stage: str, component: str | None = None,
               *, trigger: dict[str, Any], retry_of: str | None = None,
               now: datetime | None = None) -> Job:
        """A ``queued`` job for ``record`` (the dict, or its id + origin)."""
        if stage not in STAGES:
            raise JobError(f"stage must be one of {STAGES}, got {stage!r}")
        if component is not None and component not in COMPONENTS:
            raise JobError(f"component must be one of {COMPONENTS}, got {component!r}")
        kind = (trigger or {}).get("kind")
        if kind not in TRIGGER_KINDS:
            raise JobError(f"trigger.kind must be one of {TRIGGER_KINDS}, got {kind!r}")
        if kind == "human" and not (trigger.get("identity") or "").strip():
            raise JobError("a human-triggered job needs trigger.identity")
        record_id = record["input_id"]
        at = self._now(now)
        stamp = utc_now(at)
        data: dict[str, Any] = {
            "schema_version": 1,
            "job_id": self.job_id_for(record_id, stage, component, at),
            "record": record_id,
            "origin": record.get("origin") or "",
            "stage": stage,
            "component": component,
            "status": "queued",
            "steps": [],
            "started_at": None,
            "updated_at": stamp,
            "finished_at": None,
            "usage": empty_usage(),
            "trigger": {"kind": kind, "identity": trigger.get("identity"),
                        "batch_id": trigger.get("batch_id")},
            "retry_of": retry_of,
            "error": None,
        }
        job = Job(data, self)
        self.save(job)
        return job

    def start(self, job: Job, *, now: datetime | None = None) -> Job:
        """``queued`` → ``running``. Runs the budget guard first: a job that
        would exceed ``policy.budget`` is closed ``cancelled`` and
        :class:`BudgetExceeded` is raised — nothing gets called."""
        if job.status != "queued":
            raise JobError(f"job {job.id} is {job.status}, cannot start")
        stamp = utc_now(self._now(now))
        job.data["status"] = "running"
        job.data["started_at"] = stamp
        job.data["updated_at"] = stamp
        self.save(job)
        self.assert_within_budget(job, now=now)
        return job

    def step(self, job: Job, name: str, progress: float | None = None,
             *, now: datetime | None = None) -> Job:
        if job.status != "running":
            raise JobError(f"job {job.id} is {job.status}, cannot record a step")
        stamp = utc_now(self._now(now))
        entry: dict[str, Any] = {"name": name[:120], "at": stamp}
        if progress is not None:
            entry["progress"] = max(0.0, min(1.0, float(progress)))
        job.data["steps"].append(entry)
        job.data["updated_at"] = stamp
        self.save(job)
        return job

    def add_usage(self, job: Job, *, calls: int = 1, in_: int = 0, out: int = 0,
                  reasoning: int = 0, provider: str | None = None,
                  model: str | None = None, latency_ms: int | None = None,
                  transport_failures: int = 0,
                  now: datetime | None = None) -> Job:
        if job.status != "running":
            raise JobError(f"job {job.id} is {job.status}, cannot add usage")
        u = job.data["usage"]
        u["calls"] = int(u.get("calls", 0)) + int(calls)
        if transport_failures:
            u["transport_failures"] = int(u.get("transport_failures", 0)) + int(transport_failures)
        u["in"] = int(u.get("in", 0)) + int(in_ or 0)
        u["out"] = int(u.get("out", 0)) + int(out or 0)
        u["reasoning"] = int(u.get("reasoning", 0)) + int(reasoning or 0)
        if provider is not None:
            u["provider"] = provider
        if model is not None:
            u["model"] = model
        if latency_ms is not None:
            u["latency_ms"] = int(u.get("latency_ms") or 0) + int(latency_ms)
        job.data["updated_at"] = utc_now(self._now(now))
        self.save(job)
        return job

    def close(self, job: Job, status: str, *, error: str | None = None,
              now: datetime | None = None) -> Job:
        if status not in CLOSED_STATUSES:
            raise JobError(f"close status must be one of {CLOSED_STATUSES}, got {status!r}")
        if job.status in CLOSED_STATUSES:
            raise JobError(f"job {job.id} is already {job.status}")
        if status == "failed" and not (error or "").strip():
            raise JobError("a failed job needs an error")
        stamp = utc_now(self._now(now))
        job.data["status"] = status
        job.data["error"] = error
        job.data["finished_at"] = stamp
        job.data["updated_at"] = stamp
        if job.data.get("started_at") is None:
            job.data["started_at"] = stamp
        self.save(job)
        return job

    # budget --------------------------------------------------------------

    def spent_on_record(self, input_id: str, *, exclude: str | None = None) -> dict[str, int]:
        """Tokens, L2 calls and transport failures already charged to
        ``input_id`` across every job of the record (open or closed),
        excluding ``exclude``."""
        tokens = 0
        l2_calls = 0
        failures = 0
        for j in self.for_record(input_id):
            if exclude and j.id == exclude:
                continue
            tokens += tokens_of(j.usage)
            if j.stage == "l2":
                l2_calls += int(j.usage.get("calls") or 0)
            failures += int(j.usage.get("transport_failures") or 0)
        return {"tokens": tokens, "l2_calls": l2_calls, "transport_failures": failures}

    def budget_violation(self, job: Job) -> str | None:
        """Reason the *next* call of ``job`` would exceed the budget, or
        None. Only model stages are bounded: an ``l0`` job is free."""
        if job.stage not in MODEL_STAGES:
            return None
        spent = self.spent_on_record(job.record, exclude=job.id)
        own_tokens = tokens_of(job.usage)
        own_calls = int(job.usage.get("calls") or 0)
        own_failures = int(job.usage.get("transport_failures") or 0)
        b = self.budget
        if b.tokens_per_record is not None and spent["tokens"] + own_tokens >= b.tokens_per_record:
            return (f"budget: tokens_per_record {b.tokens_per_record} reached "
                    f"({spent['tokens'] + own_tokens} spent on {job.record})")
        if job.stage == "l2" and b.l2_calls_per_record is not None:
            if spent["l2_calls"] + own_calls + 1 > b.l2_calls_per_record:
                return (f"budget: l2_calls_per_record {b.l2_calls_per_record} reached "
                        f"({spent['l2_calls'] + own_calls} calls on {job.record})")
        if b.transport_failures_per_record is not None:
            if own_failures >= b.transport_failures_per_record:
                return (f"budget: transport_failures_per_record {b.transport_failures_per_record} reached "
                        f"({own_failures} failed transports in this job; a fresh job starts at zero, "
                        "D-26/F-25) — raise transport_failures_per_record in providers.yml to allow "
                        "more retries per launch")
        return None

    def assert_within_budget(self, job: Job, *, now: datetime | None = None) -> None:
        reason = self.budget_violation(job)
        if reason is None:
            return
        self.close(job, "cancelled", error=reason, now=now)
        raise BudgetExceeded(f"{job.id}: {reason}")

    # maintenance ---------------------------------------------------------

    def stale(self, now: datetime | None = None, timeout_s: int | None = None) -> list[Job]:
        """``running`` jobs whose ``updated_at`` is older than the timeout."""
        limit = timeout_s if timeout_s is not None else self.timeout_s
        at = self._now(now)
        if at.tzinfo is None:
            at = at.replace(tzinfo=timezone.utc)
        out = []
        for j in self.iter_jobs():
            if j.status != "running":
                continue
            age = (at - _parse_utc(j.data["updated_at"])).total_seconds()
            if age > limit:
                out.append(j)
        return out

    def sweep_stale(self, now: datetime | None = None, timeout_s: int | None = None) -> list[str]:
        """Mark stale running jobs ``failed: timeout``. Returns their ids."""
        swept = []
        for j in self.stale(now, timeout_s):
            self.close(j, "failed", error="timeout", now=now)
            swept.append(j.id)
        return swept

    # ledger --------------------------------------------------------------

    def spent_in_batch(self, batch_id: str) -> dict[str, int]:
        """Tokens and jobs charged to one batch run (``trigger.batch_id``)
        — what ``policy.budget.tokens_per_run`` is enforced against."""
        tokens = 0
        n = 0
        for j in self.iter_jobs():
            if (j.data.get("trigger") or {}).get("batch_id") != batch_id:
                continue
            n += 1
            tokens += tokens_of(j.usage)
        return {"tokens": tokens, "jobs": n}

    def done_for(self, input_id: str, stage: str, batch_id: str | None = None) -> list[Job]:
        """``done`` jobs of ``input_id`` at ``stage`` (of one batch when
        given) — the batch runner's "already processed" check."""
        out = []
        for j in self.for_record(input_id):
            if j.stage != stage or j.status != "done":
                continue
            if batch_id is not None and (j.data.get("trigger") or {}).get("batch_id") != batch_id:
                continue
            out.append(j)
        return out

    def usage(self, *, since: str | None = None, by: str | None = None,
              origin: str | None = None, stage: str | None = None,
              skip_unreadable: bool = False) -> dict[str, Any]:
        """Sum ``usage`` over jobs updated at or after ``since`` (UTC stamp,
        see :func:`parse_since`), grouped by ``provider`` / ``task`` /
        ``origin`` (``task`` = the job stage until generation has cases)."""
        if by is not None and by not in GROUP_KEYS:
            raise JobError(f"--by must be one of {GROUP_KEYS}, got {by!r}")
        groups: dict[str, dict[str, int]] = {}
        total = {"jobs": 0, "calls": 0, "in": 0, "out": 0, "reasoning": 0, "tokens": 0}
        by_status: dict[str, int] = {}
        for j in self.iter_jobs(skip_unreadable=skip_unreadable):
            if since and j.data["updated_at"] < since:
                continue
            if origin and j.data.get("origin") != origin:
                continue
            if stage and j.stage != stage:
                continue
            u = j.usage
            key = {"provider": u.get("provider") or "(none)",
                   "task": j.stage, "origin": j.data.get("origin") or "(none)",
                   None: "all"}[by]
            g = groups.setdefault(key, {"jobs": 0, "calls": 0, "in": 0, "out": 0, "reasoning": 0, "tokens": 0})
            for target in (g, total):
                target["jobs"] += 1
                target["calls"] += int(u.get("calls") or 0)
                target["transport_failures"] = target.get("transport_failures", 0) + int(u.get("transport_failures") or 0)
                target["in"] += int(u.get("in") or 0)
                target["out"] += int(u.get("out") or 0)
                target["reasoning"] += int(u.get("reasoning") or 0)
                target["tokens"] += tokens_of(u)
            by_status[j.status] = by_status.get(j.status, 0) + 1
        return {"since": since, "by": by or "all", "groups": groups,
                "total": total, "by_status": by_status}


def render_usage(report: dict[str, Any]) -> str:
    by = report["by"]
    head = {"provider": "provider", "task": "task", "origin": "origin", "all": "scope"}[by]
    lines = [f"| {head} | jobs | calls | in | out | reasoning | tokens |", "|---|---|---|---|---|---|---|"]
    for key in sorted(report["groups"]):
        g = report["groups"][key]
        lines.append(f"| {key} | {g['jobs']} | {g['calls']} | {g['in']} | {g['out']} | {g['reasoning']} | {g['tokens']} |")
    t = report["total"]
    lines.append(f"| **total** | {t['jobs']} | {t['calls']} | {t['in']} | {t['out']} | {t['reasoning']} | {t['tokens']} |")
    status = ", ".join(f"{k}={v}" for k, v in sorted(report["by_status"].items())) or "none"
    since = report["since"] or "beginning"
    return f"usage since {since} (jobs by status: {status})\n\n" + "\n".join(lines) + "\n"


def render_jobs(jobs: list[Job]) -> str:
    lines = ["| job_id | status | record | origin | last step | calls | tokens | updated_at |",
             "|---|---|---|---|---|---|---|---|"]
    for j in jobs:
        lines.append("| %s | %s | %s | %s | %s | %s | %s | %s |" % (
            j.id, j.status, j.record, j.data.get("origin") or "—",
            (j.last_step or "—").replace("|", "\\|"),
            j.usage.get("calls", 0), tokens_of(j.usage), j.data["updated_at"]))
    return "\n".join(lines) + "\n"
