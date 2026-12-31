from __future__ import annotations

import json
import os
import re
import shlex
import signal
import subprocess
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path

from .config import CodexSettings


LEASE_LABEL = "codex-bridge.lease"
LEASE_TOKEN = re.compile(r"[0-9a-fA-F]{16,128}")

MISSING_THREAD_MARKERS = (
    "session not found",
    "thread not found",
    "no such session",
    "could not find session",
    "failed to resume",
    "no recorded session",
    "unknown session",
)


@dataclass(frozen=True)
class CodexRunResult:
    exit_code: int
    thread_id: str | None
    final_message: str
    stderr: str
    timed_out: bool
    duration_ms: int
    error: str | None = None
    cleanup_failed: bool = False

    @property
    def ok(self) -> bool:
        return self.error is None and not self.timed_out and self.exit_code == 0

    @property
    def thread_missing(self) -> bool:
        combined = f"{self.stderr}\n{self.error or ''}".lower()
        return self.exit_code != 0 and any(
            marker in combined for marker in MISSING_THREAD_MARKERS
        )


def build_command(
    settings: CodexSettings,
    thread_id: str | None,
    output_last_message: Path | None,
) -> list[str]:
    return [
        settings.codex_bin,
        *_codex_args(settings, thread_id, output_last_message, remote=False),
    ]


def build_remote_shell(
    settings: CodexSettings,
    thread_id: str | None,
    container_name: str,
    lease: str | None = None,
) -> str:
    compose_args = [
        "docker",
        "compose",
        "run",
        "--rm",
        "--name",
        container_name,
        "--label",
        f"{LEASE_LABEL}={lease or uuid.uuid4().hex}",
        "-T",
        "--no-deps",
        settings.remote_compose_service,
        *_codex_args(settings, thread_id, None, remote=True),
    ]
    return (
        f"cd {shlex.quote(settings.remote_project_dir)} && "
        f"exec {shlex.join(compose_args)}"
    )


def build_ssh_command(
    settings: CodexSettings,
    remote_command: str,
) -> tuple[list[str], dict[str, str]]:
    if not settings.ssh_host:
        raise ValueError("remote execution requires CODEX_SSH_HOST")
    ssh_args = [
        "ssh",
        "-p",
        str(settings.ssh_port),
        "-o",
        f"ConnectTimeout={int(settings.ssh_connect_timeout)}",
        "-o",
        f"StrictHostKeyChecking={settings.ssh_strict_host_key}",
        "-o",
        f"UserKnownHostsFile={settings.ssh_known_hosts}",
        "-o",
        "LogLevel=ERROR",
        "-o",
        "ServerAliveInterval=30",
        "-o",
        "ServerAliveCountMax=3",
    ]
    if not settings.ssh_password and not settings.ssh_password_file:
        ssh_args.extend(["-o", "BatchMode=yes"])
    ssh_args.extend([f"{settings.ssh_user}@{settings.ssh_host}", remote_command])
    if settings.ssh_password:
        return ["sshpass", "-e", *ssh_args], {"SSHPASS": settings.ssh_password}
    if settings.ssh_password_file:
        return ["sshpass", "-f", str(settings.ssh_password_file), *ssh_args], {}
    return ssh_args, {}


def remote_container_name(run_id: str | None = None) -> str:
    raw = (run_id or uuid.uuid4().hex).strip().lower()
    sanitized = re.sub(r"[^a-z0-9_.-]", "-", raw).strip("-._")
    if not sanitized:
        sanitized = uuid.uuid4().hex[:12]
    return f"codex-bridge-{sanitized[:48]}"


def run_codex(
    settings: CodexSettings,
    prompt: str,
    thread_id: str | None,
    *,
    run_id: str | None = None,
    cancel: threading.Event | None = None,
    progress: Callable[[str], None] | None = None,
    lease_fd: int | None = None,
) -> CodexRunResult:
    """Pass a fresh UUID hex run_id per attempt to allow crash recovery."""
    if cancel is not None and cancel.is_set():
        return CodexRunResult(-1, thread_id, "", "", False, 0, error="Codex 已取消")
    if settings.remote_enabled:
        if not run_id or not LEASE_TOKEN.fullmatch(run_id):
            run_id = uuid.uuid4().hex
        settings.ssh_known_hosts.parent.mkdir(parents=True, exist_ok=True)
        shell = build_remote_shell(settings, thread_id, remote_container_name(run_id), run_id)
        command, extra_env = build_ssh_command(settings, shell)
        return _execute(settings, prompt, thread_id, command, extra_env, cancel, progress, lease=run_id)
    return _run_local(settings, prompt, thread_id, cancel, progress, lease_fd)


def _codex_args(
    settings: CodexSettings,
    thread_id: str | None,
    output_last_message: Path | None,
    *,
    remote: bool,
) -> list[str]:
    workdir = settings.remote_workdir if remote else str(settings.workdir)
    args: list[str] = ["exec"]
    if thread_id:
        args.append("resume")
    args.append("--json")
    if settings.skip_git_check:
        args.append("--skip-git-repo-check")
    if thread_id:
        args.extend(
            [
                "-c",
                f'sandbox_mode="{settings.sandbox}"',
                "-c",
                f'approval_policy="{settings.approval_policy}"',
            ]
        )
    else:
        args.extend(
            [
                "-C",
                workdir,
                "-s",
                settings.sandbox,
                "-c",
                f'approval_policy="{settings.approval_policy}"',
            ]
        )
    if settings.model:
        args.extend(["-m", settings.model])
    if settings.profile and not thread_id:
        args.extend(["-p", settings.profile])
    if output_last_message is not None:
        args.extend(["-o", str(output_last_message)])
    args.extend(settings.extra_args)
    if thread_id:
        args.append(thread_id)
    args.append("-")
    return args


def _run_local(
    settings: CodexSettings,
    prompt: str,
    thread_id: str | None,
    cancel: threading.Event | None,
    progress: Callable[[str], None] | None,
    lease_fd: int | None,
) -> CodexRunResult:
    settings.log_dir.mkdir(parents=True, exist_ok=True)
    output_handle = tempfile.NamedTemporaryFile(
        prefix="codex-last-",
        suffix=".txt",
        dir=str(settings.log_dir),
        delete=False,
    )
    output_path = Path(output_handle.name)
    output_handle.close()
    command = build_command(settings, thread_id, output_path)
    env = {}
    binary_dir = str(Path(settings.codex_bin).expanduser().parent)
    if binary_dir and binary_dir not in ("", "."):
        env["PATH"] = binary_dir + os.pathsep + os.environ.get("PATH", "")

    try:
        return _execute(
            settings, prompt, thread_id, command, env, cancel, progress,
            output_path=output_path, lease_fd=lease_fd,
        )
    finally:
        try:
            output_path.unlink()
        except OSError:
            pass


def _execute(
    settings: CodexSettings,
    prompt: str,
    thread_id: str | None,
    command: list[str],
    extra_env: dict[str, str],
    cancel: threading.Event | None,
    progress: Callable[[str], None] | None,
    *,
    lease: str | None = None,
    output_path: Path | None = None,
    lease_fd: int | None = None,
) -> CodexRunResult:
    started = time.monotonic()
    try:
        process = subprocess.Popen(
            command,
            cwd=None if lease else str(settings.workdir),
            pass_fds=() if lease_fd is None else (lease_fd,),
            env={**os.environ, **extra_env},
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            start_new_session=True,
        )
    except OSError as exc:
        elapsed = int((time.monotonic() - started) * 1000)
        return CodexRunResult(
            exit_code=127,
            thread_id=None,
            final_message="",
            stderr=str(exc),
            timed_out=False,
            duration_ms=elapsed,
            error=f"无法启动 {'SSH' if lease else 'Codex'}：{exc}",
        )

    stderr = ""
    parsed = (None, "", [])

    def send_prompt():
        try:
            with process.stdin as pipe:
                pipe.write(prompt)
        except BrokenPipeError:
            pass

    def read_stdout():
        nonlocal parsed
        with process.stdout as pipe:
            parsed = _parse_events(pipe, progress)

    def read_stderr():
        nonlocal stderr
        with process.stderr as pipe:
            while chunk := pipe.read(8192):
                stderr = (stderr + chunk)[-4000:]

    # A large prompt can block on stdin even before SSH connects.
    workers = [threading.Thread(target=fn, daemon=True) for fn in (read_stdout, read_stderr, send_prompt)]
    for worker in workers:
        worker.start()
    timed_out = cancelled = False
    while True:
        cancelled = cancel is not None and cancel.is_set()
        timeout = settings.timeout_seconds
        timed_out = not cancelled and timeout is not None and time.monotonic() - started >= timeout
        if cancelled or timed_out:
            _kill_process_group(process.pid)
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    pass
            for worker in workers:
                worker.join(timeout=1)
            break
        active = next((w for w in workers if w.is_alive()), None)
        if active is not None:
            active.join(timeout=0.05)
        elif process.poll() is not None:
            break
        else:
            time.sleep(0.05)
    exit_code = process.returncode if process.returncode is not None else -1
    cleanup_failed = False
    if lease and (cancelled or timed_out or exit_code != 0):
        cleanup_failed = not cleanup_remote(settings, lease)

    elapsed = int((time.monotonic() - started) * 1000)
    thread, stream_message, stream_errors = parsed
    final_message = ""
    if output_path:
        try:
            final_message = output_path.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            pass
    final_message = final_message or stream_message.strip()
    error = "Codex 已取消" if cancelled else _result_error(
        timed_out=timed_out,
        exit_code=exit_code,
        final_message=final_message,
        stderr=stderr,
        stream_errors=stream_errors,
        timeout_seconds=settings.timeout_seconds,
    )
    return CodexRunResult(
        exit_code=exit_code,
        thread_id=thread or thread_id,
        final_message=final_message,
        stderr=stderr[-4000:],
        timed_out=timed_out,
        duration_ms=elapsed,
        error=error,
        cleanup_failed=cleanup_failed,
    )


def cleanup_remote(settings: CodexSettings, run_id: str) -> bool:
    """Confirm absence or remove only the container belonging to this lease."""
    if not settings.remote_enabled or not isinstance(run_id, str) or not LEASE_TOKEN.fullmatch(run_id):
        return False
    name = remote_container_name(run_id)
    # A failed inspect is not evidence of absence. Pin removal to the full ID
    # so a replacement with the same name cannot be deleted after inspection.
    template = '{{index .Config.Labels "' + LEASE_LABEL + '"}}'
    shell = f"""
id=$(docker ps -aq --no-trunc --filter 'name=^/{name}$') || exit 1
if [ -n "$id" ]; then
    label=$(docker inspect --type container --format '{template}' "$id") || exit 1
    [ "$label" = '{run_id}' ] || exit 1
    docker rm -f "$id" >/dev/null || exit 1
fi
printf '%s\\n' codex-clean
"""
    try:
        command, extra_env = build_ssh_command(settings, shell)
        result = subprocess.run(
            command,
            env={**os.environ, **extra_env},
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=15,
            start_new_session=True,
            check=False,
        )
        return result.returncode == 0 and result.stdout.strip() == b"codex-clean"
    except (OSError, ValueError, subprocess.SubprocessError):
        return False


def _result_error(
    *,
    timed_out: bool,
    exit_code: int,
    final_message: str,
    stderr: str,
    stream_errors: list[str],
    timeout_seconds: float | None,
) -> str | None:
    if timed_out:
        return f"Codex 执行超时（{timeout_seconds:g}s）" if timeout_seconds else "Codex 执行超时"
    if exit_code != 0:
        detail = stderr.strip() or "\n".join(stream_errors).strip()
        return detail[-2000:] or f"Codex 退出码 {exit_code}"
    if not final_message:
        detail = "\n".join(stream_errors).strip()
        return detail[-2000:] or "Codex 未返回最终消息"
    return None


def _parse_json_lines(stdout: str) -> tuple[str | None, str, list[str]]:
    return _parse_events(stdout.splitlines(), None)


_EVENTS = {
    "thread.started": "会话已启动",
    "turn.started": "开始处理",
    "turn.completed": "处理完成",
    "turn.failed": "处理失败",
    "error": "执行出错",
}
_ITEMS = {
    "command_execution": "执行命令",
    "file_change": "修改文件",
    "mcp_tool_call": "调用工具",
    "web_search": "搜索网页",
    "reasoning": "分析任务",
    "agent_message": "生成回复",
}


def _parse_events(
    lines: Iterable[str], progress: Callable[[str], None] | None,
) -> tuple[str | None, str, list[str]]:
    thread_id: str | None = None
    final_message = ""
    errors: list[str] = []
    for line in lines:
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            payload = json.loads(line)
        except (ValueError, RecursionError):
            continue
        event_type = payload.get("type")
        item = payload.get("item")
        if not isinstance(item, dict):
            item = {}
        item_type = item.get("type")
        summary = _EVENTS.get(event_type) if isinstance(event_type, str) else None
        if event_type in ("item.started", "item.completed") and isinstance(item_type, str):
            action = _ITEMS.get(item_type)
            if action:
                summary = action + ("中" if event_type == "item.started" else "结束")
        if summary and progress is not None:
            try:
                progress(summary)
            except Exception:
                pass  # A notification failure must not stop draining stdout.
        if event_type == "thread.started":
            candidate = payload.get("thread_id")
            if isinstance(candidate, str) and candidate.strip():
                thread_id = candidate.strip()
        if event_type in ("turn.failed", "error"):
            message = payload.get("error") or payload.get("message")
            if isinstance(message, dict):
                message = message.get("message")
            if isinstance(message, str) and message.strip():
                errors.append(message.strip())
        if item_type == "agent_message":
            text = item.get("text")
            if isinstance(text, str) and text.strip():
                final_message = text
        elif item_type == "error":
            message = item.get("message")
            if isinstance(message, str) and message.strip():
                errors.append(message.strip())
    return thread_id, final_message, errors


def _kill_process_group(pid: int) -> None:
    try:
        if hasattr(os, "killpg"):
            os.killpg(pid, signal.SIGKILL)
        else:
            os.kill(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass
