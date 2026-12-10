from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from pi_python import AssistantMessage, ScriptedProvider, ToolCall

from personal_agent.daemon import DaemonConfig, DeliveryResult, EventRouter
from personal_agent.mail import ImapSmtpMailAdapter, MailAccountConfig, MailConfig
from personal_agent.server import (
    IllegalPublishTransitionError,
    PublishStatus,
    ServerConfig,
    WebhookDeliveryStore,
    WebhookSourceConfig,
    assert_publish_transition,
    create_server_app,
    sign_webhook_payload,
    validate_loopback_host,
)


def _parse_sse_events(raw_text: str) -> list[tuple[str, dict[str, Any]]]:
    events: list[tuple[str, dict[str, Any]]] = []
    cur_event = "message"
    data_lines: list[str] = []
    for line in raw_text.splitlines():
        if not line:
            if data_lines:
                events.append((cur_event, json.loads("\n".join(data_lines))))
                cur_event = "message"
                data_lines = []
            continue
        if line.startswith(":"):
            continue
        if line.startswith("event:"):
            cur_event = line.split(":", 1)[1].strip()
        elif line.startswith("data:"):
            data_lines.append(line.split(":", 1)[1].strip())
    if data_lines:
        events.append((cur_event, json.loads("\n".join(data_lines))))
    return events


def test_loopback_host_validation_and_publish_state_machine(tmp_path: Path) -> None:
    assert validate_loopback_host("127.0.0.1") == "127.0.0.1"
    assert validate_loopback_host("localhost") == "localhost"
    assert validate_loopback_host("::1") == "::1"
    with pytest.raises(ValueError, match="non-loopback"):
        validate_loopback_host("0.0.0.0")
    with pytest.raises(ValueError, match="non-loopback"):
        validate_loopback_host("192.168.1.50")

    # Deterministic publish state machine rejects illegal transitions
    assert_publish_transition(PublishStatus.RECEIVED, PublishStatus.VALIDATED)
    assert_publish_transition(PublishStatus.VALIDATED, PublishStatus.DISPATCHING)
    assert_publish_transition(PublishStatus.DISPATCHING, PublishStatus.DELIVERED)
    with pytest.raises(IllegalPublishTransitionError):
        assert_publish_transition(PublishStatus.DELIVERED, PublishStatus.VALIDATED)
    with pytest.raises(IllegalPublishTransitionError):
        assert_publish_transition(PublishStatus.RECEIVED, PublishStatus.DELIVERED)

    store = WebhookDeliveryStore(tmp_path / "wh.db")
    rec, created = store.create_or_get(
        source="blog",
        delivery_id="d1",
        event_type="content.published",
        title="Post 1",
        body_sha256="abc",
    )
    assert created is True and rec.status == PublishStatus.RECEIVED
    with pytest.raises(IllegalPublishTransitionError):
        store.transition(rec.id, PublishStatus.DELIVERED)


async def test_server_auth_sessions_models_mode_and_global_events(make_runtime: Any) -> None:
    rt = make_runtime(permission_mode="default")
    token = "test-secret-bearer-token-123456"
    app = create_server_app(rt, config=ServerConfig(token=token))
    auth = {"Authorization": f"Bearer {token}"}

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8765") as client:
        # 1. /health is public; /api/* requires valid Bearer token
        assert (await client.get("/health")).json() == {"ok": True}
        assert (await client.get("/api/status")).status_code == 401
        assert (await client.get("/api/status", headers={"Authorization": "Bearer wrong"})).status_code == 401

        # 2. /api/status, /api/models, /api/extensions
        st = await client.get("/api/status", headers=auth)
        assert st.status_code == 200
        assert st.json()["permission_mode"] == "default"

        models_resp = await client.get("/api/models", headers=auth)
        assert models_resp.status_code == 200
        assert "thinking_levels" in models_resp.json()

        ext_resp = await client.get("/api/extensions", headers=auth)
        assert ext_resp.status_code == 200
        assert "browser" in ext_resp.json()

        # 3. Session create, rename, list, messages, resume, and mode switch
        created = await client.post("/api/sessions", headers=auth, json={"title": "M6 Session"})
        assert created.status_code == 201
        sid = created.json()["id"]

        renamed = await client.patch(f"/api/sessions/{sid}", headers=auth, json={"title": "Renamed M6"})
        assert renamed.status_code == 200 and renamed.json()["title"] == "Renamed M6"

        listed = await client.get("/api/sessions?include_empty=true", headers=auth)
        assert any(s["id"] == sid for s in listed.json()["sessions"])

        msgs = await client.get(f"/api/sessions/{sid}/messages?offset=0&limit=10", headers=auth)
        assert msgs.status_code == 200 and msgs.json()["total"] == 0

        resumed = await client.post(f"/api/sessions/{sid}/resume", headers=auth)
        assert resumed.status_code == 200 and resumed.json()["session"]["id"] == sid

        mode_resp = await client.post("/api/mode", headers=auth, json={"mode": "turbo", "persist": True})
        assert mode_resp.status_code == 200 and mode_resp.json()["permission_mode"] == "turbo"
        assert rt.permissions.mode == "turbo"

        # 4. Global /api/events SSE handshake
        ev_resp = await client.get("/api/events?once=1", headers=auth)
        assert ev_resp.status_code == 200
        assert ev_resp.headers["x-accel-buffering"] == "no"
        frames = _parse_sse_events(ev_resp.text)
        assert frames[0][0] == "ready"
        assert "unread_notifications" in frames[0][1]


async def test_server_artifacts_security_and_active_revocation(
    tmp_path: Path,
    make_runtime: Any,
) -> None:
    rt = make_runtime(cwd=tmp_path)
    token = "artifact-token-xyz"
    app = create_server_app(rt, config=ServerConfig(token=token))
    auth = {"Authorization": f"Bearer {token}"}

    # Prepare workspace files (normal + L3 secret) and a screenshot blob + internal undo blob
    (tmp_path / "notes.md").write_text("# Design Notes\nHello M6!", encoding="utf-8")
    (tmp_path / ".env").write_text("SECRET=do-not-attach", encoding="utf-8")
    png_bytes = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
    ss_blob = rt.blobs.put_bytes(png_bytes, namespace="screenshots", suffix=".png")
    undo_blob = rt.blobs.put_bytes(b"internal undo snapshot", namespace="undo", suffix=".txt")

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8765") as client:
        # Reject workspace escape & L3 sensitive file on /api/files/attach
        assert (await client.post("/api/files/attach", headers=auth, json={"path": "../outside.txt"})).status_code == 403
        assert (await client.post("/api/files/attach", headers=auth, json={"path": ".env"})).status_code == 403

        # Reject invalid artifact_id / traversal
        assert (await client.get("/api/artifacts/not-valid-id", headers=auth)).status_code == 400
        # Internal undo namespace MUST NEVER be served via /api/artifacts
        assert (await client.get(f"/api/artifacts/{undo_blob.artifact_id}", headers=auth)).status_code == 404

        # Screenshot in LocalBlobStore is served with safe headers
        ss_resp = await client.get(f"/api/artifacts/{ss_blob.artifact_id}", headers=auth)
        assert ss_resp.status_code == 200
        assert ss_resp.content == png_bytes
        assert ss_resp.headers["content-type"] == "image/png"
        assert ss_resp.headers["x-content-type-options"] == "nosniff"
        assert "sandbox" in ss_resp.headers["content-security-policy"]

        # Attach workspace file -> serve artifact -> revoke -> HTTP 410 Gone!
        att_resp = await client.post("/api/files/attach", headers=auth, json={"path": "notes.md"})
        assert att_resp.status_code == 201
        binding_id = att_resp.json()["id"]
        art_id = att_resp.json()["artifact_id"]

        ok_art = await client.get(f"/api/artifacts/{art_id}", headers=auth)
        assert ok_art.status_code == 200 and b"Hello M6!" in ok_art.content

        rev_resp = await client.post(f"/api/files/{binding_id}/revoke", headers=auth)
        assert rev_resp.status_code == 200 and binding_id in rev_resp.json()["revoked"]

        gone_art = await client.get(f"/api/artifacts/{art_id}", headers=auth)
        assert gone_art.status_code == 410
        assert gone_art.json()["error"]["code"] == "revoked"


async def test_server_chat_sse_stream_with_inline_approval_roundtrip(
    tmp_path: Path,
    make_runtime: Any,
) -> None:
    # Configure a fake mail account so send_email triggers mandatory [Y]/[N] approval with detail_body & session_key=""
    acc = MailAccountConfig(
        id="srv_mail",
        adapter="imap_smtp",
        email_address="bot@mybox.example",
        imap_host="imap.example.com",
        smtp_host="smtp.example.com",
        password="secret",
    )
    sent_log: list[dict[str, Any]] = []

    class _FakeSMTP:
        def send_message(self, msg: Any, *, from_addr: str, to_addrs: list[str]) -> dict[str, Any]:
            sent_log.append({"from": from_addr, "to": list(to_addrs), "subject": msg["Subject"]})
            return {}

        def quit(self) -> None:
            pass

    adapter = ImapSmtpMailAdapter(acc, smtp_factory=lambda _a: _FakeSMTP())
    provider = ScriptedProvider(
        [
            AssistantMessage(
                content=[
                    ToolCall(
                        id="call_send_1",
                        name="send_email",
                        arguments={
                            "to": "alice@example.org",
                            "subject": "Release Published",
                            "body": "Version 1.0 is live!",
                        },
                    )
                ]
            ),
            AssistantMessage.text("Email sent successfully to Alice."),
        ]
    )
    rt = make_runtime(
        cwd=tmp_path,
        provider=provider,
        model="mock",
        permission_mode="turbo",
        mail_config=MailConfig(accounts=(acc,)),
        mail_adapters={"srv_mail": adapter},
    )
    token = "sse-chat-token"
    app = create_server_app(rt, config=ServerConfig(token=token))
    auth = {"Authorization": f"Bearer {token}"}

    received_events: list[tuple[str, dict[str, Any]]] = []
    approval_resolved_via_http = False

    # Run against a real ephemeral 127.0.0.1 Uvicorn socket to verify true live chunked SSE streaming
    import socket
    import uvicorn

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.listen(16)
    uv_config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(uv_config)
    serve_task = asyncio.create_task(server.serve(sockets=[sock]))
    try:
        for _ in range(50):
            if server.started:
                break
            await asyncio.sleep(0.02)
        assert server.started

        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", trust_env=False) as client:
            async with client.stream(
                "POST",
                "/api/chat/stream",
                headers=auth,
                json={"message": "Please email Alice that version 1.0 is live."},
                timeout=15.0,
            ) as resp:
                assert resp.status_code == 200
                assert resp.headers["x-accel-buffering"] == "no"
                cur_event = "message"
                async for line in resp.aiter_lines():
                    if line.startswith("event:"):
                        cur_event = line.split(":", 1)[1].strip()
                    elif line.startswith("data:"):
                        payload = json.loads(line.split(":", 1)[1].strip())
                        received_events.append((cur_event, payload))
                        if cur_event == "approval_required":
                            assert payload["tool_name"] == "send_email"
                            assert payload["allow_session"] is False  # [A] disabled for mail
                            assert "Version 1.0 is live!" in payload["detail_body"]
                            pending = await client.get("/api/approvals", headers=auth)
                            assert len(pending.json()["approvals"]) == 1
                            dec_resp = await client.post(
                                f"/api/approvals/{payload['approval_id']}",
                                headers=auth,
                                json={"decision": "allow_session"},
                            )
                            assert dec_resp.status_code == 200
                            assert dec_resp.json()["decision"] == "allow_once"
                            approval_resolved_via_http = True
    finally:
        server.should_exit = True
        await asyncio.wait_for(serve_task, timeout=5.0)
        sock.close()

    assert approval_resolved_via_http is True
    assert len(sent_log) == 1 and sent_log[0]["subject"] == "Release Published"
    names = [name for name, _ in received_events]
    assert "turn_start" in names
    assert "tool_start" in names
    assert "approval_required" in names
    assert "approval_resolved" in names
    assert "tool_end" in names
    assert "telemetry" in names
    assert "turn_end" in names
    turn_end = dict(received_events)["turn_end"]
    assert turn_end["status"] == "completed"
    assert "Alice" in turn_end["final_text"]


async def test_signed_webhook_hmac_replay_dedupe_and_delivery_receipts(
    tmp_path: Path,
    make_runtime: Any,
) -> None:
    rt = make_runtime(cwd=tmp_path)
    delivered_notifs: list[str] = []

    class _FakeNotifier:
        name = "fake-push"

        async def send(self, notification: Any) -> DeliveryResult:
            delivered_notifs.append(notification.title)
            return DeliveryResult(channel=self.name, ok=True, detail="push-id-99")

    router = EventRouter(
        rt.daemon_store,
        config=DaemonConfig(rate_limit_seconds=0),
        notifiers=[_FakeNotifier()],
    )
    fixed_now = [1_764_500_000.0]
    secret = "whsec_super_secret_key_2026"
    token = "webhook-admin-token"
    app = create_server_app(
        rt,
        config=ServerConfig(
            token=token,
            webhook_sources={
                "cms": WebhookSourceConfig(name="cms", secret=secret, default_event_type="content.published"),
            },
            event_router=router,
            clock=lambda: fixed_now[0],
        ),
    )
    auth = {"Authorization": f"Bearer {token}"}

    payload_bytes = json.dumps(
        {
            "event_type": "content.published",
            "title": "New Blog Post Live: Personal Agent M6",
            "summary": "Published at https://example.com/posts/m6",
            "priority": "urgent",
        }
    ).encode("utf-8")

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8765") as client:
        # 1. Unknown source -> 404
        assert (await client.post("/api/webhooks/unknown", content=payload_bytes)).status_code == 404

        # 2. Missing signature -> 401
        assert (await client.post("/api/webhooks/cms", content=payload_bytes)).status_code == 401

        # 3. Wrong signature -> 401
        ts_ok, _ = sign_webhook_payload(secret, payload_bytes, timestamp=int(fixed_now[0]))
        bad_sig = await client.post(
            "/api/webhooks/cms",
            content=payload_bytes,
            headers={"X-PA-Timestamp": ts_ok, "X-PA-Signature": "sha256=" + ("0" * 64)},
        )
        assert bad_sig.status_code == 401

        # 4. Replay attack (timestamp 10 minutes stale) -> 401
        stale_ts, stale_sig = sign_webhook_payload(secret, payload_bytes, timestamp=int(fixed_now[0] - 600))
        stale_resp = await client.post(
            "/api/webhooks/cms",
            content=payload_bytes,
            headers={"X-PA-Timestamp": stale_ts, "X-PA-Signature": stale_sig},
        )
        assert stale_resp.status_code == 401

        # 5. Valid signed webhook -> 202 Accepted, transitions to DELIVERED with real notifier receipt!
        ts, sig = sign_webhook_payload(secret, payload_bytes, timestamp=int(fixed_now[0]))
        valid_headers = {
            "X-PA-Timestamp": ts,
            "X-PA-Signature": sig,
            "X-PA-Delivery-Id": "pub-2026-001",
        }
        ok_resp = await client.post("/api/webhooks/cms", content=payload_bytes, headers=valid_headers)
        assert ok_resp.status_code == 202
        body = ok_resp.json()
        assert body["idempotent"] is False
        assert body["status"] == "delivered"
        receipt_channels = {r["channel"] for r in body["delivery"]["receipts"]}
        assert {"event_queue", "event_router", "fake-push"}.issubset(receipt_channels)
        assert delivered_notifs == ["New Blog Post Live: Personal Agent M6"]

        # 6. Duplicate redelivery -> 200 OK idempotent duplicate, ZERO duplicate push/event!
        dup_resp = await client.post("/api/webhooks/cms", content=payload_bytes, headers=valid_headers)
        assert dup_resp.status_code == 200
        assert dup_resp.json()["idempotent"] is True
        assert dup_resp.json()["status"] == "duplicate"
        assert len(delivered_notifs) == 1
        assert len(rt.daemon_store.list_events()) == 1

        # 7. Audit endpoint & /api/inbox reflect the delivery and support mark-read
        deliv_list = await client.get("/api/webhooks/deliveries?source=cms", headers=auth)
        assert deliv_list.status_code == 200 and len(deliv_list.json()["deliveries"]) == 1

        inbox = await client.get("/api/inbox?unread_only=true", headers=auth)
        assert inbox.status_code == 200 and len(inbox.json()["notifications"]) == 1
        nid = inbox.json()["notifications"][0]["id"]
        mark = await client.post("/api/inbox/read", headers=auth, json={"notification_id": nid})
        assert mark.status_code == 200 and mark.json()["marked"] == 1
        assert (await client.get("/api/inbox?unread_only=true", headers=auth)).json()["notifications"] == []


async def test_pr32_review_fixes_cross_workspace_revoke_ipv6_url_busy_lock_validation_and_size_cap(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    make_runtime: Any,
    agent_paths: Any,
) -> None:
    from personal_agent.config import ModelProfile
    from personal_agent.server import app as server_app_mod
    from personal_agent.server import format_loopback_url

    # P1 #2: IPv6 loopback URL formatting wraps ::1 in brackets
    assert format_loopback_url("::1", 8765) == "http://[::1]:8765"
    assert format_loopback_url("127.0.0.1", 0) == "http://127.0.0.1:0"

    # P1 #1: Cross-workspace artifact request MUST NOT bypass /revoke via blobs/files/
    ws_a = tmp_path / "ws_a"
    ws_b = tmp_path / "ws_b"
    ws_a.mkdir()
    ws_b.mkdir()
    (ws_a / "secret_design.md").write_text("CONFIDENTIAL_WS_A", encoding="utf-8")

    rt_a = make_runtime(cwd=ws_a, paths=agent_paths)
    rt_b = make_runtime(cwd=ws_b, paths=agent_paths)
    binding = rt_a.attach_file("secret_design.md")
    rt_a.revoke_file(binding.id)

    token = "rev-token-p1"
    app_b = create_server_app(
        rt_b,
        config=ServerConfig(
            token=token,
            webhook_sources={"cms": WebhookSourceConfig(name="cms", secret="s3cr3t")},
        ),
    )
    rt_b.config.upsert_profile("p1", ModelProfile(provider="openai", model="gpt-4o", api_key="sk-test"), activate=True)
    auth = {"Authorization": f"Bearer {token}"}

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app_b), base_url="http://127.0.0.1:8765") as client:
        # Workspace B MUST NOT read Workspace A's revoked (or even active) file from blobs/files/
        assert (await client.get(f"/api/artifacts/{binding.artifact_id}", headers=auth)).status_code == 404

        # P1 #4: Invalid thinking_level on /api/models/select returns 400 (NOT 500)
        bad_think = await client.post(
            "/api/models/select",
            headers=auth,
            json={"profile": "p1", "thinking_level": "ultra-invalid"},
        )
        assert bad_think.status_code == 400

        # P2 #1: Non-integer query parameters return 400 (NOT 500)
        assert (await client.get("/api/sessions?limit=abc", headers=auth)).status_code == 400
        assert (await client.get(f"/api/sessions/{rt_b.session.id}/messages?offset=nope", headers=auth)).status_code == 400
        assert (await client.get("/api/inbox?limit=bad", headers=auth)).status_code == 400
        assert (await client.get("/api/webhooks/deliveries?limit=bad", headers=auth)).status_code == 400

        # P2 #2: Oversized webhook payload returns 413 Payload Too Large
        monkeypatch.setattr(server_app_mod, "MAX_WEBHOOK_BODY_BYTES", 64)
        oversized = await client.post("/api/webhooks/cms", content=b"x" * 128)
        assert oversized.status_code == 413
        assert oversized.json()["error"]["code"] == "payload_too_large"

    # P1 #3: Concurrent /api/chat/stream & session/model mutations return 409 Conflict while a chat turn is running
    turn_started = asyncio.Event()
    release_turn = asyncio.Event()

    class _BlockingProvider:
        async def stream(self, _request: Any, _cancel: Any) -> Any:
            turn_started.set()
            await release_turn.wait()
            from pi_python import ScriptedProvider

            async for ev in ScriptedProvider([AssistantMessage.text("done")]).stream(_request, _cancel):
                yield ev

    rt_busy = make_runtime(cwd=ws_b, paths=agent_paths, provider=_BlockingProvider(), model="mock")
    app_busy = create_server_app(rt_busy, config=ServerConfig(token=token))

    import socket
    import uvicorn

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.listen(16)
    uv_srv = uvicorn.Server(uvicorn.Config(app_busy, host="127.0.0.1", port=port, log_level="error"))
    srv_task = asyncio.create_task(uv_srv.serve(sockets=[sock]))
    try:
        for _ in range(50):
            if uv_srv.started:
                break
            await asyncio.sleep(0.02)
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", trust_env=False) as client:
            async def _run_first() -> int:
                async with client.stream("POST", "/api/chat/stream", headers=auth, json={"message": "hold"}, timeout=10.0) as r:
                    async for _ in r.aiter_lines():
                        pass
                    return r.status_code

            first_task = asyncio.create_task(_run_first())
            await asyncio.wait_for(turn_started.wait(), timeout=5.0)

            # While first turn is active: concurrent chat, session switch, clear, and model select MUST return 409!
            assert (await client.post("/api/chat/stream", headers=auth, json={"message": "second"})).status_code == 409
            assert (await client.post("/api/sessions", headers=auth, json={"title": "new"})).status_code == 409
            assert (await client.post(f"/api/sessions/{rt_busy.session.id}/clear", headers=auth)).status_code == 409
            assert (await client.post("/api/models/select", headers=auth, json={"profile": "p1"})).status_code == 409

            release_turn.set()
            assert await asyncio.wait_for(first_task, timeout=5.0) == 200
    finally:
        uv_srv.should_exit = True
        await asyncio.wait_for(srv_task, timeout=5.0)
        sock.close()


@pytest.mark.asyncio
async def test_share_image_tool_registers_screenshot_and_file_upload_supports_revoke(
    tmp_path: Path,
    agent_paths: AgentPaths,
    make_runtime: Any,
) -> None:
    import base64
    from pi_python import ToolCall

    ws = tmp_path / "ws_media"
    ws.mkdir()

    # Valid minimal 1x1 PNG
    png_bytes = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+a8b8AAAAASUVORK5CYII="
    )
    (ws / "capture.png").write_bytes(png_bytes)
    (ws / "fake.png").write_text("not really a png", encoding="utf-8")
    outside_png = tmp_path / "outside.png"
    outside_png.write_bytes(png_bytes)

    provider = ScriptedProvider(
        [
            AssistantMessage(
                content=[ToolCall(id="call_img_1", name="share_image", arguments={"path": "capture.png", "caption": "GitHub check"})],
                stop_reason="tool_use",
            ),
            AssistantMessage.text("截图已附上，请查看下方预览。"),
        ]
    )
    rt = make_runtime(cwd=ws, paths=agent_paths, provider=provider, model="mock")
    share_tool = next(t for t in rt._tools if t.name == "share_image")

    # Security checks on share_image
    with pytest.raises(ValueError, match="not a valid PNG"):
        await share_tool.execute({"path": "fake.png"}, None)
    with pytest.raises(ValueError, match="escapes workspace"):
        await share_tool.execute({"path": "../outside.png"}, None)

    token = "media-token-123"
    app = create_server_app(rt, config=ServerConfig(token=token))
    auth = {"Authorization": f"Bearer {token}"}

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8765") as client:
        resp = await client.post("/api/chat/stream", headers=auth, json={"message": "截个图发我"})
        assert resp.status_code == 200
        frames = _parse_sse_events(resp.text)
        tool_ends = [data for ev, data in frames if ev == "tool_end" and data.get("tool_name") == "share_image"]
        assert len(tool_ends) == 1, f"unexpected frames: {frames}"
        art_ids = tool_ends[0].get("artifact_ids") or []
        assert len(art_ids) == 1
        art_id = art_ids[0]
        assert art_id.startswith("art_")

        # Artifact endpoint serves the screenshot as image/png with safe Content-Disposition
        img_resp = await client.get(f"/api/artifacts/{art_id}", headers=auth)
        assert img_resp.status_code == 200
        assert img_resp.headers["content-type"].startswith("image/png")
        assert "filename=" in img_resp.headers.get("content-disposition", "")
        assert img_resp.content == png_bytes

        # Reading a workspace image via `read` also auto-registers screenshot artifact_id for Desktop inline display
        read_tool = next(t for t in rt._tools if t.name == "read")
        read_res = await read_tool.execute({"path": "capture.png"}, None)
        read_text = read_res.content[0].text
        assert f"artifact_id={art_id}" in read_text

        # POST /api/files/upload: drag-and-drop / clipboard paste upload + /revoke
        up_resp = await client.post(
            "/api/files/upload",
            headers=auth,
            json={
                "filename": "clipboard-shot.png",
                "content_base64": base64.b64encode(png_bytes).decode("ascii"),
                "mime": "image/png",
            },
        )
        assert up_resp.status_code == 201
        up_data = up_resp.json()
        assert up_data["filename"] == "clipboard-shot.png"
        up_art = up_data["artifact_id"]
        assert (await client.get(f"/api/artifacts/{up_art}", headers=auth)).content == png_bytes

        # Sensitive secret filenames must be hard-denied (403)
        bad_env = await client.post(
            "/api/files/upload",
            headers=auth,
            json={"filename": ".env", "content_base64": base64.b64encode(b"SECRET=1").decode("ascii")},
        )
        assert bad_env.status_code == 403

        # Revoking uploaded file immediately returns 410 Gone
        rev = await client.post(f"/api/files/{up_data['id']}/revoke", headers=auth)
        assert rev.status_code == 200
        assert (await client.get(f"/api/artifacts/{up_art}", headers=auth)).status_code == 410


@pytest.mark.asyncio
async def test_server_embedded_daemon_ingests_imap_mail_and_pushes_sse_notification(
    tmp_path: Path,
    agent_paths: AgentPaths,
    make_runtime: Any,
) -> None:
    from email.message import EmailMessage
    from personal_agent.mail.adapters import build_email_received_event
    from personal_agent.mail.models import RawInboundMessage

    acc = MailAccountConfig(
        id="srv_idle_mail",
        adapter="imap_smtp",
        email_address="bot@mybox.example",
        imap_host="imap.example.com",
        smtp_host="smtp.example.com",
        password="secret",
        idle_enabled=False,
        poll_interval_seconds=1.0,
        requires_router_llm=False,
    )
    eml = EmailMessage()
    eml["Message-ID"] = "<auto-1@example.com>"
    eml["From"] = "Boss <boss@example.com>"
    eml["To"] = "bot@mybox.example"
    eml["Subject"] = "Auto Push Test"
    eml["Date"] = "Mon, 30 Nov 2026 09:40:00 +0000"
    eml.set_content("Please notify desktop immediately!")
    raw_bytes = eml.as_bytes()

    class _FakeMailAdapter:
        def __init__(self, account: MailAccountConfig) -> None:
            self.account = account
            self.account_id = account.id

        async def sync_and_enqueue(self, store: Any, enqueue: Any = None) -> list[Any]:
            rec, created = store.ingest_raw_email(
                RawInboundMessage(
                    account_id=self.account.id,
                    provider_msg_id="<auto-1@example.com>",
                    raw_eml=raw_bytes,
                    provider_uid=1,
                    uid_validity=901,
                    folder="INBOX",
                )
            )
            if enqueue is not None:
                enqueue(build_email_received_event(rec, requires_router_llm=False))
            return [rec] if created else []

        async def watch_and_enqueue(self, stop_event: asyncio.Event, store: Any, enqueue: Any) -> None:
            await self.sync_and_enqueue(store, enqueue)
            await stop_event.wait()

    adapter = _FakeMailAdapter(acc)
    rt = make_runtime(
        cwd=tmp_path,
        paths=agent_paths,
        mail_config=MailConfig(accounts=(acc,)),
        mail_adapters={"srv_idle_mail": adapter},
    )
    app = create_server_app(
        rt,
        config=ServerConfig(token="daemon-tok", embedded_daemon=True),
    )

    received: list[tuple[str, dict[str, Any]]] = []
    q = app.state.event_hub.subscribe()
    try:
        async with app.router.lifespan_context(app):
            # Embedded daemon ingests IMAP mail -> routes via EventRouter -> pushes notification to SSE hub
            ev_name, payload = await asyncio.wait_for(q.get(), timeout=5.0)
            received.append((ev_name, payload))
    finally:
        app.state.event_hub.unsubscribe(q)

    assert len(received) == 1
    assert received[0][0] == "notification"
    assert "Auto Push Test" in received[0][1]["title"]
    # Also persisted into mail.db and daemon.db notifications inbox
    assert len(rt.mail_store.search_messages("Auto Push")) == 1
    assert any("Auto Push Test" in n.title for n in rt.daemon_store.list_notifications(limit=10))


def test_server_guards_host_dns_rebinding_and_disallowed_origin(tmp_path: Path) -> None:
    from starlette.testclient import TestClient

    from personal_agent.paths import AgentPaths
    from personal_agent.runtime import AgentRuntime

    paths = AgentPaths(home=tmp_path / "home")
    rt = AgentRuntime(cwd=tmp_path, paths=paths, provider=ScriptedProvider([]), model="mock")
    app = create_server_app(rt, config=ServerConfig(token="tok-secret-123"))
    with TestClient(app) as client:
        r_ok = client.get("/api/status", headers={"Authorization": "Bearer tok-secret-123"})
        assert r_ok.status_code == 200

        r_host = client.get(
            "/api/status",
            headers={"Host": "evil.example.com:8765", "Authorization": "Bearer tok-secret-123"},
        )
        assert r_host.status_code == 403

        r_origin = client.get(
            "/api/status",
            headers={"Origin": "https://evil.example.com", "Authorization": "Bearer tok-secret-123"},
        )
        assert r_origin.status_code == 403

        r_allowed_origin = client.get(
            "/api/status",
            headers={"Origin": "app://personal-agent", "Authorization": "Bearer tok-secret-123"},
        )
        assert r_allowed_origin.status_code == 200

        r_hook = client.post(
            "/api/webhooks/unknown",
            headers={"Host": "demo.trycloudflare.com"},
            content=b"{}",
        )
        assert r_hook.status_code != 403


async def test_webhook_delivery_callback_error_does_not_fail_or_nameerror(tmp_path: Path) -> None:
    import hashlib
    import hmac
    import time

    from personal_agent.daemon.store import DaemonStore
    from personal_agent.server.webhooks import (
        PublishStatus,
        WebhookDeliveryStore,
        WebhookProcessor,
        WebhookSourceConfig,
    )

    secret = "whsec_test_123456"
    d_store = DaemonStore(tmp_path / "daemon.db")
    w_store = WebhookDeliveryStore(tmp_path / "webhooks.db")

    def _bad_cb(_payload: dict[str, Any]) -> None:
        raise RuntimeError("hub broadcast failed")

    proc = WebhookProcessor(
        sources={"blog": WebhookSourceConfig(name="blog", secret=secret)},
        delivery_store=w_store,
        daemon_store=d_store,
        on_delivery_event=_bad_cb,
    )
    body = json.dumps({"event_id": "evt_1", "title": "Published", "body": "ok"}).encode("utf-8")
    ts = str(int(time.time()))
    sig = hmac.new(secret.encode("utf-8"), f"{ts}.".encode("utf-8") + body, hashlib.sha256).hexdigest()
    rec, dup = await proc.handle(
        source="blog",
        raw_body=body,
        headers={"x-pa-timestamp": ts, "x-pa-signature": f"sha256={sig}"},
    )
    assert dup is False
    assert rec.status == PublishStatus.DELIVERED

