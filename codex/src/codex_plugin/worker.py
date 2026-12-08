from __future__ import annotations

import logging
import os
import subprocess
import sys
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

from .config import (
    PLUGIN_ROOT,
    CodexSettings,
    ensure_directories,
    get_thread_id,
    load_settings,
    set_thread_id,
)
from .jobs import (
    JobError,
    list_jobs,
    load_job,
    now_iso,
    pending_jobs,
    pid_alive,
    prune_jobs,
    seconds_since_update,
    write_job,
)
from .notifier import format_job_markdown, notify_job
from .runner import run_codex


LOGGER = logging.getLogger(__name__)


def spawn_worker(settings: CodexSettings) -> int:
    ensure_directories(settings)
    log_path = settings.log_dir / "worker.log"
    source_dir = Path(__file__).resolve().parents[1]
    env = os.environ.copy()
    path = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = str(source_dir) + (os.pathsep + path if path else "")
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    with log_path.open("ab", buffering=0) as log_handle:
        process = subprocess.Popen(
            [sys.executable, "-m", "codex_plugin.worker"],
            cwd=str(PLUGIN_ROOT),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=log_handle,
            stderr=log_handle,
            start_new_session=True,
            close_fds=True,
        )
    LOGGER.info("started codex worker pid=%s", process.pid)
    return process.pid


def main() -> int:
    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    try:
        settings = load_settings()
    except Exception:
        LOGGER.exception("cannot load codex settings")
        return 1
    return drain(settings)


def drain(settings: CodexSettings) -> int:
    ensure_directories(settings)
    lock = _acquire_lock(settings)
    if lock is None:
        LOGGER.info("another codex worker is already running")
        return 0
    try:
        _reclaim(settings)
        while True:
            jobs = pending_jobs(settings)
            if not jobs:
                break
            process_job(settings, jobs[0])
        removed = prune_jobs(settings)
        if removed:
            LOGGER.info("pruned %d old codex job(s)", removed)
    finally:
        _release_lock(lock)
    return 0


def process_job(settings: CodexSettings, job: dict[str, Any]) -> None:
    job_id = str(job.get("id"))
    fresh = load_job(settings, job_id)
    if fresh is not None:
        job = fresh
    if job.get("status") != "pending":
        return
    job["status"] = "running"
    job["pid"] = os.getpid()
    job["attempts"] = int(job.get("attempts") or 0) + 1
    job["started_at"] = now_iso()
    job["updated_at"] = now_iso()
    write_job(settings, job)
    LOGGER.info("running codex job %s", job_id)

    if settings.remote_enabled:
        job_settings = settings
    else:
        job_settings = replace(
            settings,
            workdir=Path(str(job.get("workdir") or settings.workdir)).expanduser(),
        )
        job_settings.workdir.mkdir(parents=True, exist_ok=True)
    conversation_key = str(job.get("conversation_key") or settings.conversation_key)
    prompt = str(job.get("prompt") or "")
    requested_thread = str(job.get("requested_thread") or "").strip() or None
    if job.get("force_new"):
        thread_id = None
    else:
        thread_id = requested_thread or get_thread_id(job_settings, conversation_key)

    started = time.monotonic()
    try:
        result = run_codex(job_settings, prompt, thread_id, run_id=job_id)
        if thread_id and result.thread_missing:
            LOGGER.warning(
                "thread %s is unavailable for job %s; starting a new thread",
                thread_id,
                job_id,
            )
            job["resume_error"] = result.error
            result = run_codex(job_settings, prompt, None, run_id=job_id)
            job["retried_new_thread"] = True
    except Exception as exc:
        LOGGER.exception("codex job %s failed", job_id)
        job.update(
            {
                "status": "failed",
                "pid": None,
                "error": f"Codex worker error: {exc}",
                "duration_ms": int((time.monotonic() - started) * 1000),
                "finished_at": now_iso(),
                "updated_at": now_iso(),
            }
        )
        job["notify_error"] = notify_job(job_settings, job)
        write_job(job_settings, job)
        _write_last_result(job_settings, job)
        return

    duration_ms = int((time.monotonic() - started) * 1000)
    final_thread = result.thread_id or thread_id
    if final_thread:
        set_thread_id(job_settings, conversation_key, final_thread)

    job.update(
        {
            "status": "done" if result.ok else "failed",
            "pid": None,
            "thread_id": final_thread,
            "final_message": result.final_message,
            "error": result.error,
            "exit_code": result.exit_code,
            "stderr": result.stderr,
            "duration_ms": duration_ms,
            "timed_out": result.timed_out,
            "finished_at": now_iso(),
            "updated_at": now_iso(),
        }
    )
    job["notify_error"] = notify_job(job_settings, job)
    if job["notify_error"]:
        LOGGER.warning("job %s notification failed: %s", job_id, job["notify_error"])
    write_job(job_settings, job)
    _write_last_result(job_settings, job)
    LOGGER.info(
        "finished codex job %s status=%s thread=%s",
        job_id,
        job["status"],
        final_thread,
    )


def _reclaim(settings: CodexSettings) -> None:
    for job in list_jobs(settings, statuses={"running"}):
        if pid_alive(job.get("pid")):
            continue
        if seconds_since_update(job) < settings.reclaim_seconds:
            continue
        attempts = int(job.get("attempts") or 0)
        if attempts >= 2:
            job.update(
                {
                    "status": "failed",
                    "pid": None,
                    "error": "worker exited before completing the job",
                    "updated_at": now_iso(),
                    "finished_at": now_iso(),
                }
            )
            job["notify_error"] = notify_job(settings, job)
            if job["notify_error"]:
                LOGGER.warning(
                    "job %s notification failed: %s",
                    job.get("id"),
                    job["notify_error"],
                )
            write_job(settings, job)
            _write_last_result(settings, job)
        else:
            job.update(
                {
                    "status": "pending",
                    "pid": None,
                    "error": "worker exited before completing the job; retrying",
                    "updated_at": now_iso(),
                }
            )
            write_job(settings, job)


def _write_last_result(settings: CodexSettings, job: dict[str, Any]) -> None:
    try:
        _, text = format_job_markdown(settings, job)
        settings.last_result_file.write_text(text + "\n", encoding="utf-8")
    except OSError:
        LOGGER.exception("cannot write last codex result")


class _Lock:
    def __init__(self, handle: Any) -> None:
        self.handle = handle

    def release(self) -> None:
        try:
            import fcntl

            fcntl.flock(self.handle.fileno(), fcntl.LOCK_UN)
        except Exception:
            pass
        try:
            self.handle.close()
        except OSError:
            pass


def _acquire_lock(settings: CodexSettings) -> _Lock | None:
    settings.job_dir.mkdir(parents=True, exist_ok=True)
    handle = (settings.job_dir / ".worker.lock").open("a+")
    try:
        import fcntl

        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        handle.close()
        return None
    except ImportError:
        pass
    return _Lock(handle)


def _release_lock(lock: _Lock) -> None:
    lock.release()


if __name__ == "__main__":
    raise SystemExit(main())
