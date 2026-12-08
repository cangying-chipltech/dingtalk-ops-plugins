from __future__ import annotations

import json
import os
import re
import shlex
import signal
import subprocess
import tempfile
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

from .config import CodexSettings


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
) -> str:
    compose_args = [
        "docker",
        "compose",
        "run",
        "--rm",
        "--name",
        container_name,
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
) -> CodexRunResult:
    if settings.remote_enabled:
        return _run_remote(settings, prompt, thread_id, run_id=run_id)
    return _run_local(settings, prompt, thread_id)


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
    env = os.environ.copy()
    binary_dir = str(Path(settings.codex_bin).expanduser().parent)
    if binary_dir and binary_dir not in ("", "."):
        env["PATH"] = binary_dir + os.pathsep + env.get("PATH", "")

    started = time.monotonic()
    timed_out = False
    stdout = ""
    stderr = ""
    try:
        try:
            process = subprocess.Popen(
                command,
                cwd=str(settings.workdir),
                env=env,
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
                error=f"无法启动 Codex：{exc}",
            )

        try:
            stdout, stderr = process.communicate(
                input=prompt,
                timeout=settings.timeout_seconds,
            )
        except subprocess.TimeoutExpired:
            timed_out = True
            _kill_process_group(process.pid)
            try:
                stdout, stderr = process.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                try:
                    stdout, stderr = process.communicate(timeout=5)
                except subprocess.TimeoutExpired:
                    stdout, stderr = "", ""
        exit_code = process.returncode if process.returncode is not None else -1
    finally:
        last_message = _read_and_remove(output_path)

    elapsed = int((time.monotonic() - started) * 1000)
    thread, stream_message, stream_errors = _parse_json_lines(stdout)
    final_message = last_message.strip() or stream_message.strip()
    error = _result_error(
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
    )


def _run_remote(
    settings: CodexSettings,
    prompt: str,
    thread_id: str | None,
    *,
    run_id: str | None,
) -> CodexRunResult:
    if not settings.ssh_host:
        raise ValueError("remote execution requires CODEX_SSH_HOST")
    settings.ssh_known_hosts.parent.mkdir(parents=True, exist_ok=True)
    container_name = remote_container_name(run_id)
    remote_command = build_remote_shell(settings, thread_id, container_name)
    command, extra_env = build_ssh_command(settings, remote_command)
    env = os.environ.copy()
    env.update(extra_env)

    started = time.monotonic()
    timed_out = False
    stdout = ""
    stderr = ""
    try:
        process = subprocess.Popen(
            command,
            env=env,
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
            error=f"无法启动 SSH：{exc}",
        )

    try:
        stdout, stderr = process.communicate(
            input=prompt,
            timeout=settings.timeout_seconds,
        )
    except subprocess.TimeoutExpired:
        timed_out = True
        _kill_process_group(process.pid)
        try:
            stdout, stderr = process.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            try:
                stdout, stderr = process.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                stdout, stderr = "", ""
        _cleanup_remote_container(settings, container_name)
    exit_code = process.returncode if process.returncode is not None else -1

    elapsed = int((time.monotonic() - started) * 1000)
    thread, stream_message, stream_errors = _parse_json_lines(stdout)
    final_message = stream_message.strip()
    error = _result_error(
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
    )


def _cleanup_remote_container(settings: CodexSettings, container_name: str) -> None:
    try:
        command, extra_env = build_ssh_command(
            settings,
            f"docker rm -f {shlex.quote(container_name)} >/dev/null 2>&1 || true",
        )
        env = os.environ.copy()
        env.update(extra_env)
        subprocess.run(
            command,
            env=env,
            input="",
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=15,
            start_new_session=True,
            check=False,
        )
    except Exception:
        pass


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
    thread_id: str | None = None
    final_message = ""
    errors: list[str] = []
    for line in stdout.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            payload = json.loads(line)
        except json.JSONDecodeError:
            continue
        event_type = payload.get("type")
        if event_type == "thread.started":
            candidate = payload.get("thread_id")
            if isinstance(candidate, str) and candidate.strip():
                thread_id = candidate.strip()
        if event_type == "turn.failed":
            message = payload.get("error") or payload.get("message")
            if isinstance(message, str) and message.strip():
                errors.append(message.strip())
        item = payload.get("item")
        if not isinstance(item, dict):
            continue
        item_type = item.get("type")
        if item_type == "agent_message":
            text = item.get("text")
            if isinstance(text, str) and text.strip():
                final_message = text
        elif item_type == "error":
            message = item.get("message")
            if isinstance(message, str) and message.strip():
                errors.append(message.strip())
    return thread_id, final_message, errors


def _read_and_remove(path: Path) -> str:
    try:
        content = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        content = ""
    try:
        path.unlink()
    except OSError:
        pass
    return content


def _kill_process_group(pid: int) -> None:
    try:
        if hasattr(os, "killpg"):
            os.killpg(pid, signal.SIGKILL)
        else:
            os.kill(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass
