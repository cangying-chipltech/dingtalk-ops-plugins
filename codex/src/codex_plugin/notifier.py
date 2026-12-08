from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from .config import CodexSettings


class NotifyError(RuntimeError):
    pass


def notify_job(settings: CodexSettings, job: dict[str, Any]) -> str | None:
    if not settings.notify:
        return None
    if not settings.webhook_url:
        return "DINGTALK_WEBHOOK_URL or CODEX_WEBHOOK_URL is not configured"
    title, text = format_job_markdown(settings, job)
    try:
        _send_markdown(settings, title, text)
    except NotifyError as exc:
        return str(exc)
    return None


def format_job_markdown(
    settings: CodexSettings,
    job: dict[str, Any],
) -> tuple[str, str]:
    status = str(job.get("status") or "unknown")
    ok = status == "done"
    icon = "✅" if ok else "❌"
    label = "完成" if ok else "失败"
    job_id = str(job.get("id") or "-")
    thread_id = str(job.get("thread_id") or "-")
    duration = _duration_text(int(job.get("duration_ms") or 0))
    prompt = _inline(str(job.get("prompt") or ""), 300)
    body = str(job.get("final_message") or "").strip()
    error = str(job.get("error") or "").strip()
    if not body and error:
        body = error
    if not body:
        body = "(no output)"
    body = _truncate(body, settings.max_output_chars)
    lines = [
        f"### {icon} Codex 任务{label}",
        "",
        f"- 任务：`{job_id}`",
        f"- 状态：**{status}**",
        f"- 会话：`{thread_id}`",
        f"- 耗时：**{duration}**",
        f"- 请求：{prompt or '-'}",
        "",
        "#### 结果",
        "",
        "```text",
        body.replace("```", "'''"),
        "```",
        "",
        f"查询结果：`codex result {job_id}`",
    ]
    if error and body != error:
        lines.extend(["", "#### 错误", "", _truncate(error, 3000)])
    return f"{icon} Codex 任务{label}：{job_id}", "\n".join(lines)


def _send_markdown(settings: CodexSettings, title: str, text: str) -> None:
    rendered_title, rendered_text = _apply_keyword(
        settings.webhook_keyword,
        title,
        text,
    )
    payload = {
        "msgtype": "markdown",
        "markdown": {"title": rendered_title, "text": rendered_text},
    }
    url = _signed_url(settings.webhook_url, settings.webhook_secret)
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={"Content-Type": "application/json; charset=utf-8"},
    )
    try:
        with urllib.request.urlopen(
            request,
            timeout=settings.webhook_timeout_seconds,
        ) as response:
            response_body = response.read(65536).decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        detail = exc.read(4096).decode("utf-8", errors="replace")
        raise NotifyError(f"DingTalk webhook HTTP {exc.code}: {detail}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise NotifyError(f"DingTalk webhook request failed: {exc}") from exc
    try:
        result = json.loads(response_body)
    except json.JSONDecodeError as exc:
        raise NotifyError(
            f"DingTalk webhook returned invalid JSON: {response_body!r}"
        ) from exc
    if int(result.get("errcode", -1)) != 0:
        raise NotifyError(
            "DingTalk webhook rejected the message: "
            f"errcode={result.get('errcode')} errmsg={result.get('errmsg', '')}"
        )


def _apply_keyword(keyword: str, title: str, text: str) -> tuple[str, str]:
    if not keyword:
        return title, text
    if keyword.lower() in f"{title}\n{text}".lower():
        return title, text
    return f"{title} [{keyword}]", f"{text}\n\n{keyword}"


def _signed_url(url: str, secret: str, timestamp_ms: int | None = None) -> str:
    if not secret:
        return url
    timestamp = str(timestamp_ms if timestamp_ms is not None else int(time.time() * 1000))
    string_to_sign = f"{timestamp}\n{secret}".encode("utf-8")
    digest = hmac.new(secret.encode("utf-8"), string_to_sign, hashlib.sha256).digest()
    signature = base64.b64encode(digest).decode("utf-8")
    parsed = urllib.parse.urlsplit(url)
    query = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
    query.extend([("timestamp", timestamp), ("sign", signature)])
    return urllib.parse.urlunsplit(
        (parsed.scheme, parsed.netloc, parsed.path, urllib.parse.urlencode(query), parsed.fragment)
    )


def _inline(text: str, limit: int) -> str:
    value = " ".join(text.split())
    if len(value) > limit:
        value = value[: limit - 3] + "..."
    return value.replace("`", "'")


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


def _truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 20)] + "\n... [truncated]"
