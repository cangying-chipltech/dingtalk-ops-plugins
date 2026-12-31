from __future__ import annotations

import fcntl
import logging
import os
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import contextmanager
from pathlib import Path

from . import jobs, runner
from .config import PLUGIN_ROOT, ensure_directories, load_settings
from .notifier import format_job_markdown, notify_job, notify_progress

LOGGER = logging.getLogger(__name__)


def spawn_worker(settings):
    ensure_directories(settings)
    env = os.environ.copy()
    env['PYTHONPATH'] = os.pathsep.join([str(Path(__file__).resolve().parents[1]),
                                      *filter(None, sys.path)])
    env['PYTHONDONTWRITEBYTECODE'] = '1'
    with (settings.log_dir / 'worker.log').open('ab') as log:
        process = subprocess.Popen(
            [sys.executable, '-m', 'codex_plugin.worker'], cwd=PLUGIN_ROOT, env=env,
            stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True,
        )
    return process.pid


def drain(settings):
    ensure_directories(settings)
    _reclaim(settings)
    with ThreadPoolExecutor(max_workers=settings.max_concurrency) as pool:
        active = set()
        while True:
            while len(active) < settings.max_concurrency:
                job = jobs.claim(settings)
                if job is None:
                    break
                active.add(pool.submit(_execute, settings, job))
            if not active:
                break
            done, active = wait(active, return_when=FIRST_COMPLETED)
            for task in done:
                try:
                    task.result()
                except Exception:
                    LOGGER.exception('Codex task interrupted; lease recovery required')
    jobs.prune_jobs(settings)
    return 0


def process_job(settings, job):
    claimed = jobs.claim(settings, job['id'])
    if claimed:
        _execute(settings, claimed)


@contextmanager
def _guard(settings, job):
    path = settings.job_dir / (job['lease'] + '.lock')
    with path.open('a') as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield None
            return
        yield handle.fileno()
        path.unlink(missing_ok=True)


def _watch(settings, job, cancel, stop):
    started = time.monotonic()
    next_report = started + settings.progress_interval
    last_refresh = started
    while not stop.wait(0.5):
        now = time.monotonic()
        try:
            if now - last_refresh >= 5:
                running = jobs.heartbeat(settings, job)
                last_refresh = now
            else:
                running = jobs.still_running(settings, job)
            if not running:
                cancel.set()
                return
            if settings.progress_interval and now >= next_report:
                next_report = now + settings.progress_interval
                notify_progress(settings, job, int(now - started))
        except Exception:
            LOGGER.exception('Cannot monitor %s', job['id'])


def _execute(settings, job):
    with _guard(settings, job) as fd:
        if fd is None:
            return
        if not jobs.heartbeat(settings, job):
            jobs.finish(settings, job, status='canceled')
            return
        if job['target'] != settings.target:
            _complete(settings, job, status='failed', error='执行目标已变更，请核对后重新提交')
            return
        cancel, stop = threading.Event(), threading.Event()
        started = time.monotonic()

        def progress(message):
            job['progress'] = message
            if not jobs.heartbeat(settings, job, message):
                cancel.set()

        def run(thread):
            return runner.run_codex(settings, job['prompt'], thread, run_id=job['lease'],
                                    cancel=cancel, progress=progress, lease_fd=fd)

        watcher = threading.Thread(target=_watch, args=(settings, job, cancel, stop), daemon=True)
        watcher.start()
        try:
            result = run(job['thread_id'])
            retried = False
            if (job['thread_id'] and result.thread_missing and not result.cleanup_failed
                    and not result.timed_out and not cancel.is_set()):
                progress('原线程不可用，创建新线程')
                if not cancel.is_set():
                    result = run(None)
                    retried = True
            changes = dict(status='done' if result.ok else 'failed', error=result.error,
                           thread_id=result.thread_id, final_message=result.final_message,
                           exit_code=result.exit_code, stderr=result.stderr, timed_out=result.timed_out,
                           retried_new_thread=retried, cleanup_failed=result.cleanup_failed)
        except Exception as exc:
            LOGGER.exception('Codex task %s failed', job['id'])
            changes = dict(status='failed', error=f'Codex worker error: {exc}',
                           cleanup_failed=settings.remote_enabled)
        finally:
            stop.set()
            watcher.join()
        _complete(settings, job, duration_ms=int((time.monotonic() - started) * 1000), **changes)


def _complete(settings, job, **changes):
    completed = jobs.finish(settings, job, **changes)
    if not completed:
        return
    try:
        error = notify_job(settings, completed)
    except Exception as exc:
        error = str(exc)
    jobs.record_notification(settings, completed, error)
    path = settings.last_result_file
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile('w', dir=path.parent, encoding='utf-8', delete=False) as out:
        out.write(format_job_markdown(settings, completed)[1] + '\n')
    os.replace(out.name, path)


def _reclaim(settings):
    for job in jobs.expired(settings):
        with _guard(settings, job) as fd:
            if fd is None or not jobs.is_active(settings, job):
                continue
            if job['mode'] == 'ssh' and (job['target'] != settings.target or
                    not runner.cleanup_remote(settings, job['lease'])):
                LOGGER.warning('Remote cleanup unconfirmed for %s', job['id'])
                continue
            _complete(settings, job, status='failed', error=job.get('error') or
                      '执行进程中断，请核对执行结果后手动重试')


if __name__ == '__main__':
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    raise SystemExit(drain(load_settings()))
