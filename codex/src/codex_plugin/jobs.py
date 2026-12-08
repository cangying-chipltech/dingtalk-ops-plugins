from __future__ import annotations

import os
import re
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from .config import CodexSettings, read_json, write_json_atomic


JOB_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
TERMINAL_STATUSES = {"done", "failed", "canceled"}


class JobError(ValueError):
    pass


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def new_job_id() -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"{stamp}-{uuid.uuid4().hex[:8]}"


def job_path(settings: CodexSettings, job_id: str) -> Path:
    if JOB_ID_RE.fullmatch(job_id) is None:
        raise JobError(f"invalid job id: {job_id!r}")
    return settings.job_dir / f"{job_id}.json"


def create_job(
    settings: CodexSettings,
    prompt: str,
    *,
    force_new: bool = False,
    requested_thread: str | None = None,
) -> dict[str, Any]:
    created_ms = time.time()
    job: dict[str, Any] = {
        "id": new_job_id(),
        "status": "pending",
        "prompt": prompt,
        "conversation_key": settings.conversation_key,
        "mode": "ssh" if settings.remote_enabled else "local",
        "target": settings.target,
        "force_new": bool(force_new),
        "requested_thread": requested_thread or None,
        "workdir": settings.target,
        "created_at": now_iso(),
        "created_at_ms": created_ms,
        "updated_at": now_iso(),
        "attempts": 0,
        "pid": None,
        "thread_id": requested_thread or None,
        "final_message": "",
        "error": None,
        "exit_code": None,
        "duration_ms": 0,
        "notify_error": None,
    }
    settings.job_dir.mkdir(parents=True, exist_ok=True)
    write_job(settings, job)
    return job


def write_job(settings: CodexSettings, job: dict[str, Any]) -> None:
    write_json_atomic(job_path(settings, str(job["id"])), job)


def read_job_path(path: Path) -> dict[str, Any] | None:
    payload = read_json(path)
    if not isinstance(payload, dict) or not payload.get("id"):
        return None
    job_id = str(payload.get("id"))
    if JOB_ID_RE.fullmatch(job_id) is None:
        return None
    return payload


def load_job(settings: CodexSettings, job_id: str) -> dict[str, Any] | None:
    path = job_path(settings, job_id)
    if not path.is_file():
        return None
    return read_job_path(path)


def list_jobs(
    settings: CodexSettings,
    *,
    statuses: Iterable[str] | None = None,
) -> list[dict[str, Any]]:
    wanted = set(statuses) if statuses is not None else None
    if not settings.job_dir.is_dir():
        return []
    jobs: list[dict[str, Any]] = []
    for path in settings.job_dir.glob("*.json"):
        job = read_job_path(path)
        if job is None:
            continue
        if wanted is not None and job.get("status") not in wanted:
            continue
        jobs.append(job)
    jobs.sort(key=lambda item: (float(item.get("created_at_ms") or 0), str(item.get("id"))))
    return jobs


def pending_jobs(settings: CodexSettings) -> list[dict[str, Any]]:
    return list_jobs(settings, statuses={"pending"})


def latest_job(
    settings: CodexSettings,
    *,
    statuses: Iterable[str] | None = None,
) -> dict[str, Any] | None:
    jobs = list_jobs(settings, statuses=statuses)
    return jobs[-1] if jobs else None


def pid_alive(pid: object) -> bool:
    try:
        value = int(pid)
    except (TypeError, ValueError):
        return False
    if value <= 0:
        return False
    try:
        os.kill(value, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def prune_jobs(settings: CodexSettings) -> int:
    if not settings.job_dir.is_dir():
        return 0
    cutoff = time.time() - settings.job_retention_days * 86400
    removed = 0
    for path in settings.job_dir.glob("*.json"):
        try:
            if path.stat().st_mtime >= cutoff:
                continue
        except OSError:
            continue
        job = read_job_path(path)
        if job is None or job.get("status") not in TERMINAL_STATUSES:
            continue
        try:
            path.unlink()
            removed += 1
        except OSError:
            continue
    return removed


def jobs_needing_worker(settings: CodexSettings) -> list[dict[str, Any]]:
    pending = pending_jobs(settings)
    if pending:
        return pending
    returning: list[dict[str, Any]] = []
    for job in list_jobs(settings, statuses={"running"}):
        if not pid_alive(job.get("pid")):
            returning.append(job)
    return returning


def seconds_since_update(job: dict[str, Any]) -> float:
    raw = job.get("updated_at")
    if not isinstance(raw, str):
        return 0.0
    try:
        updated = datetime.fromisoformat(raw)
    except ValueError:
        return 0.0
    if updated.tzinfo is None:
        updated = updated.replace(tzinfo=timezone.utc)
    return max(0.0, time.time() - updated.timestamp())
