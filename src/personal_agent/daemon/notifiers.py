from __future__ import annotations

import asyncio
import os
import sys
from dataclasses import dataclass
from typing import Any, Protocol

import httpx

from ..permissions import redact_audit_text
from ..web_tools import (
    USER_AGENT,
    DnsResolver,
    _PinnedAsyncHTTPTransport,
    _PinnedDnsBackend,
    validate_public_url,
)
from .models import (
    NOTIFICATION_LEVEL_ORDER,
    NotificationLevel,
    NotificationRecord,
    WebhookTargetConfig,
)


@dataclass(frozen=True, slots=True)
class DeliveryResult:
    channel: str
    ok: bool
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {"channel": self.channel, "ok": self.ok, "detail": self.detail}


class Notifier(Protocol):
    name: str

    async def send(self, notification: NotificationRecord) -> DeliveryResult: ...


def _format_webhook_request(
    target: WebhookTargetConfig,
    notification: NotificationRecord,
) -> tuple[dict[str, Any] | None, bytes | None, dict[str, str]]:
    """Build (json_body, raw_bytes, extra_headers) tailored to the configured webhook kind."""
    prefix = f"[{notification.level.value.upper()}] {notification.title}"
    lines = [prefix]
    if notification.body:
        lines.append(notification.body[:1500])
    meta: list[str] = []
    if notification.approval_id:
        meta.append(f"approval={notification.approval_id}")
    if notification.session_id:
        meta.append(f"session={notification.session_id}")
    if notification.artifact_ids:
        meta.append(f"artifacts={','.join(notification.artifact_ids[:4])}")
    if meta:
        lines.append(" · ".join(meta))
    text_msg = "\n".join(lines)

    if target.kind == "feishu":
        return {"msg_type": "text", "content": {"text": text_msg}}, None, {}
    if target.kind == "wecom":
        return {"msgtype": "text", "text": {"content": text_msg}}, None, {}
    if target.kind == "bark":
        return (
            {
                "title": notification.title[:120],
                "body": (notification.body or notification.title)[:1500],
                "group": "personal-agent",
            },
            None,
            {},
        )
    if target.kind == "ntfy":
        prio = "5" if notification.level == NotificationLevel.URGENT else (
            "4" if notification.level == NotificationLevel.APPROVAL else "3"
        )
        return (
            None,
            text_msg.encode("utf-8"),
            {"Title": notification.title[:120], "Priority": prio},
        )
    if target.kind == "telegram":
        return (
            {
                "chat_id": target.telegram_chat_id,
                "text": text_msg[:4000],
                "disable_web_page_preview": True,
            },
            None,
            {},
        )
    return (
        {
            "id": notification.id,
            "level": notification.level.value,
            "title": notification.title,
            "body": notification.body,
            "event_id": notification.event_id,
            "approval_id": notification.approval_id,
            "session_id": notification.session_id,
            "artifact_ids": list(notification.artifact_ids),
            "created_at": notification.created_at,
        },
        None,
        {},
    )


class WebhookNotifier:
    """SSRF-protected outbound webhook notifier (generic / Feishu / WeCom / Bark / ntfy / Telegram)."""

    def __init__(
        self,
        target: WebhookTargetConfig,
        *,
        dns_resolver: DnsResolver | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.target = target
        self.name = f"webhook:{target.name}"
        self._dns_resolver = dns_resolver
        self._transport = transport

    async def send(self, notification: NotificationRecord) -> DeliveryResult:
        if NOTIFICATION_LEVEL_ORDER[notification.level] < NOTIFICATION_LEVEL_ORDER[self.target.min_level]:
            return DeliveryResult(
                channel=self.name,
                ok=True,
                detail=f"skipped (level={notification.level.value} < min_level={self.target.min_level.value})",
            )
        try:
            validated = await validate_public_url(self.target.url, dns_resolver=self._dns_resolver)
        except Exception as exc:
            return DeliveryResult(
                channel=self.name,
                ok=False,
                detail=redact_audit_text(f"{type(exc).__name__}: {exc}")[:300],
            )

        json_body, raw_bytes, extra_headers = _format_webhook_request(self.target, notification)
        headers = {"User-Agent": USER_AGENT, **extra_headers}
        transport = self._transport
        if transport is None:
            backend = _PinnedDnsBackend()
            backend.set_pin(validated.host, validated.port, validated.ips)
            transport = _PinnedAsyncHTTPTransport(backend)
        try:
            async with httpx.AsyncClient(
                transport=transport,
                timeout=self.target.timeout_seconds,
                follow_redirects=False,
                trust_env=False,
            ) as client:
                if json_body is not None:
                    resp = await client.post(validated.url, json=json_body, headers=headers)
                else:
                    resp = await client.post(validated.url, content=raw_bytes or b"", headers=headers)
            ok = 200 <= resp.status_code < 300
            detail = f"HTTP {resp.status_code}"
            if not ok:
                body_preview = redact_audit_text(resp.text.strip())[:160]
                if body_preview:
                    detail = f"{detail}: {body_preview}"
            return DeliveryResult(channel=self.name, ok=ok, detail=detail)
        except Exception as exc:
            return DeliveryResult(
                channel=self.name,
                ok=False,
                detail=redact_audit_text(f"{type(exc).__name__}: {exc}")[:300],
            )


class WindowsToastNotifier:
    """Zero-dependency best-effort Windows desktop toast notification (passes content via env vars, never shell interpolation)."""

    name = "desktop:windows-toast"

    def __init__(self, *, min_level: NotificationLevel = NotificationLevel.INFO) -> None:
        self.min_level = min_level

    async def send(self, notification: NotificationRecord) -> DeliveryResult:
        if NOTIFICATION_LEVEL_ORDER[notification.level] < NOTIFICATION_LEVEL_ORDER[self.min_level]:
            return DeliveryResult(channel=self.name, ok=True, detail="skipped")
        if sys.platform != "win32":
            return DeliveryResult(channel=self.name, ok=False, detail="unsupported platform")
        ps_script = (
            "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null;"
            "[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] | Out-Null;"
            "$t = [System.Security.SecurityElement]::Escape($env:PA_TOAST_TITLE);"
            "$b = [System.Security.SecurityElement]::Escape($env:PA_TOAST_BODY);"
            "$xml = New-Object Windows.Data.Xml.Dom.XmlDocument;"
            "$xml.LoadXml(\"<toast><visual><binding template='ToastGeneric'><text>$t</text><text>$b</text></binding></visual></toast>\");"
            "$toast = [Windows.UI.Notifications.ToastNotification]::new($xml);"
            "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('PersonalAgent').Show($toast);"
        )
        from ..tools import scrub_subprocess_env

        env = scrub_subprocess_env()
        env["PA_TOAST_TITLE"] = f"Personal Agent · {notification.title}"[:120]
        env["PA_TOAST_BODY"] = (notification.body or notification.title)[:240]
        proc: asyncio.subprocess.Process | None = None
        try:
            proc = await asyncio.create_subprocess_exec(
                "powershell",
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                ps_script,
                env=env,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
            )
            _, stderr = await asyncio.wait_for(proc.communicate(), timeout=5.0)
            if proc.returncode == 0:
                return DeliveryResult(channel=self.name, ok=True, detail="shown")
            err = stderr.decode("utf-8", errors="replace").strip()[:160]
            return DeliveryResult(channel=self.name, ok=False, detail=err or f"exit={proc.returncode}")
        except (TimeoutError, asyncio.CancelledError) as exc:
            if proc is not None and proc.returncode is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                try:
                    await asyncio.wait_for(proc.wait(), timeout=2.0)
                except Exception:
                    pass
            if isinstance(exc, asyncio.CancelledError):
                raise
            return DeliveryResult(channel=self.name, ok=False, detail="TimeoutError: toast timed out")
        except Exception as exc:
            return DeliveryResult(channel=self.name, ok=False, detail=f"{type(exc).__name__}: {exc}"[:160])


def build_notifiers_from_config(
    *,
    desktop_toast: bool = False,
    webhooks: tuple[WebhookTargetConfig, ...] = (),
    dns_resolver: DnsResolver | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> list[Notifier]:
    items: list[Notifier] = []
    if desktop_toast:
        items.append(WindowsToastNotifier())
    for wh in webhooks:
        items.append(WebhookNotifier(wh, dns_resolver=dns_resolver, transport=transport))
    return items
