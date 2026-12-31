from __future__ import annotations

import os
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

from dingtalk_ops_bridge.plugin_api import (
    PLUGIN_API_VERSION,
    ActionContext,
    MonitorResult,
)

from . import jobs
from .config import (
    CodexConfigError,
    CodexSettings,
    clear_thread_id,
    load_settings,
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
RETIRED = {
    **dict.fromkeys(('status', 'jobs', 'list', '列表', '状态'), 'ls'),
    'queue': 'ps',
    **dict.fromkeys(('threads', 'session', '会话'), 'sessions'),
    **dict.fromkeys(('thread', 'resume', 'use', 'switch', '切换'), 'continue T001 <请求>'),
    **dict.fromkeys(('last', 'show', '输出', '结果'), 'result'),
}
JOB_COMMANDS = {"logs", "cancel", "retry", "continue"}
RUNNING = {"running", "canceling"}
NEW_COMMANDS = {"new", "新会话"}
RUN_COMMANDS = {"run", "ask", "执行", "请求"}
RESET_COMMANDS = {"reset", "清除会话"}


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
            return _format_help()
        if lowered in RETIRED:
            replacement = RETIRED[lowered]
            if remainder and replacement in {'ls', 'ps'}:
                replacement = 'result <任务ID>'
            return _error(f"旧命令已移除，请用 `codex {replacement}`。普通请求请用 `codex run <请求>`。")
        if lowered in {'ps', 'ls'}:
            if remainder:
                return _error('查询单个任务请用 `codex result <任务ID>`。')
            return _format_job_list(load_settings(), board=lowered == 'ps')
        if lowered == "limit":
            settings = load_settings()
            return f"### Codex 限制\n\n并发上限：{settings.max_concurrency}，队列上限：{settings.max_queue_size}。"
        if lowered in JOB_COMMANDS:
            return _job_command(load_settings(), lowered, remainder)
        if lowered == 'result':
            return _format_result(load_settings(), remainder)
        if lowered == 'sessions':
            return _format_sessions(load_settings())
        if lowered in RESET_COMMANDS:
            settings = load_settings()
            removed = clear_thread_id(settings, settings.conversation_key)
            if removed:
                return "### Codex 会话\n\n已清除当前会话的 Codex 线程映射，下一条请求会新建线程。"
            return "### Codex 会话\n\n当前会话没有已保存的 Codex 线程。"
        if lowered in RUN_COMMANDS:
            return _submit(load_settings(), remainder)
        return _submit_request(load_settings(), rest)

    def help(self, topic: str, context: ActionContext) -> str | None:
        text = (topic or "").strip()
        parts = text.split()
        if parts and parts[0].casefold() == "codex":
            parts = parts[1:]
        if not parts:
            return _format_help()
        command = parts[0].casefold()
        commands = HELP_COMMANDS | JOB_COMMANDS | NEW_COMMANDS | RUN_COMMANDS | RESET_COMMANDS
        if command in commands | {'ps', 'ls', 'result', 'sessions', 'limit', '--lock'} or command.startswith('@'):
            return _format_help()
        return None

    def help_lines(self) -> Sequence[str]:
        return (
            "- `codex <请求>`：提交给宿主机 Codex 后台执行，完成后异步返回结果",
            "- `codex @名称 <请求>` / `codex new <请求>`：命名会话或独立任务，可加 `--lock 资源`",
            "- `codex ps` / `codex limit`：查看队列、进度和并发限制",
            "- `codex logs T001` / `codex cancel T001` / `codex retry T001` / `codex continue T001 <请求>`：管理任务",
            "- `codex ls` / `codex result [任务ID]`：查看历史和结果",
            "- `codex sessions`：查看已保存的会话",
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


def _submit_request(settings: CodexSettings, text: str) -> str:
    session = resource = ""
    force_new = False
    while text:
        token, rest = _split_first(text)
        if token == "--lock":
            if resource:
                return _error("每个任务只能指定一个 --lock 资源。")
            resource, rest = _split_first(rest)
            if not resource or resource.startswith(("-", "@")):
                return _error("用法：`codex --lock <资源> <请求>`。")
        elif token.startswith("@") or (not force_new and not session and token.casefold() in NEW_COMMANDS):
            if session or force_new or token.startswith(("@@", "@-")) or token == "@":
                return _error("请指定一个有效的 @会话名，或使用 new 独立执行。")
            if token.startswith("@"):
                session = token[1:]
            else:
                force_new = True
        else:
            break
        text = rest
    return _submit(settings, text, session=session, resource=resource, force_new=force_new)


def _job_command(settings: CodexSettings, command: str, text: str) -> str:
    job_id, prompt = _split_first(text)
    if command == "continue":
        if not job_id or not prompt:
            return _error("用法：`codex continue T001 <请求>`。")
    elif prompt or (not job_id and command != "logs"):
        return _error(f"用法：`codex {command} T001`。")
    if command == "cancel":
        job = jobs.cancel_job(settings, job_id)
        if job['status'] not in ('canceling', 'canceled'):
            return _error(f"任务 {job_id} 已结束，不能取消。")
        message = "正在取消" if job["status"] == "canceling" else "已取消"
        return f"### Codex 任务 `{job['id']}`\n\n{message}（{job['status']}）。"
    job = load_job(settings, job_id) if job_id else latest_job(settings)
    if not job:
        return _error(f"未找到任务：`{job_id}`" if job_id else "暂无任务。")
    if command == "logs":
        events = "\n".join(job.get("events") or []) or "暂无日志。"
        return (f"### Codex 日志 `{job['id']}`\n\n"
                f"{job['status']} · {_elapsed(job)} · {job.get('progress') or '-'}\n\n"
                f"{_text_block(events, settings.max_output_chars)}")
    if job["status"] not in TERMINAL_STATUSES:
        return _error(f"任务 `{job_id}` 尚未结束（{job['status']}），只能重试或继续终态任务。")
    return _submit(
        settings, prompt if command == "continue" else job["prompt"],
        session=job.get("session") or "", resource=job.get("resource") or "",
        force_new=bool(job.get("force_new")), requested_thread=job.get("thread_id") or None,
    )


def _validate_thread(thread_id: str) -> None:
    if not thread_id or thread_id.startswith("-") or any(c.isspace() for c in thread_id):
        raise JobError("线程 ID 必须是单个非空字符串，且不能以 - 开头。")


def _submit(
    settings: CodexSettings,
    prompt: str,
    *,
    force_new: bool = False,
    requested_thread: str | None = None,
    session: str = "",
    resource: str = "",
) -> str:
    if requested_thread is not None:
        _validate_thread(requested_thread)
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
        session=session,
        resource=resource,
    )
    start_error = None
    try:
        spawn_worker(settings)
    except Exception as exc:
        start_error = str(exc)
    lines = [
        "### Codex 任务已提交",
        "",
        f"- 任务：`{job['id']}`",
        f"- 会话：`{_session_label(job)}`",
        f"- 目标：`{settings.target}`",
        f"- 沙箱：`{settings.sandbox}`",
        "",
        f"完成后会通过钉钉异步返回结果。可用 `codex result {job['id']}` 查询。",
    ]
    if resource:
        lines.insert(4, f"- 资源锁：`{resource}`")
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


def _session_label(job: Mapping[str, Any]) -> str:
    if job.get("force_new"):
        return "独立"
    return f"@{job['session']}" if job.get("session") else "默认"


def _elapsed(job: Mapping[str, Any]) -> str:
    if job.get("status") in RUNNING and job.get("started_at"):
        try:
            start = datetime.fromisoformat(str(job["started_at"]).replace("Z", "+00:00"))
            if start.tzinfo is None:
                start = start.replace(tzinfo=timezone.utc)
            delta = datetime.now(timezone.utc) - start
            return _duration_text(max(0, int(delta.total_seconds() * 1000)))
        except ValueError:
            pass
    return _duration_text(int(job.get("duration_ms") or 0))


def _format_job_list(settings: CodexSettings, *, board: bool) -> str:
    rows = (list_jobs(settings, statuses=RUNNING | {"pending"}) if board
            else list_jobs(settings, limit=12))
    lines = ["### Codex 任务看板" if board else "### Codex 任务", ""]
    if board:
        running = sum(job["status"] in RUNNING for job in rows)
        lines.extend([
            f"运行中：{running}/{settings.max_concurrency}，排队：{len(rows) - running}/{settings.max_queue_size}",
            "",
        ])
        rows.sort(key=lambda job: job["status"] == "pending")
    else:
        rows = rows[-12:][::-1]
    if not rows:
        return "\n".join(lines + ["暂无任务。"])
    for job in rows:
        status = job["status"]
        info = " / ".join(filter(None, (job.get("progress"), job.get("waiting"))))
        resource = f" · 锁 {job['resource']}" if job.get('resource') else ''
        lines.extend([
            f"**{job['id']}** · {status} · {_session_label(job)} · {_elapsed(job)}{resource}",
            _inline(job.get('prompt') or '', 60), _inline(info, 120), '',
        ])
    lines.extend(["", "结果：`codex result <任务ID>`；队列：`codex ps`。"])
    return "\n".join(lines)


def _format_result(settings: CodexSettings, job_id: str) -> str:
    job = (
        load_job(settings, job_id.strip())
        if job_id.strip()
        else latest_job(settings, statuses=TERMINAL_STATUSES)
    )
    if job is None:
        if job_id.strip():
            return _error(f"未找到任务：`{job_id}`")
        return "### Codex 结果\n\n暂无已完成任务。"
    status = str(job.get("status") or "unknown")
    lines = [
        f"### {_status_icon(status)} Codex 任务 `{job.get('id')}`",
        "",
        f"- 状态：**{status}**",
        f"- 会话：`{_session_label(job)}`",
        f"- 资源锁：`{job.get('resource') or '-'}`",
        f"- 进度：{job.get('progress') or '-'}",
        f"- 目标：`{job.get('target') or job.get('workdir') or settings.target}`",
        f"- 创建：`{job.get('created_at') or '-'}`",
        f"- 更新：`{job.get('updated_at') or '-'}`",
        f"- 耗时：**{_elapsed(job)}**",
        f"- 请求：{_inline(str(job.get('prompt') or ''), 500)}",
    ]
    if status in TERMINAL_STATUSES:
        content = str(job.get("final_message") or "").strip()
        error = str(job.get("error") or "").strip()
        if content:
            lines.extend(["", "#### 结果", "", _text_block(content, settings.max_output_chars)])
        if error:
            lines.extend(["", "#### 错误", "", _text_block(error, 4000)])
        if not content and not error:
            lines.extend(["", "(no output)"])
    if job.get("notify_error"):
        lines.extend(["", f"> 异步通知失败：{job['notify_error']}"])
    return "\n".join(lines)


def _format_sessions(settings: CodexSettings) -> str:
    sessions = jobs.sessions(settings)
    if not sessions:
        return "### Codex 会话\n\n尚未绑定任何 Codex 线程。"
    lines = ["### Codex 会话", ""]
    for name in sorted(sessions):
        lines.append(f"- `codex @{name} <请求>`" if name else "- 默认：`codex <请求>`")
    return "\n".join(lines)


def _format_help() -> str:
    lines = [
        "### codex 插件",
        "",
        "把请求提交给宿主机 Codex，后台执行，完成后通过钉钉 Webhook 异步返回结果。",
        "",
        "**命令**",
        "- `codex <请求>`：续聊当前线程并提交请求",
        "- `codex @名称 <请求>`：使用命名会话",
        "- `codex new <请求>`：独立执行，不占用默认会话",
        "- `codex --lock 资源 <请求>`：同一资源串行执行，只能指定一个锁，可与 @名称 或 new 组合",
        "- 例如 `codex @发布 --lock prod 检查部署` 或 `codex new --lock prod 检查日志`",
        "- `codex run <请求>`：强制把保留字当作请求内容",
        "- `codex ls`：查看最近任务",
        "- `codex ps`：查看运行数、等待原因、进度和耗时",
        "- `codex limit`：查看并发和队列上限",
        "- `codex logs [任务ID]`：查看指定任务或最新任务的事件日志",
        "- `codex cancel T001`：取消排队或运行中的任务",
        "- `codex retry T001`：重新提交已结束任务的原请求",
        "- `codex continue T001 <请求>`：沿用已结束任务的会话和资源提交新请求",
        "- `codex result [任务ID]`：查看最近完成或指定任务的结果",
        "- `codex sessions`：查看默认及命名会话",
        "- `codex reset`：重置默认会话，不影响命名会话",
    ]
    return "\n".join(lines)


def _split_first(text: str) -> tuple[str, str]:
    parts = (text or "").strip().split(maxsplit=1)
    if not parts:
        return "", ""
    return parts[0], parts[1].strip() if len(parts) > 1 else ""


def _status_icon(status: str) -> str:
    if status == "canceling":
        return "取消中"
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


def _text_block(text: str, limit: int) -> str:
    value = text.rstrip()
    if len(value) > limit:
        value = value[: max(0, limit - 20)] + "\n... [truncated]"
    return value.replace("```", "'''")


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
