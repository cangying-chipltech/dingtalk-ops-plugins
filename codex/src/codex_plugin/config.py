from __future__ import annotations

import json
import os
import shlex
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any


PLUGIN_ROOT = Path(__file__).resolve().parents[2]
PROJECT_ROOT = Path(__file__).resolve().parents[4]
ALLOWED_SANDBOXES = {"read-only", "workspace-write", "danger-full-access"}
CONVERSATION_ENV_NAMES = (
    "CODEX_CONVERSATION_KEY",
    "DWS_SESSION_ID",
    "DWS_CONVERSATION_ID",
    "DWS_OPEN_CONVERSATION_ID",
    "DWS_CHAT_ID",
    "DWS_GROUP_ID",
)


class CodexConfigError(ValueError):
    pass


@dataclass(frozen=True)
class CodexSettings:
    codex_bin: str
    workdir: Path
    sandbox: str
    approval_policy: str
    model: str | None
    profile: str | None
    extra_args: tuple[str, ...]
    skip_git_check: bool
    timeout_seconds: float | None
    max_output_chars: int
    max_prompt_chars: int
    notify: bool
    state_file: Path
    job_dir: Path
    log_dir: Path
    last_result_file: Path
    reclaim_seconds: float
    job_retention_days: float
    worker_interval_seconds: float
    conversation_key: str
    webhook_url: str
    webhook_secret: str
    webhook_keyword: str
    webhook_timeout_seconds: float
    ssh_host: str | None
    ssh_user: str
    ssh_port: int
    ssh_password: str | None
    ssh_password_file: Path | None
    ssh_strict_host_key: str
    ssh_connect_timeout: float
    ssh_known_hosts: Path
    remote_project_dir: str
    remote_compose_service: str
    remote_workdir: str

    @property
    def remote_enabled(self) -> bool:
        return bool(self.ssh_host)

    @property
    def target(self) -> str:
        if self.remote_enabled:
            return f"{self.ssh_user}@{self.ssh_host}:{self.remote_workdir}"
        return str(self.workdir)


def _data_dir() -> Path:
    configured = os.getenv("DATA_DIR")
    if configured:
        return Path(configured).expanduser().resolve()
    container_dir = Path("/app/data")
    if container_dir.is_dir():
        return container_dir
    return PROJECT_ROOT / "data"


def _env_float(name: str, default: float, *, minimum: float = 0.0) -> float:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = float(raw)
    except ValueError as exc:
        raise CodexConfigError(f"{name} must be a number") from exc
    if value < minimum:
        raise CodexConfigError(f"{name} must be >= {minimum:g}")
    return value


def _env_int(name: str, default: int, *, minimum: int = 0) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise CodexConfigError(f"{name} must be an integer") from exc
    if value < minimum:
        raise CodexConfigError(f"{name} must be >= {minimum}")
    return value


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    value = raw.strip().lower()
    if value in {"1", "true", "yes", "on"}:
        return True
    if value in {"0", "false", "no", "off"}:
        return False
    raise CodexConfigError(f"{name} must be a boolean")


def _conversation_key() -> str:
    for name in CONVERSATION_ENV_NAMES:
        value = os.getenv(name, "").strip()
        if value:
            return value[:256]
    return "default"


def load_settings() -> CodexSettings:
    data_dir = _data_dir()
    base_dir = data_dir / "codex-bridge"
    raw_sandbox = (os.getenv("CODEX_SANDBOX") or "workspace-write").strip().lower()
    if raw_sandbox not in ALLOWED_SANDBOXES:
        raise CodexConfigError(
            "CODEX_SANDBOX must be one of: " + ", ".join(sorted(ALLOWED_SANDBOXES))
        )
    extra_raw = os.getenv("CODEX_EXTRA_ARGS", "").strip()
    try:
        extra_args = tuple(shlex.split(extra_raw)) if extra_raw else ()
    except ValueError as exc:
        raise CodexConfigError(f"CODEX_EXTRA_ARGS cannot be parsed: {exc}") from exc

    timeout_seconds = _env_float("CODEX_TIMEOUT_SECONDS", 1800.0)
    workdir_raw = os.getenv("CODEX_WORKDIR", "").strip()
    workdir = Path(workdir_raw).expanduser() if workdir_raw else base_dir / "workspace"

    ssh_host = (os.getenv("CODEX_SSH_HOST") or "").strip() or None
    ssh_user = (os.getenv("CODEX_SSH_USER") or "").strip()
    ssh_password = (os.getenv("CODEX_SSH_PASSWORD") or "").strip() or None
    password_file_raw = (os.getenv("CODEX_SSH_PASSWORD_FILE") or "").strip()
    ssh_password_file = Path(password_file_raw).expanduser() if password_file_raw else None
    ssh_strict_host_key = (
        os.getenv("CODEX_SSH_STRICT_HOST_KEY") or "accept-new"
    ).strip().lower()
    if ssh_strict_host_key not in {"yes", "no", "accept-new"}:
        raise CodexConfigError(
            "CODEX_SSH_STRICT_HOST_KEY must be one of: yes, no, accept-new"
        )
    remote_project_dir = (os.getenv("CODEX_REMOTE_PROJECT_DIR") or "").strip()
    if ssh_host and not ssh_user:
        raise CodexConfigError("CODEX_SSH_USER is required when CODEX_SSH_HOST is set")
    if ssh_host and not remote_project_dir:
        raise CodexConfigError(
            "CODEX_REMOTE_PROJECT_DIR is required when CODEX_SSH_HOST is set"
        )
    if ssh_password and ssh_password_file:
        raise CodexConfigError(
            "CODEX_SSH_PASSWORD and CODEX_SSH_PASSWORD_FILE cannot both be set"
        )

    return CodexSettings(
        codex_bin=os.getenv("CODEX_BIN", "codex").strip() or "codex",
        workdir=workdir,
        sandbox=raw_sandbox,
        approval_policy=(os.getenv("CODEX_APPROVAL_POLICY") or "never").strip() or "never",
        model=(os.getenv("CODEX_MODEL") or "").strip() or None,
        profile=(os.getenv("CODEX_PROFILE") or "").strip() or None,
        extra_args=extra_args,
        skip_git_check=_env_bool("CODEX_SKIP_GIT_CHECK", True),
        timeout_seconds=timeout_seconds if timeout_seconds > 0 else None,
        max_output_chars=_env_int("CODEX_MAX_OUTPUT_CHARS", 12000, minimum=256),
        max_prompt_chars=_env_int("CODEX_MAX_PROMPT_CHARS", 200000, minimum=1),
        notify=_env_bool("CODEX_NOTIFY", True),
        state_file=Path(
            os.getenv("CODEX_STATE_FILE", str(base_dir / "state.json"))
        ).expanduser(),
        job_dir=Path(os.getenv("CODEX_JOB_DIR", str(base_dir / "jobs"))).expanduser(),
        log_dir=Path(os.getenv("CODEX_LOG_DIR", str(base_dir / "logs"))).expanduser(),
        last_result_file=Path(
            os.getenv("CODEX_LAST_RESULT_FILE", str(base_dir / "last-result.md"))
        ).expanduser(),
        reclaim_seconds=_env_float("CODEX_RECLAIM_SECONDS", 120.0, minimum=30.0),
        job_retention_days=_env_float("CODEX_JOB_RETENTION_DAYS", 14.0, minimum=1.0),
        worker_interval_seconds=_env_float(
            "CODEX_WORKER_INTERVAL_SECONDS", 30.0, minimum=5.0
        ),
        conversation_key=_conversation_key(),
        webhook_url=(
            os.getenv("CODEX_WEBHOOK_URL") or os.getenv("DINGTALK_WEBHOOK_URL") or ""
        ).strip(),
        webhook_secret=(
            os.getenv("CODEX_WEBHOOK_SECRET")
            or os.getenv("DINGTALK_WEBHOOK_SECRET")
            or ""
        ).strip(),
        webhook_keyword=(
            os.getenv("CODEX_WEBHOOK_KEYWORD")
            or os.getenv("DINGTALK_WEBHOOK_KEYWORD")
            or ""
        ).strip(),
        webhook_timeout_seconds=_env_float(
            "CODEX_WEBHOOK_TIMEOUT_SECONDS", 10.0, minimum=1.0
        ),
        ssh_host=ssh_host,
        ssh_user=ssh_user,
        ssh_port=_env_int("CODEX_SSH_PORT", 22, minimum=1),
        ssh_password=ssh_password,
        ssh_password_file=ssh_password_file,
        ssh_strict_host_key=ssh_strict_host_key,
        ssh_connect_timeout=_env_float(
            "CODEX_SSH_CONNECT_TIMEOUT", 10.0, minimum=1.0
        ),
        ssh_known_hosts=Path(
            os.getenv("CODEX_SSH_KNOWN_HOSTS", str(data_dir / "known_hosts"))
        ).expanduser(),
        remote_project_dir=remote_project_dir,
        remote_compose_service=(
            os.getenv("CODEX_REMOTE_COMPOSE_SERVICE") or "codex"
        ).strip()
        or "codex",
        remote_workdir=(os.getenv("CODEX_REMOTE_WORKDIR") or "/workspace").strip()
        or "/workspace",
    )


def ensure_directories(settings: CodexSettings) -> None:
    settings.job_dir.mkdir(parents=True, exist_ok=True)
    settings.log_dir.mkdir(parents=True, exist_ok=True)
    settings.state_file.parent.mkdir(parents=True, exist_ok=True)
    settings.last_result_file.parent.mkdir(parents=True, exist_ok=True)
    if not settings.remote_enabled:
        settings.workdir.mkdir(parents=True, exist_ok=True)


def write_json_atomic(path: Path, payload: Any, *, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
    try:
        with temporary.open("w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary, mode)
        os.replace(temporary, path)
    finally:
        if temporary.exists():
            temporary.unlink()


def read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def load_thread_state(path: Path) -> dict[str, Any]:
    payload = read_json(path)
    if not isinstance(payload, dict):
        return {"conversations": {}}
    conversations = payload.get("conversations")
    if not isinstance(conversations, dict):
        conversations = {}
    return {"conversations": conversations}


def get_thread_id(settings: CodexSettings, conversation_key: str) -> str | None:
    state = load_thread_state(settings.state_file)
    entry = state["conversations"].get(conversation_key)
    if not isinstance(entry, dict):
        return None
    thread_id = entry.get("thread_id")
    return thread_id if isinstance(thread_id, str) and thread_id.strip() else None


def clear_thread_id(settings: CodexSettings, conversation_key: str) -> bool:
    state = load_thread_state(settings.state_file)
    if conversation_key not in state["conversations"]:
        return False
    del state["conversations"][conversation_key]
    write_json_atomic(settings.state_file, state)
    return True


def set_thread_id(settings: CodexSettings, conversation_key: str, thread_id: str) -> None:
    state = load_thread_state(settings.state_file)
    state["conversations"][conversation_key] = {
        "thread_id": thread_id,
        "updated_at": _now_iso(),
    }
    write_json_atomic(settings.state_file, state)


def _now_iso() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat(timespec="seconds")
