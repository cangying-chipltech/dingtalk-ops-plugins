from __future__ import annotations

import importlib
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from dingtalk_ops_bridge.action_api import ActionContext


class ParallelCommandTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        source = str(Path(__file__).resolve().parents[1] / "src")
        with mock.patch.object(sys, "path", [source, *sys.path]):
            cls.plugin = importlib.import_module("codex_plugin")

    def setUp(self):
        self.settings = SimpleNamespace(
            max_concurrency=3, max_queue_size=20, max_prompt_chars=500,
            max_output_chars=500, conversation_key="room", remote_enabled=False,
            target="local", sandbox="read-only", workdir=mock.Mock(),
        )
        self.patch("load_settings", return_value=self.settings)
        self.patch("_check_codex_binary")
        self.spawn = self.patch("spawn_worker")
        self.create = self.patch("create_job", side_effect=lambda settings, prompt, **kw: {
            "id": "T002", "prompt": prompt, **kw,
        })
        self.job = dict(id="T001", status="done", prompt="原请求", session="发布",
                        resource="prod", thread_id="...", events=["开始", "完成"],
                        progress="已部署", duration_ms=2500)
        self.load = self.patch("load_job", return_value=self.job)

    def patch(self, name, **kwargs):
        patcher = mock.patch.object(self.plugin, name, **kwargs)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def command(self, text):
        return self.plugin.COMMAND_PROVIDER.handle(f"codex {text}", ActionContext())

    def test_submission_prefixes(self):
        for prefix, session, independent, resource in [
            ("@发布", "发布", False, ""), ("new", "", True, ""),
            ("@发布 --lock prod", "发布", False, "prod"),
            ("--lock prod @发布", "发布", False, "prod"),
            ("new --lock prod", "", True, "prod"),
            ("--lock prod new", "", True, "prod"),
        ]:
            with self.subTest(prefix=prefix):
                output = self.command(f"{prefix} 检查  日志")
                self.assertIn("T002", output)
                self.assertIn("独立" if independent else "@发布", output)
                self.create.assert_called_with(
                    self.settings, "检查  日志", session=session, resource=resource,
                    force_new=independent, requested_thread=None,
                )
        self.assertIn("默认", self.command("--lock prod 检查"))
        self.assertEqual(self.create.call_args.kwargs["resource"], "prod")
        self.command("run @发布 --lock prod status")
        self.assertEqual(self.create.call_args.args[1], "@发布 --lock prod status")

    def test_invalid_arguments_do_not_submit_or_bind(self):
        for text in ("@ 缺少名称", "@发布", "new @发布 请求", "@a @b 请求",
                     "--lock", "--lock prod", "--lock a --lock b 请求",
                     "thread -bad 请求", "use -bad", "use two words",
                     "retry", "retry T001 extra", "continue T001", "cancel"):
            with self.subTest(text=text):
                self.assertIn("未执行", self.command(text))
        for thread in ("-bad", "two words"):
            self.job["thread_id"] = thread
            self.assertIn("线程 ID", self.command("retry T001"))
        self.create.assert_not_called()
        self.spawn.assert_not_called()

    def test_retry_and_continue_preserve_context(self):
        for status, session, independent, thread in [
            ("done", "发布", False, "..."), ("failed", "", True, "thread-1"),
            ("canceled", "", False, None),
        ]:
            self.job.update(status=status, session=session, force_new=independent, thread_id=thread)
            for text, prompt in [("retry T001", "原请求"), ("continue T001 新 请求", "新 请求")]:
                with self.subTest(status=status, text=text):
                    self.assertIn("T002", self.command(text))
                    self.create.assert_called_with(
                        self.settings, prompt, session=session, resource="prod",
                        force_new=independent, requested_thread=thread,
                    )

    def test_active_and_missing_jobs_cannot_be_resubmitted(self):
        for status in ("pending", "running", "canceling"):
            self.job["status"] = status
            for text in ("retry T001", "continue T001 请求"):
                self.assertIn("尚未结束", self.command(text))
        self.load.return_value = None
        self.assertIn("未找到", self.command("retry T001"))
        self.create.assert_not_called()

    def test_board_and_limits(self):
        started = datetime.now(timezone.utc) - timedelta(minutes=5)
        listing = self.patch("list_jobs", return_value=[
            dict(self.job, status="running", started_at=started.isoformat()),
            dict(id="T002", status="canceling"),
            dict(id="T003", status="pending", waiting="等待资源 prod"),
        ])
        output = self.command("ps")
        listing.assert_called_with(self.settings, statuses={"pending", "running", "canceling"})
        for value in ("2/3", "1/20", "@发布", "已部署", "5.0m", "等待资源 prod", "canceling"):
            self.assertIn(value, output)
        listing.return_value = []
        self.assertIn("暂无任务", self.command("ps"))
        self.assertIn("0/3", self.command("ps"))
        self.assertIn("20", self.command("limit"))

    def test_history_logs_and_legacy_id(self):
        self.patch("list_jobs", return_value=[self.job])
        self.assertIn("T001", self.command("ls"))
        legacy = "20261207T113542Z-a1b2c3d4"
        self.assertIn("2.50s", self.command(f"result {legacy}"))
        self.load.assert_called_with(self.settings, legacy)
        self.assertIn("开始\n完成", self.command("logs T001"))

    def test_cancel_and_sessions(self):
        with mock.patch.object(self.plugin.jobs, "cancel_job", create=True) as cancel:
            for status in ("canceling", "canceled"):
                cancel.return_value = dict(self.job, status=status)
                self.assertIn(status, self.command("cancel T001"))
                cancel.assert_called_with(self.settings, "T001")
            cancel.side_effect = self.plugin.JobError("已结束")
            self.assertIn("已结束", self.command("cancel T001"))
        mappings = {"": "thread-default", "发布": "thread-release"}
        with mock.patch.object(self.plugin.jobs, "sessions", create=True, return_value=mappings):
            output = self.command("sessions")
            self.assertIn("默认", output)
            self.assertIn("@发布", output)
            self.assertNotIn("thread-release", output)

    def test_retired_commands_never_submit(self):
        for command in ("queue", "status T001", "threads", "use abc", "thread abc 查询", "resume abc 查询"):
            self.assertIn("旧命令已移除", self.command(command))
        self.assertIn("未执行", self.command("continue"))
        self.create.assert_not_called()
        self.spawn.assert_not_called()
