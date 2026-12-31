from __future__ import annotations

import importlib
import json
import os
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from dingtalk_ops_bridge.action_api import ActionContext
from dingtalk_ops_bridge.action_types import build_default_registry


PROJECT_ROOT = Path(__file__).resolve().parents[3]
PLUGIN_ROOT = PROJECT_ROOT / "plugins" / "codex"
FAKE_CODEX = r'''#!/usr/bin/env python3
import json
import os
import sys

args = sys.argv[1:]
with open(os.environ["FAKE_CODEX_ARGS"], "a", encoding="utf-8") as handle:
    handle.write(json.dumps(args) + "\n")

prompt = sys.stdin.read()
mode = os.environ.get("FAKE_CODEX_MODE", "ok")
thread = os.environ.get("FAKE_CODEX_THREAD", "thread-123")
if mode == "resume-missing" and "resume" in args:
    print("session not found", file=sys.stderr)
    sys.exit(1)
if mode == "fail":
    print("boom", file=sys.stderr)
    sys.exit(2)
output = os.environ.get("FAKE_CODEX_OUTPUT", "result:" + prompt)
print(json.dumps({"type": "thread.started", "thread_id": thread}))
print(json.dumps({
    "type": "item.completed",
    "item": {"type": "agent_message", "text": output},
}))
print(json.dumps({"type": "turn.completed"}))
'''


class WebhookHandler(BaseHTTPRequestHandler):
    payloads: list[dict] = []
    lock = threading.Lock()

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length)
        try:
            payload = json.loads(body)
        except json.JSONDecodeError:
            payload = {"invalid": body.decode("utf-8", errors="replace")}
        with self.lock:
            self.payloads.append(payload)
        response = json.dumps({"errcode": 0, "errmsg": "ok"}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(response)))
        self.end_headers()
        self.wfile.write(response)

    def log_message(self, _format: str, *_args: object) -> None:
        pass

    @classmethod
    def reset(cls) -> None:
        with cls.lock:
            cls.payloads.clear()

    @classmethod
    def snapshot(cls) -> list[dict]:
        with cls.lock:
            return list(cls.payloads)


class CodexPluginTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        source_dir = str(PLUGIN_ROOT / "src")
        if source_dir not in sys.path:
            sys.path.insert(0, source_dir)
        cls.plugin = importlib.import_module("codex_plugin")
        cls.worker = importlib.import_module("codex_plugin.worker")
        cls.runner = importlib.import_module("codex_plugin.runner")
        cls.config = importlib.import_module("codex_plugin.config")
        cls.jobs = importlib.import_module("codex_plugin.jobs")

        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), WebhookHandler)
        cls.server_thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.server_thread.start()
        cls.webhook_url = (
            f"http://127.0.0.1:{cls.server.server_address[1]}/robot/send?access_token=test"
        )

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.server_thread.join(timeout=2)

    def setUp(self):
        WebhookHandler.reset()
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        self.root = root
        self.codex = root / "fake-codex"
        self.codex.write_text(FAKE_CODEX, encoding="utf-8")
        self.codex.chmod(0o755)
        self.args_log = root / "args.jsonl"
        self.env = mock.patch.dict(
            os.environ,
            {
                "DATA_DIR": str(root / "data"),
                "CODEX_BIN": str(self.codex),
                "CODEX_WORKDIR": str(root / "workspace"),
                "CODEX_STATE_FILE": str(root / "state.json"),
                "CODEX_JOB_DIR": str(root / "jobs"),
                "CODEX_LOG_DIR": str(root / "logs"),
                "CODEX_LAST_RESULT_FILE": str(root / "last-result.md"),
                "CODEX_CONVERSATION_KEY": "test-key",
                "CODEX_SSH_HOST": "",
                "CODEX_SSH_USER": "",
                "CODEX_SSH_PASSWORD": "",
                "CODEX_SSH_PASSWORD_FILE": "",
                "CODEX_REMOTE_PROJECT_DIR": "",
                "CODEX_WEBHOOK_URL": self.webhook_url,
                "CODEX_WEBHOOK_SECRET": "",
                "CODEX_WEBHOOK_KEYWORD": "",
                "CODEX_TIMEOUT_SECONDS": "10",
                "CODEX_NOTIFY": "1",
                "FAKE_CODEX_ARGS": str(self.args_log),
                "FAKE_CODEX_OUTPUT": "result from codex",
            },
        )
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.temp.cleanup()

    def _enqueue(self, prompt: str, *, force_new: bool = False):
        if force_new:
            command = f"codex new {prompt}"
        else:
            command = f"codex {prompt}"
        with mock.patch.object(self.plugin, "spawn_worker", return_value=123):
            output = self.plugin.COMMAND_PROVIDER.handle(command, ActionContext())
        self.assertIn("Codex 任务已提交", output)
        settings = self.config.load_settings()
        job = self.jobs.latest_job(settings, statuses={"pending"})
        self.assertIsNotNone(job)
        return settings, job

    def _run(self, settings, job):
        self.worker.process_job(settings, job)
        return self.jobs.load_job(settings, job["id"])

    def _args(self):
        if not self.args_log.exists():
            return []
        return [
            json.loads(line)
            for line in self.args_log.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    def test_manifest_registers_command_and_monitor(self):
        with mock.patch.dict(os.environ, {"ACTION_PLUGIN_DIR": str(PLUGIN_ROOT)}):
            registry = build_default_registry()
        self.assertIn("codex", registry.command_prefixes())
        self.assertIn("codex-jobs", registry.monitor_types())

    def test_submit_queues_job_without_running_codex(self):
        settings, job = self._enqueue("inspect logs")
        self.assertTrue(self.args_log.exists() is False)
        self.assertEqual(job["status"], "pending")
        self.assertEqual(job["prompt"], "inspect logs")
        self.assertEqual(job["conversation_key"], "test-key")

    def test_remote_command_uses_sshpass_and_compose(self):
        with mock.patch.dict(
            os.environ,
            {
                "CODEX_SSH_HOST": "172.31.8.205",
                "CODEX_SSH_USER": "test",
                "CODEX_SSH_PASSWORD": "secret-pass",
                "CODEX_SSH_STRICT_HOST_KEY": "no",
                "CODEX_REMOTE_PROJECT_DIR": "/home/test/codex",
                "CODEX_REMOTE_COMPOSE_SERVICE": "codex",
                "CODEX_REMOTE_WORKDIR": "/workspace",
            },
        ):
            settings = self.config.load_settings()
            shell = self.runner.build_remote_shell(
                settings, None, "codex-bridge-test"
            )
            argv, extra_env = self.runner.build_ssh_command(settings, shell)
            resume_shell = self.runner.build_remote_shell(
                settings, "thread-1", "codex-bridge-test"
            )
        self.assertEqual(settings.target, "test@172.31.8.205:/workspace")
        self.assertIn("cd /home/test/codex", shell)
        self.assertIn("docker compose run", shell)
        self.assertIn("--rm", shell)
        self.assertIn("-T", shell)
        self.assertIn("exec", shell)
        self.assertIn("-C /workspace", shell)
        self.assertIn("resume", resume_shell)
        self.assertIn("thread-1", resume_shell)
        self.assertEqual(argv[0], "sshpass")
        self.assertIn("-e", argv)
        self.assertIn("test@172.31.8.205", argv)
        self.assertEqual(extra_env["SSHPASS"], "secret-pass")
        self.assertNotIn("secret-pass", " ".join(argv))

    def test_remote_submit_records_ssh_target(self):
        with mock.patch.dict(
            os.environ,
            {
                "CODEX_SSH_HOST": "172.31.8.205",
                "CODEX_SSH_USER": "test",
                "CODEX_SSH_PASSWORD": "secret-pass",
                "CODEX_SSH_STRICT_HOST_KEY": "no",
                "CODEX_REMOTE_PROJECT_DIR": "/home/test/codex",
                "CODEX_REMOTE_WORKDIR": "/workspace",
            },
        ), mock.patch.object(self.plugin, "spawn_worker", return_value=123):
            output = self.plugin.COMMAND_PROVIDER.handle(
                "codex inspect remote", ActionContext()
            )
            settings = self.config.load_settings()
            job = self.jobs.latest_job(settings, statuses={"pending"})
        self.assertIn("Codex 任务已提交", output)
        self.assertIn("test@172.31.8.205:/workspace", output)
        self.assertIn("远程项目", output)
        self.assertEqual(job["mode"], "ssh")
        self.assertEqual(job["target"], "test@172.31.8.205:/workspace")

    def test_worker_runs_codex_and_sends_webhook(self):
        settings, job = self._enqueue("inspect logs")
        finished = self._run(settings, job)
        self.assertEqual(finished["status"], "done")
        self.assertEqual(finished["thread_id"], "thread-123")
        self.assertIn("result from codex", finished["final_message"])
        self.assertEqual(self.config.get_thread_id(settings, "test-key"), "thread-123")
        payloads = WebhookHandler.snapshot()
        self.assertEqual(len(payloads), 1)
        self.assertEqual(payloads[0]["msgtype"], "text")
        text = payloads[0]["text"]["content"]
        self.assertIn("Codex 任务完成", text)
        self.assertIn("result from codex", text)
        self.assertNotIn("```", text)
        self.assertTrue((self.root / "last-result.md").is_file())

    def test_markdown_notification_mode_remains_available(self):
        with mock.patch.dict(os.environ, {"CODEX_NOTIFY_MSGTYPE": "markdown"}):
            settings, job = self._enqueue("markdown mode")
            self._run(settings, job)
        payloads = WebhookHandler.snapshot()
        self.assertEqual(len(payloads), 1)
        self.assertEqual(payloads[0]["msgtype"], "markdown")
        self.assertIn("Codex 任务完成", payloads[0]["markdown"]["title"])
        self.assertNotIn("```", payloads[0]["markdown"]["text"])

    def test_resume_uses_saved_thread(self):
        settings = self.config.load_settings()
        self.config.set_thread_id(settings, "test-key", "thread-old")
        settings, job = self._enqueue("继续分析")
        finished = self._run(settings, job)
        args = self._args()
        self.assertEqual(len(args), 1)
        self.assertIn("resume", args[0])
        self.assertIn("thread-old", args[0])
        self.assertEqual(finished["thread_id"], "thread-123")
        self.assertEqual(self.config.get_thread_id(settings, "test-key"), "thread-123")

    def test_continue_uses_task_thread(self):
        settings, first = self._enqueue("检查日志", force_new=True)
        self._run(settings, first)
        settings, job = self._enqueue(f"continue {first['id']} 继续分析")
        self.assertEqual(job["requested_thread"], "thread-123")
        finished = self._run(settings, job)
        args = self._args()
        self.assertIn("resume", args[1])
        self.assertIn("thread-123", args[1])
        self.assertEqual(finished["status"], "done")

    def test_new_thread_skips_resume(self):
        settings = self.config.load_settings()
        self.config.set_thread_id(settings, "test-key", "thread-old")
        settings, job = self._enqueue("new", force_new=True)
        finished = self._run(settings, job)
        args = self._args()
        self.assertNotIn("resume", args[0])
        self.assertEqual(finished["status"], "done")

    def test_missing_resume_thread_falls_back_to_new(self):
        settings = self.config.load_settings()
        self.config.set_thread_id(settings, "test-key", "missing-thread")
        with mock.patch.dict(os.environ, {"FAKE_CODEX_MODE": "resume-missing"}):
            settings, job = self._enqueue("继续分析")
            finished = self._run(settings, job)
        args = self._args()
        self.assertEqual(len(args), 2)
        self.assertIn("resume", args[0])
        self.assertNotIn("resume", args[1])
        self.assertEqual(finished["status"], "done")
        self.assertTrue(finished["retried_new_thread"])
        self.assertEqual(self.config.get_thread_id(settings, "test-key"), "thread-123")

    def test_failure_sends_failure_notification(self):
        with mock.patch.dict(os.environ, {"FAKE_CODEX_MODE": "fail"}):
            settings, job = self._enqueue("fail please")
            finished = self._run(settings, job)
        self.assertEqual(finished["status"], "failed")
        self.assertIn("boom", finished["error"])
        payloads = WebhookHandler.snapshot()
        self.assertEqual(len(payloads), 1)
        self.assertEqual(payloads[0]["msgtype"], "text")
        content = payloads[0]["text"]["content"]
        self.assertIn("Codex 任务失败", content)
        self.assertIn("boom", content)

    def test_status_and_result_commands(self):
        settings, job = self._enqueue("inspect logs")
        self._run(settings, job)
        status = self.plugin.COMMAND_PROVIDER.handle("codex ls", ActionContext())
        self.assertIn(job["id"], status)
        result = self.plugin.COMMAND_PROVIDER.handle(
            f"codex result {job['id']}", ActionContext()
        )
        self.assertIn("result from codex", result)
        self.assertNotIn("```", result)
        queue = self.plugin.COMMAND_PROVIDER.handle("codex ps", ActionContext())
        self.assertIn("暂无任务", queue)

    def test_sessions_and_reset(self):
        settings, job = self._enqueue("检查日志")
        self._run(settings, job)
        sessions = self.plugin.COMMAND_PROVIDER.handle("codex sessions", ActionContext())
        self.assertIn("默认", sessions)
        self.assertNotIn("thread-123", sessions)
        reset = self.plugin.COMMAND_PROVIDER.handle("codex reset", ActionContext())
        self.assertIn("已清除", reset)
        self.assertIsNone(self.config.get_thread_id(settings, "test-key"))

    def test_reserved_word_can_be_forced_with_run(self):
        with mock.patch.object(self.plugin, "spawn_worker", return_value=123):
            output = self.plugin.COMMAND_PROVIDER.handle(
                "codex run status", ActionContext()
            )
        self.assertIn("Codex 任务已提交", output)
        settings = self.config.load_settings()
        job = self.jobs.latest_job(settings, statuses={"pending"})
        self.assertEqual(job["prompt"], "status")

    def test_missing_codex_binary_is_reported(self):
        with mock.patch.dict(os.environ, {"CODEX_BIN": str(self.root / "missing")}):
            output = self.plugin.COMMAND_PROVIDER.handle("codex hi", ActionContext())
        self.assertIn("命令未执行", output)
        self.assertIn("CODEX_BIN", output)

    def test_monitor_spawns_worker_only_when_needed(self):
        settings = self.config.load_settings()
        with mock.patch.object(self.plugin, "spawn_worker", return_value=9) as spawn:
            result = self.plugin.MONITOR_PROVIDER.check({}, ActionContext())
        self.assertTrue(result.ok)
        spawn.assert_not_called()

        self._enqueue("pending")
        with mock.patch.object(self.plugin, "spawn_worker", return_value=9) as spawn:
            result = self.plugin.MONITOR_PROVIDER.check({}, ActionContext())
        self.assertTrue(result.ok)
        spawn.assert_called_once()


if __name__ == "__main__":
    unittest.main()
