import os
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from unittest import mock

with mock.patch.object(sys, 'path', [str(Path(__file__).resolve().parents[1] / 'src'), *sys.path]):
    from codex_plugin import jobs, worker, runner, config


class QueueTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        with mock.patch.dict(os.environ, {'DATA_DIR': tmp.name, 'CODEX_NOTIFY': '0'}, clear=True):
            self.s = config.load_settings()

    def test_atomic_claim_and_global_limit(self):
        with ThreadPoolExecutor(8) as pool:
            submitted = list(pool.map(lambda i: jobs.create_job(self.s, str(i), force_new=True), range(10)))
            claimed = list(filter(None, pool.map(lambda _: jobs.claim(self.s), range(10))))
        self.assertEqual(10, len({j['id'] for j in submitted}))
        self.assertEqual(4, len(claimed))
        self.assertEqual(4, len({j['id'] for j in claimed}))

    def test_serial_sessions_thread_aliases_and_resource_locks(self):
        s = self.s
        jobs.create_job(s, 'one', session='a', resource='prod', requested_thread='abc')
        jobs.create_job(s, 'two', session='a')
        jobs.create_job(s, 'three', session='b', resource='prod')
        jobs.create_job(s, 'four', session='c', requested_thread='abc')
        jobs.create_job(s, 'five', force_new=True)
        first = jobs.claim(s)
        self.assertEqual('five', jobs.claim(s)['prompt'])
        self.assertIsNone(jobs.claim(s))
        jobs.finish(s, first, status='done', thread_id='abc')
        second = jobs.claim(s)
        self.assertEqual(('two', 'abc'), (second['prompt'], second['thread_id']))
        self.assertEqual('three', jobs.claim(s)['prompt'])
        self.assertIsNone(jobs.claim(s))

    def test_worker_pool_and_cancel(self):
        s = self.s
        config.set_thread_id(s, 'default', 'existing')
        one = jobs.create_job(s, 'stop', force_new=True)
        two = jobs.create_job(s, 'go', force_new=True)
        concurrent = threading.Barrier(2, timeout=5)

        def fake(settings, prompt, thread, *, cancel, progress, **kwargs):
            progress('分析任务中')
            concurrent.wait()
            if prompt == 'stop':
                if not cancel.wait(timeout=4):
                    raise AssertionError('cancel signal not received')
                return runner.CodexRunResult(-1, None, '', '', False, 0, error='canceled')
            jobs.cancel_job(s, one['id'])
            return runner.CodexRunResult(0, 'other', 'ok', '', False, 0)

        with mock.patch.object(runner, 'run_codex', side_effect=fake):
            worker.drain(s)
        stopped = jobs.load_job(s, one['id'])
        self.assertEqual('canceled', stopped['status'])
        self.assertIsNone(stopped['thread_id'])
        self.assertEqual(-1, stopped['exit_code'])
        self.assertIn('分析任务中', str(stopped['events']))
        self.assertEqual('done', jobs.load_job(s, two['id'])['status'])
        self.assertEqual('existing', config.get_thread_id(s, 'default'))

    def test_legacy_import_once(self):
        s = self.s
        config.write_json_atomic(s.state_file, {'conversations': {'default': {'thread_id': 'old'}}})
        config.write_json_atomic(s.job_dir / 'old.json', dict(id='old', status='done', final_message='stored'))
        self.assertEqual('stored', jobs.load_job(s, 'old')['final_message'])
        self.assertEqual('old', config.get_thread_id(s, 'default'))
        config.clear_thread_id(s, 'default')
        self.assertFalse(jobs.sessions(s))
        self.assertEqual(1, len(jobs.list_jobs(s)))

    def test_owner_scope_and_pending_cancel(self):
        s = replace(self.s, max_queue_size=1)
        one = jobs.create_job(s, 'one')
        other = replace(s, conversation_key='other')
        self.assertIsNone(jobs.load_job(other, one['id']))
        with self.assertRaises(jobs.JobError):
            jobs.cancel_job(other, one['id'])
        with self.assertRaises(jobs.JobError):
            jobs.create_job(other, 'two')
        jobs.cancel_job(s, one['id'].lower())
        self.assertIsNone(jobs.claim(s))

    def test_expired_remote_job_keeps_slot_until_cleanup(self):
        s = replace(self.s, ssh_host='example.invalid', reclaim_seconds=0, max_concurrency=1)
        jobs.create_job(s, 'old')
        old = jobs.claim(s)
        jobs.create_job(s, 'next', force_new=True)
        with mock.patch.object(runner, 'cleanup_remote', side_effect=[False, True]) as cleanup:
            with worker._guard(s, old):
                worker._reclaim(s)
            cleanup.assert_not_called()
            worker._reclaim(s)
            self.assertIsNone(jobs.claim(s))
            worker._reclaim(s)
        self.assertEqual('failed', jobs.load_job(s, old['id'])['status'])
        self.assertEqual('next', jobs.claim(s)['prompt'])
