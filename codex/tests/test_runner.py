from __future__ import annotations

import os
import signal
import subprocess
import sys
import tempfile
import threading
import unittest
import uuid
from dataclasses import replace
from pathlib import Path
from unittest import mock


with mock.patch.object(sys, "path", [str(Path(__file__).resolve().parents[1] / "src"), *sys.path]):
    from codex_plugin import runner
    from codex_plugin.config import load_settings


WAIT = """
import time
print('{"type":"turn.started"}', flush=True)
time.sleep(10)
"""


class RunnerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        with mock.patch.dict(os.environ, {"DATA_DIR": tmp.name}, clear=True):
            self.local = replace(load_settings(), workdir=Path(tmp.name), timeout_seconds=3)
        self.remote = replace(
            self.local, ssh_host="mock.invalid", ssh_user="mock",
            ssh_known_hosts=Path(tmp.name) / "hosts", remote_project_dir="/mock dir",
        )
        self.token = uuid.uuid4().hex

    def test_pre_cancel_does_not_spawn(self):
        cancel = threading.Event()
        cancel.set()
        with mock.patch.object(subprocess, "Popen") as spawn:
            result = runner.run_codex(self.remote, "prompt", None, cancel=cancel)
        spawn.assert_not_called()
        self.assertTrue(result.error)
        self.assertFalse(result.cleanup_failed)

    def test_live_cancel_kills_own_group_even_with_blocked_stdin(self):
        cancel = threading.Event()
        with mock.patch.object(runner, "build_command", return_value=[sys.executable, "-c", WAIT]), \
             mock.patch.object(os, "killpg", wraps=os.killpg) as kill:
            result = runner.run_codex(
                self.local, "x" * 2000000, "thread", cancel=cancel, progress=lambda _: cancel.set()
            )
        self.assertTrue(cancel.is_set())
        self.assertTrue(result.error)
        self.assertFalse(result.timed_out)
        self.assertEqual(result.exit_code, -signal.SIGKILL)
        kill.assert_called_once_with(mock.ANY, signal.SIGKILL)
        self.assertNotEqual(kill.call_args.args[0], os.getpgrp())
        self.assertEqual(list(self.local.log_dir.iterdir()), [])

    def test_output_file_and_private_progress(self):
        code = '''
import sys
from pathlib import Path
assert sys.stdin.read() == 'prompt'
Path(sys.argv[1]).write_text('file reply')
print('not json')
print('{"type":[],"item":{"type":{}}}')
print('{"type":"thread.started","thread_id":"private-thread"}')
print('{"type":"item.started","item":{"type":"command_execution","command":"private"}}')
print('{"type":"item.completed","item":{"type":"command_execution","aggregated_output":"private"}}')
print('{"type":"item.completed","item":{"type":"agent_message","text":"private"}}')
print("x" * 100000, file=sys.stderr)
'''
        progress = mock.Mock(side_effect=RuntimeError("notification failed"))
        with mock.patch.object(runner, "build_command", lambda s, t, p: [sys.executable, "-c", code, str(p)]):
            result = runner.run_codex(self.local, "prompt", None, progress=progress)
        self.assertTrue(result.ok)
        self.assertEqual(result.thread_id, "private-thread")
        self.assertEqual(result.final_message, "file reply")
        self.assertEqual(len(result.stderr), 4000)
        self.assertEqual(progress.call_count, 4)
        self.assertNotIn("private", str(progress.call_args_list))

    def test_remote_interruptions(self):
        for mode in ("cancel", "timeout", "disconnect"):
            with self.subTest(mode=mode):
                cancel = threading.Event()
                code = "raise SystemExit(255)" if mode == "disconnect" else WAIT
                settings = replace(self.remote, timeout_seconds=0.15 if mode == "timeout" else 3)
                with mock.patch.object(runner, "build_ssh_command", return_value=([sys.executable, "-c", code], {})) as ssh, \
                     mock.patch.object(runner, "cleanup_remote", return_value=False) as cleanup:
                    result = runner.run_codex(
                        settings, "prompt", None, run_id=self.token, cancel=cancel,
                        progress=(lambda _: cancel.set()) if mode == "cancel" else None,
                    )
                shell = ssh.call_args.args[1]
                self.assertIn(f"--label {runner.LEASE_LABEL}={self.token}", shell)
                self.assertIn(f"--name codex-bridge-{self.token}", shell)
                cleanup.assert_called_once_with(settings, self.token)
                self.assertEqual(result.timed_out, mode == "timeout")
                self.assertTrue(result.cleanup_failed)
                self.assertTrue(result.error)

    def test_remote_reply(self):
        code = '''print('{"type":"item.completed","item":{"type":"agent_message","text":"reply"}}')'''
        with mock.patch.object(runner, "build_ssh_command", return_value=([sys.executable, "-c", code], {})), \
             mock.patch.object(runner, "cleanup_remote") as cleanup:
            result = runner.run_codex(self.remote, "prompt", "old", run_id=self.token)
        cleanup.assert_not_called()
        self.assertTrue(result.ok)
        self.assertEqual(result.thread_id, "old")
        self.assertEqual(result.final_message, "reply")

    def test_cleanup_shell(self):
        docker = '''
docker() {
    case "$1" in
        ps) [ "$5" = "name=^/codex-bridge-${TOKEN}$" ] || return 1
            [ "$MODE" != unavailable ] || return 1
            [ "$MODE" = absent ] || printf '%s' "$ID" ;;
        inspect) [ "$MODE" != unknown ] || return 1
            [ "$6" = "$ID" ] || return 1
            if [ "$MODE" = mismatch ]; then printf other; else printf '%s' "$TOKEN"; fi ;;
        rm) printf '%s' "$*" > "$TRACE"
            [ "$MODE" != rm_failed ] ;;
        *) return 1 ;;
    esac
}
'''
        for mode in ("owned", "absent", "mismatch", "unknown", "unavailable", "rm_failed"):
            trace = self.local.workdir / mode
            env = {"MODE": mode, "TOKEN": self.token, "ID": "a" * 64, "TRACE": str(trace)}
            with self.subTest(mode=mode), mock.patch.object(
                runner, "build_ssh_command", lambda s, cmd: (["/bin/sh", "-c", docker + cmd], env)
            ):
                self.assertEqual(runner.cleanup_remote(self.remote, self.token), mode in ("owned", "absent"))
                if mode in ("owned", "rm_failed"):
                    self.assertEqual(trace.read_text(), "rm -f " + env["ID"])
                else:
                    self.assertFalse(trace.exists())

    def test_cleanup_fails_closed(self):
        with mock.patch.object(subprocess, "run") as run:
            self.assertFalse(runner.cleanup_remote(self.remote, "bad;id"))
            self.assertFalse(runner.cleanup_remote(self.local, self.token))
            run.assert_not_called()
            run.return_value = subprocess.CompletedProcess([], 0, b"")
            self.assertFalse(runner.cleanup_remote(self.remote, self.token))
            run.side_effect = subprocess.TimeoutExpired("ssh", 15)
            self.assertFalse(runner.cleanup_remote(self.remote, self.token))
