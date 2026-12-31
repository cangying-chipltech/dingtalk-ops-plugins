from __future__ import annotations

import fcntl
import json
import os
import re
import sqlite3
import time
import uuid
from contextlib import closing, contextmanager
from datetime import datetime, timezone

from .config import CodexSettings, load_thread_state, read_json

TERMINAL_STATUSES = {"done", "failed", "canceled"}
ACTIVE = {"running", "canceling"}


class JobError(ValueError):
    pass


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@contextmanager
def transaction(settings: CodexSettings):
    settings.job_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = settings.job_dir / "queue.sqlite3"
    if not path.exists():
        path.touch(mode=0o600, exist_ok=True)
    with closing(sqlite3.connect(path, timeout=10, isolation_level=None)) as db:
        if not db.execute("PRAGMA user_version").fetchone()[0]:
            # WAL mode cannot be enabled inside the migration transaction.
            with (settings.job_dir / '.worker.lock').open('a') as lock:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    # A legacy drainer may still be finishing its JSON queue.
                    deadline = time.monotonic() + 5
                    while time.monotonic() < deadline:
                        time.sleep(0.05)
                        try:
                            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                            break
                        except BlockingIOError:
                            continue
                    else:
                        raise JobError('旧队列正在执行或迁移，请稍后重试')
                if not db.execute("PRAGMA user_version").fetchone()[0]:
                    db.execute("PRAGMA journal_mode=WAL")
                    with db:
                        db.execute("BEGIN IMMEDIATE")
                        _initialize(db, settings)
        with db:
            db.execute("BEGIN IMMEDIATE")
            yield db


def _initialize(db, settings):
    db.execute("CREATE TABLE bindings(owner TEXT, name TEXT, thread TEXT, PRIMARY KEY(owner,name))")
    db.execute("""CREATE TABLE jobs(seq INTEGER PRIMARY KEY AUTOINCREMENT,
               id TEXT UNIQUE COLLATE NOCASE, owner TEXT, status TEXT,
               updated REAL, payload TEXT)""")
    db.execute("CREATE INDEX by_status ON jobs(status,seq)")
    db.execute("CREATE INDEX by_owner ON jobs(owner,seq)")
    for owner, entry in load_thread_state(settings.state_file)["conversations"].items():
        if isinstance(entry, dict) and entry.get("thread_id"):
            db.execute("INSERT INTO bindings VALUES(?, '', ?)", (owner, entry["thread_id"]))
    for path in sorted(settings.job_dir.glob("*.json")):
        job = read_json(path)
        if not isinstance(job, dict) or job.get("id") != path.stem or not job.get("status"):
            continue
        job.setdefault("conversation_key", "default")
        job.update(session="", resource="", events=[])
        if job["status"] in ACTIVE:
            job.update(status="failed", error="升级时旧任务仍在运行，请核对执行结果后手动重试")
        _insert(db, job)
    db.execute("PRAGMA user_version=1")


def _insert(db, job):
    seq = db.execute("INSERT INTO jobs(owner) VALUES(?)", (job["conversation_key"],)).lastrowid
    job.setdefault("id", f"T{seq:03d}")
    db.execute("UPDATE jobs SET id=? WHERE seq=?", (job["id"], seq))
    _save(db, job)


def _save(db, job):
    job["updated_at"] = now_iso()
    db.execute("UPDATE jobs SET status=?, updated=?, payload=? WHERE id=?",
               (job["status"], time.time(), json.dumps(job, ensure_ascii=False), job["id"]))


def _get(db, job_id):
    row = db.execute("SELECT payload FROM jobs WHERE id=?", (job_id,)).fetchone()
    return json.loads(row[0]) if row else None


def _queue(db):
    return [json.loads(row[0]) for row in db.execute(
        "SELECT payload FROM jobs WHERE status IN ('pending','running','canceling') ORDER BY seq"
    )]


def _event(job, message):
    job["progress"] = message[:240]
    job["events"] = job["events"][-49:] + [f"{now_iso()} {job['progress']}"]


def sessions(settings, owner=None):
    with transaction(settings) as db:
        return dict(db.execute("SELECT name,thread FROM bindings WHERE owner=? ORDER BY name",
                               (owner or settings.conversation_key,)))


def bind_default(settings, owner, thread):
    with transaction(settings) as db:
        if any(j["conversation_key"] == owner and not j["session"] and not j.get("force_new")
               for j in _queue(db)):
            raise JobError("默认会话仍有任务，请先完成或取消")
        if thread:
            db.execute("INSERT OR REPLACE INTO bindings VALUES(?, '', ?)", (owner, thread))
            return True
        return bool(db.execute("DELETE FROM bindings WHERE owner=? AND name=''", (owner,)).rowcount)


def create_job(settings, prompt, *, force_new=False, requested_thread=None, session='', resource=''):
    if requested_thread and not re.fullmatch(r"[\w][\w.-]{0,127}", requested_thread):
        raise JobError("无效的线程 ID")
    job = dict(status="pending", prompt=prompt, conversation_key=settings.conversation_key,
               mode="ssh" if settings.remote_enabled else "local", target=settings.target,
               workdir=settings.target, session=session, resource=resource, force_new=force_new,
               requested_thread=requested_thread, thread_id=requested_thread, created_at=now_iso(),
               created_at_ms=time.time(), attempts=0, duration_ms=0, final_message="", error=None,
               notify_error=None, events=[])
    _event(job, "已排队")
    with transaction(settings) as db:
        if db.execute("SELECT count(*) FROM jobs WHERE status='pending'").fetchone()[0] >= settings.max_queue_size:
            raise JobError("排队任务已达上限，请稍后再试")
        _insert(db, job)
    return job


def _schedule(db, settings):
    queue = _queue(db)
    occupied = {}
    active = 0
    # Reserve earlier waiters' keys too: a busy resource must not reorder a conversation.
    for job in sorted(queue, key=lambda j: j['status'] == 'pending'):
        keys = []
        if not job.get('force_new'):
            binding = (job['conversation_key'], job['session'])
            keys.append(('session', binding))
            if job['status'] == 'pending' and not job.get('requested_thread'):
                row = db.execute("SELECT thread FROM bindings WHERE owner=? AND name=?", binding).fetchone()
                job['thread_id'] = row[0] if row else None
        if job.get('thread_id'):
            keys.append(('thread', job['thread_id'].lower()))
        if job['resource']:
            keys.append(('resource', job['resource'].casefold()))
        if job['status'] in ACTIVE:
            active += 1
        else:
            blocker = next((occupied[k] for k in keys if k in occupied), None)
            job['waiting'] = f"等待 {blocker}" if blocker else (
                "等待并发槽位" if active >= settings.max_concurrency else "")
        for key in keys:
            occupied.setdefault(key, job['id'])
    return queue


def claim(settings, job_id=None):
    with transaction(settings) as db:
        for job in _schedule(db, settings):
            if job['status'] != 'pending' or job['waiting'] or (job_id and job_id != job['id']):
                continue
            job.update(status='running', lease=uuid.uuid4().hex, started_at=now_iso(),
                       attempts=job.get('attempts', 0) + 1, pid=os.getpid())
            _event(job, '启动 Codex')
            _save(db, job)
            return job


def load_job(settings, job_id):
    with transaction(settings) as db:
        job = _get(db, job_id)
        if job and job['conversation_key'] == settings.conversation_key:
            return job


def list_jobs(settings, *, statuses=None, limit=None):
    with transaction(settings) as db:
        active = {j['id']: j for j in _schedule(db, settings)}
        sql = 'SELECT id,payload FROM jobs WHERE owner=?'
        args = [settings.conversation_key]
        if statuses:
            sql += ' AND status IN (' + ','.join('?' for _ in statuses) + ')'
            args.extend(statuses)
        sql += ' ORDER BY seq DESC LIMIT ?'
        args.append(limit or -1)
        return [active.get(key) or json.loads(data) for key, data in db.execute(sql, args)][::-1]


def latest_job(settings, *, statuses=None):
    jobs = list_jobs(settings, statuses=statuses, limit=1)
    return jobs[0] if jobs else None


def cancel_job(settings, job_id):
    with transaction(settings) as db:
        job = _get(db, job_id)
        if not job or job['conversation_key'] != settings.conversation_key:
            raise JobError('未找到指定任务')
        if job['status'] == 'pending':
            job.update(status='canceled', finished_at=now_iso())
            _event(job, '已取消')
        elif job['status'] == 'running':
            job['status'] = 'canceling'
            _event(job, '正在取消')
        else:
            return job
        _save(db, job)
        return job


def is_active(settings, job, statuses=ACTIVE):
    with transaction(settings) as db:
        row = db.execute('SELECT status FROM jobs WHERE id=?', (job['id'],)).fetchone()
        return bool(row and row[0] in statuses and _get(db, job['id']).get('lease') == job['lease'])


def still_running(settings, job):
    return is_active(settings, job, {'running'})


def heartbeat(settings, job, message=None):
    with transaction(settings) as db:
        current = _get(db, job['id'])
        if not current or current.get('lease') != job['lease'] or current['status'] not in ACTIVE:
            return False
        if message and current['status'] == 'running':
            _event(current, message)
        _save(db, current)
        return current['status'] == 'running'


def finish(settings, job, **changes):
    with transaction(settings) as db:
        current = _get(db, job['id'])
        if not current or current['status'] not in ACTIVE or current.get('lease') != job['lease']:
            return None
        canceled = current['status'] == 'canceling'
        current.update(changes, pid=None)
        if changes.get('cleanup_failed'):
            current['status'] = 'canceling' if canceled else 'running'
            _event(current, '等待核实远端容器清理')
            _save(db, current)
            return None
        if canceled:
            current.update(status='canceled', error='任务已取消，已产生的更改不会回滚')
        elif current['status'] == 'done' and not current.get('force_new') and current.get('thread_id'):
            db.execute('INSERT OR REPLACE INTO bindings VALUES(?,?,?)',
                       (current['conversation_key'], current['session'], current['thread_id']))
        current.update(finished_at=now_iso(), cleanup_failed=False)
        _event(current, current['status'])
        _save(db, current)
        return current


def record_notification(settings, job, error):
    with transaction(settings) as db:
        current = _get(db, job['id'])
        if current and current.get('lease') == job['lease']:
            current['notify_error'] = error
            _save(db, current)


def expired(settings):
    with transaction(settings) as db:
        return [json.loads(row[0]) for row in db.execute(
            "SELECT payload FROM jobs WHERE status IN ('running','canceling') AND updated < ?",
            (time.time() - settings.reclaim_seconds,))]


def jobs_needing_worker(settings):
    with transaction(settings) as db:
        ready = [j for j in _schedule(db, settings) if j['status'] == 'pending' and not j['waiting']]
    return ready or expired(settings)


def prune_jobs(settings):
    with transaction(settings) as db:
        return db.execute("DELETE FROM jobs WHERE status IN ('done','failed','canceled') AND updated < ?",
                          (time.time() - settings.job_retention_days * 86400,)).rowcount
