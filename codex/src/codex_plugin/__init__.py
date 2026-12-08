from __future__ import annotations

import os
import shutil
from pathlib import Path
from typing import Any, Mapping, Sequence

from dingtalk_ops_bridge.plugin_api import (
    PLUGIN_API_VERSION,
    ActionContext,
    MonitorResult,
)

from .config import (
    CodexConfigError,
    CodexSettings,
    clear_thread_id,
    get_thread_id,
    load_settings,
    load_thread_state,
    set_thread_id,
)
from .jobs import (
    TERMINAL_STATUSES,
    JobError,
    create_job,
    latest_job,
    list_jobs,
    load_job,
    jobs_needing_worker,
)


HELP_COMMANDS = {"help", "?", "/help", "h", "帮助"}
STATUS_COMMANDS = {"status", "jobs", "queue", "list", "列表", "状态"}
RESULT_COMMANDS = {"result", "last", "show", "输出", "结果"}
THREAD_COMMANDS = {"threads", "sessions", "session", "会话"}
THREAD_RUN_COMMANDS = {"thread", "resume"}
NEW_COMMANDS = {"new", "新会话"}
RUN_COMMANDS = {"run", "ask", "执行", "请求"}
RESET_COMMANDS = {"reset", "清除会话"}
USE_COMMANDS = {"use", "switch", "切换"}


def spawn_worker(settings: CodexSettings) -> int:
    from .worker import spawn_worker as _spawn_worker

    return _spawn_worker(settings)


class CodexCommandProvider:
    api_version = PLUGIN_API_VERSION
    command_prefixes = ("codex",)

    def handle(self, prompt: str, context: ActionContext) -> str | None:
        text = (prompt or "").strip()
        if not text:
            return None
        parts = text.split(maxsplit=1)
        if parts[0].casefold() != "codex":
            return None
        rest = parts[1].strip() if len(parts) > 1 else ""
        if not rest:
            return _format_help()
        try:
            return self._dispatch(rest, context)
        except (CodexConfigError, JobError, OSError) as exc:
            return _error(str(exc))
        except Exception as exc:
            return _error(f"Codex 插件执行失败：{exc}")

    def _dispatch(self, rest: str, context: ActionContext) -> str:
        command, remainder = _split_first(rest)
        lowered = command.casefold()
        if lowered in HELP_COMMANDS:
            return _format_help(remainder)
        if lowered in STATUS_COMMANDS:
            settings = load_settings()
            if remainder:
                return _format_job_detail(settings, remainder)
            statuses = {"pending", "running"} if lowered in {"queue"} else None
            return _format_job_list(settings, statuses=statuses)
        if lowered in RESULT_COMMANDS:
            settings = load_settings()
            return _format_result(settings, remainder)
        if lowered in THREAD_COMMANDS:
            settings = load_settings()
            return _format_threads(settings)
        if lowered in THREAD_RUN_COMMANDS:
            thread_id, thread_prompt = _split_first(remainder)
            if not thread_id or not thread_prompt:
                return _error("用法：`codex thread <线程ID> <请求>`。")
            return _submit(
                load_settings(),
                thread_prompt,
                requested_thread=thread_id,
            )
        if lowered in RESET_COMMANDS:
            settings = load_settings()
            removed = clear_thread_id(settings, settings.conversation_key)
            if removed:
                return "### Codex 会话\n\n已清除当前会话的 Codex 线程映射，下一条请求会新建线程。"
            return "### Codex 会话\n\n当前会话没有已保存的 Codex 线程。"
        if lowered in USE_COMMANDS:
            if not remainder:
                return _error("`codex use` 需要线程 ID。")
            return _use_thread(load_settings(), remainder)
        if lowered in NEW_COMMANDS:
            return _submit(load_settings(), remainder, force_new=True)
        if lowered in RUN_COMMANDS:
            return _submit(load_settings(), remainder)
        return _submit(load_settings(), rest)

    def help(self, topic: str, context: ActionContext) -> str | None:
        text = (topic or "").strip()
        parts = text.split()
        if parts and parts[0].casefold() == "codex":
            parts = parts[1:]
        if not parts:
            return _format_help()
        command = parts[0].casefold()
        if command in HELP_COMMANDS | STATUS_COMMANDS | RESULT_COMMANDS:
            return _format_help(command)
        if command in THREAD_COMMANDS | THREAD_RUN_COMMANDS:
            return _format_help("thread")
        if command in NEW_COMMANDS | RUN_COMMANDS:
            return _format_help("run")
        if command in RESET_COMMANDS:
            return _format_help("reset")
        return None

    def help_lines(self) -> Sequence[str]:
        return (
            "- `codex <请求>`：提交给宿主机 Codex 后台执行，完成后异步返回结果",
            "- `codex new <请求>`：新建 Codex 线程执行",
            "- `codex status` / `codex result [任务ID]`：查看任务状态和结果",
            "- `codex threads`：查看当前钉钉会话绑定的 Codex 线程",
        )


class CodexJobMonitorProvider:
    api_version = PLUGIN_API_VERSION
    type_name = "codex-jobs"

    def monitors(self, context: ActionContext) -> Mapping[str, Mapping[str, Any]]:
        try:
            settings = load_settings()
            interval = settings.worker_interval_seconds
        except Exception:
            interval = 30.0
        return {
            "codex-jobs": {
                "description": "唤醒 Codex 异步任务 worker，并接管重启前的排队任务",
                "check": {"type": self.type_name},
                "intervalSeconds": interval,
                "timeoutSeconds": 10,
                "severity": "warning",
                "repeatAlertSeconds": 0,
                "notifyRecovery": False,
                "enabled": True,
            }
        }

    def validate(self, check: Mapping[str, Any]) -> None:
        return None

    def check(self, check: Mapping[str, Any], context: ActionContext) -> MonitorResult:
        try:
            settings = load_settings()
            jobs = jobs_needing_worker(settings)
        except Exception as exc:
            return MonitorResult(False, "无法读取 Codex 任务队列", str(exc))
        if not jobs:
            return MonitorResult(True, "没有待执行的 Codex 任务")
        try:
            pid = spawn_worker(settings)
        except Exception as exc:
            return MonitorResult(False, "无法启动 Codex worker", str(exc))
        return MonitorResult(True, f"{len(jobs)} 个任务待执行；worker pid={pid}")


def _submit(
    settings: CodexSettings,
    prompt: str,
    *,
    force_new: bool = False,
    requested_thread: str | None = None,
) -> str:
    prompt = (prompt or "").strip()
    if not prompt:
        return _error("`codex` 需要请求内容，例如 `codex 检查今天的部署日志`。")
    if len(prompt) > settings.max_prompt_chars:
        return _error(
            f"请求过长：{len(prompt)} 字符，上限 {settings.max_prompt_chars}。"
        )
    _check_codex_binary(settings)
    if not settings.remote_enabled:
        settings.workdir.mkdir(parents=True, exist_ok=True)
        if not settings.workdir.is_dir():
            return _error(f"CODEX_WORKDIR 不是目录：{settings.workdir}")
    job = create_job(
        settings,
        prompt,
        force_new=force_new,
        requested_thread=requested_thread,
    )
    start_error = None
    try:
        spawn_worker(settings)
    except Exception as exc:
        start_error = str(exc)
    thread_id = None if force_new else (
        requested_thread or get_thread_id(settings, settings.conversation_key)
    )
    lines = [
        "### Codex 任务已提交",
        "",
        f"- 任务：`{job['id']}`",
        f"- 会话：`{thread_id}`" if thread_id else "- 会话：新建线程",
        f"- 目标：`{settings.target}`",
        f"- 沙箱：`{settings.sandbox}`",
        "",
        f"完成后会通过钉钉异步返回结果。可用 `codex result {job['id']}` 查询。",
    ]
    if settings.remote_enabled:
        lines.insert(4, f"- 远程项目：`{settings.remote_project_dir}` ({settings.remote_compose_service})")
    if start_error:
        lines.extend(
            [
                "",
                f"> 后台 worker 未启动：{start_error}",
                "> 监控进程会继续尝试接管排队任务。",
            ]
        )
    return "\n".join(lines)


def _check_codex_binary(settings: CodexSettings) -> None:
    if settings.remote_enabled:
        return
    candidate = settings.codex_bin
    if os.sep in candidate:
        path = Path(candidate).expanduser()
        if not path.is_file() or not os.access(path, os.X_OK):
            raise CodexConfigError(f"CODEX_BIN 不存在或不可执行：{path}")
        return
    if shutil.which(candidate) is None:
        raise CodexConfigError(
            f"找不到 Codex 可执行文件 `{candidate}`；请设置 CODEX_BIN 或检查 PATH。"
        )


def _format_job_list(settings: CodexSettings, *, statuses: set[str] | None) -> str:
    jobs = list_jobs(settings, statuses=statuses)
    if not jobs:
        return "### Codex 任务\n\n暂无任务。"
    jobs = jobs[-12:]
    lines = [
        "### Codex 任务",
        "",
        "| 任务 | 状态 | 会话 | 创建 | 请求 |",
        "| --- | --- | --- | --- | --- |",
    ]
    for job in reversed(jobs):
        lines.append(
            "| `{id}` | {icon} {status} | `{thread}` | {created} | {prompt} |".format(
                id=_table(str(job.get("id") or "-")),
                icon=_status_icon(str(job.get("status") or "unknown")),
                status=_table(str(job.get("status") or "-")),
                thread=_table(str(job.get("thread_id") or "-")),
                created=_table(str(job.get("created_at") or "-")),
                prompt=_table(_inline(str(job.get("prompt") or ""), 60)),
            )
        )
    lines.extend(["", "结果：`codex result <任务ID>`；队列：`codex queue`。"])
    return "\n".join(lines)


def _format_job_detail(settings: CodexSettings, job_id: str) -> str:
    job = load_job(settings, job_id.strip())
    if job is None:
        return _error(f"未找到任务：`{job_id}`")
    return _format_job(settings, job, include_result=True)


def _format_result(settings: CodexSettings, job_id: str) -> str:
    job = (
        load_job(settings, job_id.strip())
        if job_id.strip()
        else latest_job(settings, statuses=TERMINAL_STATUSES)
    )
    if job is None:
        return "### Codex 结果\n\n暂无已完成任务。"
    status = str(job.get("status"))
    if status not in TERMINAL_STATUSES:
        return (
            f"### Codex 任务 `{job.get('id')}`\n\n"
            f"当前状态：**{status}**，尚未完成。"
        )
    return _format_job(settings, job, include_result=True)


def _format_job(
    settings: CodexSettings,
    job: dict[str, Any],
    *,
    include_result: bool,
) -> str:
    status = str(job.get("status") or "unknown")
    lines = [
        f"### {_status_icon(status)} Codex 任务 `{job.get('id')}`",
        "",
        f"- 状态：**{status}**",
        f"- 会话：`{job.get('thread_id') or '-'}`",
        f"- 目标：`{job.get('target') or job.get('workdir') or settings.target}`",
        f"- 创建：`{job.get('created_at') or '-'}`",
        f"- 更新：`{job.get('updated_at') or '-'}`",
        f"- 耗时：**{_duration_text(int(job.get('duration_ms') or 0))}**",
        f"- 请求：{_inline(str(job.get('prompt') or ''), 500)}",
    ]
    if include_result:
        content = str(job.get("final_message") or "").strip()
        error = str(job.get("error") or "").strip()
        if content:
            lines.extend(["", "#### 结果", "", _code_block(content, settings.max_output_chars)])
        if error:
            lines.extend(["", "#### 错误", "", _code_block(error, 4000)])
        if not content and not error:
            lines.extend(["", "(no output)"])
    if job.get("notify_error"):
        lines.extend(["", f"> 异步通知失败：{job['notify_error']}"])
    return "\n".join(lines)


def _format_threads(settings: CodexSettings) -> str:
    state = load_thread_state(settings.state_file)
    conversations = state.get("conversations", {})
    if not isinstance(conversations, dict) or not conversations:
        return "### Codex 会话\n\n尚未绑定任何 Codex 线程。"
    lines = [
        "### Codex 会话",
        "",
        f"- 当前会话键：`{settings.conversation_key}`",
        "",
        "| 会话键 | 线程 | 更新时间 |",
        "| --- | --- | --- |",
    ]
    for key, entry in sorted(conversations.items()):
        if not isinstance(entry, dict):
            continue
        marker = " *" if key == settings.conversation_key else ""
        lines.append(
            "| `{key}`{marker} | `{thread}` | {updated} |".format(
                key=_table(str(key)),
                marker=marker,
                thread=_table(str(entry.get("thread_id") or "-")),
                updated=_table(str(entry.get("updated_at") or "-")),
            )
        )
    return "\n".join(lines)


def _use_thread(settings: CodexSettings, thread_id: str) -> str:
    thread_id = thread_id.strip()
    if not thread_id:
        return _error("需要线程 ID。")
    set_thread_id(settings, settings.conversation_key, thread_id)
    return (
        "### Codex 会话\n\n"
        f"当前会话已绑定线程 `{thread_id}`。下一条 `codex <请求>` 会续聊该线程。"
    )


def _format_help(topic: str = "") -> str:
    lines = [
        "### codex 插件",
        "",
        "把请求提交给宿主机 Codex，后台执行，完成后通过钉钉 Webhook 异步返回结果。",
        "",
        "**命令**",
        "- `codex <请求>`：续聊当前线程并提交请求",
        "- `codex new <请求>`：新建线程并提交请求",
        "- `codex run <请求>`：强制把保留字当作请求内容",
        "- `codex status [任务ID]`：查看最近任务或单个任务",
        "- `codex queue`：查看排队和执行中的任务",
        "- `codex result [任务ID]`：查看最近完成或指定任务的结果",
        "- `codex threads`：查看钉钉会话与 Codex 线程的绑定",
        "- `codex use <线程ID>`：手动绑定当前会话到指定线程",
        "- `codex reset`：清除当前会话的线程绑定",
        "",
        "**配置**",
        "- `CODEX_BIN`：Codex 可执行文件，默认 `codex`",
        "- `CODEX_SSH_HOST` / `CODEX_SSH_USER` / `CODEX_SSH_PASSWORD`：远程 Codex SSH 连接",
        "- `CODEX_REMOTE_PROJECT_DIR`：远程 codex compose 项目目录，例如 `/home/test/codex`",
        "- `CODEX_REMOTE_COMPOSE_SERVICE`：远程 compose 服务名，默认 `codex`",
        "- `CODEX_REMOTE_WORKDIR`：远程容器工作目录，默认 `/workspace`",
        "- `CODEX_WORKDIR`：未使用 SSH 时的本地 Codex 工作目录",
        "- `CODEX_SANDBOX`：`read-only` / `workspace-write` / `danger-full-access`",
        "- `CODEX_APPROVAL_POLICY`：默认 `never`，异步场景不建议改为交互审批",
        "- `CODEX_TIMEOUT_SECONDS`：单次执行超时，默认 1800，0 表示不限制",
        "- `CODEX_NOTIFY`：是否通过 Webhook 异步发送结果，默认开启",
        "",
        "结果默认发送到 `DINGTALK_WEBHOOK_URL` 对应的钉钉机器人。",
    ]
    if topic == "run":
        lines.extend(
            [
                "",
                "**示例**",
                "```text",
                "codex 检查 /data/applogs 下最近的错误日志",
                "codex new 重新梳理部署失败原因",
                "codex 继续排查刚才的报错",
                "codex result 20261207T113542Z-a1b2c3d4",
                "```",
            ]
        )
    return "\n".join(lines)


def _split_first(text: str) -> tuple[str, str]:
    parts = (text or "").strip().split(maxsplit=1)
    if not parts:
        return "", ""
    return parts[0], parts[1].strip() if len(parts) > 1 else ""


def _status_icon(status: str) -> str:
    return {
        "pending": "⏳",
        "running": "🔄",
        "done": "✅",
        "failed": "❌",
        "canceled": "⚪",
    }.get(status, "❔")


def _inline(text: str, limit: int) -> str:
    value = " ".join(text.split())
    if len(value) > limit:
        value = value[: limit - 3] + "..."
    return value.replace("`", "'")


def _table(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", " ")


def _code_block(text: str, limit: int) -> str:
    value = text.rstrip()
    if len(value) > limit:
        value = value[: max(0, limit - 20)] + "\n... [truncated]"
    return "```text\n" + value.replace("```", "'''") + "\n```"


def _duration_text(milliseconds: int) -> str:
    if milliseconds < 1000:
        return f"{milliseconds}ms"
    seconds = milliseconds / 1000
    if seconds < 60:
        return f"{seconds:.2f}s"
    minutes = seconds / 60
    if minutes < 60:
        return f"{minutes:.1f}m"
    return f"{minutes / 60:.1f}h"


def _error(message: str) -> str:
    return "\n".join(
        [
            "### Codex 命令未执行",
            "",
            f"- 原因：{message}",
            "- 帮助：发送 `codex help`。",
        ]
    )


COMMAND_PROVIDER = CodexCommandProvider()
MONITOR_PROVIDER = CodexJobMonitorProvider()
