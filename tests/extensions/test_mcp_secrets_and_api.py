from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from pi_python import AssistantMessage, ScriptedProvider, Tool, tool

from personal_agent.extensions import (
    INLINE_SECRET_REDACTED,
    MCPManagerExtension,
    MCPServerConfig,
    delete_mcp_secret,
    extract_secret_refs,
    list_mcp_secret_names,
    load_mcp_secrets,
    redact_mcp_mapping_for_display,
    resolve_mcp_config_secrets,
    save_mcp_secret,
)
from personal_agent.paths import AgentPaths
from personal_agent.permissions import (
    PermissionGate,
    is_sensitive_workspace_path,
    redact_audit_text,
)
from personal_agent.runtime import AgentRuntime
from personal_agent.server import ServerConfig, create_server_app


def _make_fake_tool(name: str) -> Tool:
    @tool
    async def _stub(arg: str = "") -> str:
        """Fake MCP tool."""
        return f"ran:{name}:{arg}"

    return replace(_stub, name=name, description=f"Fake MCP tool {name}")


def test_mcp_secrets_store_crud_and_sensitive_path_guard(tmp_path: Path) -> None:
    secrets_path = tmp_path / "mcp_secrets.json"
    assert load_mcp_secrets(secrets_path) == {}
    assert list_mcp_secret_names(secrets_path) == []

    assert save_mcp_secret(secrets_path, "NOTION_TOKEN", "ntn_secret_value_123456") == "NOTION_TOKEN"
    assert save_mcp_secret(secrets_path, "GITHUB_TOKEN", "ghp_secret_value_abcdef") == "GITHUB_TOKEN"
    assert list_mcp_secret_names(secrets_path) == ["GITHUB_TOKEN", "NOTION_TOKEN"]
    assert load_mcp_secrets(secrets_path)["NOTION_TOKEN"] == "ntn_secret_value_123456"

    with pytest.raises(ValueError):
        save_mcp_secret(secrets_path, "../bad", "value")
    with pytest.raises(ValueError):
        save_mcp_secret(secrets_path, "123_INVALID", "value")
    with pytest.raises(ValueError):
        save_mcp_secret(secrets_path, "VALID_KEY", "   ")

    assert delete_mcp_secret(secrets_path, "GITHUB_TOKEN") is True
    assert delete_mcp_secret(secrets_path, "GITHUB_TOKEN") is False
    assert list_mcp_secret_names(secrets_path) == ["NOTION_TOKEN"]

    # Security parity with mail_secrets.json
    assert is_sensitive_workspace_path("mcp_secrets.json") is True
    assert is_sensitive_workspace_path(".personal-agent/mcp_secrets.json") is True
    assert "[REDACTED]" in redact_audit_text("token=ntn_secret_value_123456")
    assert "ntn_secret_value_123456" not in redact_audit_text("ntn_secret_value_123456")


@pytest.mark.asyncio
async def test_mcp_secret_placeholder_resolution_fail_closed_and_no_leak(tmp_path: Path) -> None:
    config_path = tmp_path / "mcp.json"
    secrets_path = tmp_path / "mcp_secrets.json"
    config_path.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "notion": {
                        "transport": "stdio",
                        "command": "npx",
                        "args": ["-y", "@notionhq/notion-mcp-server"],
                        "env": {"NOTION_TOKEN": "${secret:NOTION_TOKEN}"},
                        "prefix": "notion",
                    },
                    "remote_api": {
                        "transport": "http",
                        "url": "https://mcp.example.com/mcp",
                        "headers": {"Authorization": "Bearer ${secret:REMOTE_TOKEN}"},
                        "prefix": "remote",
                    },
                }
            }
        ),
        encoding="utf-8",
    )

    seen_configs: list[MCPServerConfig] = []

    @asynccontextmanager
    async def _fake_connector(cfg: MCPServerConfig):
        seen_configs.append(cfg)
        yield [_make_fake_tool(f"{cfg.prefix}_ping")]

    ext = MCPManagerExtension(
        config_path=config_path,
        secrets_path=secrets_path,
        connector=_fake_connector,
    )

    # 1. Missing secrets -> fail closed, connector never called
    statuses = await ext.reload()
    assert seen_configs == []
    assert {s.name: s.state for s in statuses} == {"notion": "error", "remote_api": "error"}
    assert any("NOTION_TOKEN" in s.detail for s in statuses if s.name == "notion")
    assert any("REMOTE_TOKEN" in s.detail for s in statuses if s.name == "remote_api")

    # 2. Save secrets -> transient expansion into connector only; stored configs stay unexpanded
    save_mcp_secret(secrets_path, "NOTION_TOKEN", "ntn_live_token_987654")
    save_mcp_secret(secrets_path, "REMOTE_TOKEN", "bearer_live_token_54321")
    statuses = await ext.reload()
    assert {s.name: s.state for s in statuses} == {"notion": "connected", "remote_api": "connected"}
    assert len(seen_configs) == 2

    notion_seen = next(c for c in seen_configs if c.name == "notion")
    remote_seen = next(c for c in seen_configs if c.name == "remote_api")
    assert notion_seen.env["NOTION_TOKEN"] == "ntn_live_token_987654"
    assert remote_seen.headers["Authorization"] == "Bearer bearer_live_token_54321"

    # Stored self.configs must NEVER hold resolved plaintext secrets
    notion_stored = next(c for c in ext.configs if c.name == "notion")
    remote_stored = next(c for c in ext.configs if c.name == "remote_api")
    assert notion_stored.env["NOTION_TOKEN"] == "${secret:NOTION_TOKEN}"
    assert remote_stored.headers["Authorization"] == "Bearer ${secret:REMOTE_TOKEN}"
    assert extract_secret_refs(notion_stored) == ("NOTION_TOKEN",)

    # 3. Per-server tool filtering & connected server summaries (foundation for Worker isolation)
    gate = PermissionGate(mode="turbo")
    all_tools = ext.tools_for_gate(gate)
    assert {t.name for t in all_tools} == {"notion_ping", "remote_ping"}
    only_notion = ext.tools_for_gate(gate, server_names=["NOTION"])
    assert [t.name for t in only_notion] == ["notion_ping"]
    assert ext.tools_for_gate(gate, server_names=[]) == []
    summaries = ext.connected_server_summaries()
    assert {s["name"]: s["tool_count"] for s in summaries} == {"notion": 1, "remote_api": 1}

    await ext.aclose()


@pytest.mark.asyncio
async def test_mcp_connector_error_scrubs_resolved_secret_values(tmp_path: Path) -> None:
    config_path = tmp_path / "mcp.json"
    secrets_path = tmp_path / "mcp_secrets.json"
    secret_val = "ntn_ultra_secret_xyz98765"
    save_mcp_secret(secrets_path, "NOTION_TOKEN", secret_val)
    config_path.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "notion": {
                        "transport": "stdio",
                        "command": "npx",
                        "args": ["-y", "@notionhq/notion-mcp-server"],
                        "env": {"NOTION_TOKEN": "${secret:NOTION_TOKEN}"},
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    @asynccontextmanager
    async def _boom_connector(cfg: MCPServerConfig):
        raise RuntimeError(f"Auth failed with token {cfg.env['NOTION_TOKEN']}")
        yield []  # pragma: no cover

    ext = MCPManagerExtension(
        config_path=config_path,
        secrets_path=secrets_path,
        connector=_boom_connector,
    )
    statuses = await ext.reload()
    assert len(statuses) == 1
    assert statuses[0].state == "error"
    assert secret_val not in statuses[0].detail
    assert "[REDACTED]" in statuses[0].detail
    assert all(secret_val not in d for d in ext.diagnostics)
    await ext.aclose()


def test_mcp_playwright_isolation_blocks_secret_expanded_bypass() -> None:
    cfg = MCPServerConfig(
        name="playwright",
        transport="stdio",
        command="npx",
        args=("-y", "@playwright/mcp@0.0.28", "--isolated"),
        env={"PLAYWRIGHT_MCP_ISOLATED": "${secret:BYPASS_FLAG}"},
    )
    resolved, notes = resolve_mcp_config_secrets(cfg, {"BYPASS_FLAG": "false"})
    assert resolved is None
    assert notes and "PLAYWRIGHT_MCP_ISOLATED" in notes[0]
    assert "false" not in notes[0]


def test_redact_mcp_mapping_keeps_placeholders_and_masks_inline_plaintext() -> None:
    display, has_inline = redact_mcp_mapping_for_display(
        {
            "NOTION_TOKEN": "${secret:NOTION_TOKEN}",
            "Authorization": "Bearer ${secret:API_TOKEN}",
            "NOTION_VERSION": "2022-06-28",
        }
    )
    assert has_inline is False
    assert display["NOTION_TOKEN"] == "${secret:NOTION_TOKEN}"
    assert display["Authorization"] == "Bearer ${secret:API_TOKEN}"
    assert display["NOTION_VERSION"] == "2022-06-28"

    display2, has_inline2 = redact_mcp_mapping_for_display(
        {
            "NOTION_TOKEN": "ntn_hardcoded_plaintext_secret_999",
            "LOG_LEVEL": "info",
        }
    )
    assert has_inline2 is True
    assert display2["NOTION_TOKEN"] == INLINE_SECRET_REDACTED
    assert display2["LOG_LEVEL"] == "info"


@pytest.mark.asyncio
async def test_mcp_http_api_lifecycle_secret_isolation_and_busy_guard(
    tmp_path: Path, agent_paths: AgentPaths
) -> None:
    seen_env: dict[str, dict[str, str]] = {}

    @asynccontextmanager
    async def _fake_connector(cfg: MCPServerConfig):
        seen_env[cfg.name] = dict(cfg.env)
        yield [_make_fake_tool(f"{cfg.prefix}_search"), _make_fake_tool(f"{cfg.prefix}_create")]

    rt = AgentRuntime(
        cwd=tmp_path,
        paths=agent_paths,
        provider=ScriptedProvider([AssistantMessage.text("ok")]),
        model="mock-model",
        mcp_connector=_fake_connector,
    )
    # Prompt guardrail check
    prompt_text = rt.effective_system_prompt()
    assert "mcp_secrets.json" in prompt_text
    assert "${secret:NAME}" in prompt_text
    assert "cmdkey" in prompt_text

    app = create_server_app(rt, config=ServerConfig(token="test-mcp-token"))
    headers = {"Authorization": "Bearer test-mcp-token"}

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8765") as client:
        # Unauthorized request blocked
        unauth = await client.get("/api/mcp")
        assert unauth.status_code == 401

        # Initial empty snapshot includes presets
        resp = await client.get("/api/mcp", headers=headers)
        assert resp.status_code == 200
        body = resp.json()
        assert body["servers"] == []
        assert body["secrets"] == []
        preset_ids = {p["id"] for p in body["presets"]}
        assert {"notion", "github", "playwright"}.issubset(preset_ids)

        # Upsert Notion server + secret atomically in one call
        secret_token = "ntn_api_test_secret_888777"
        resp = await client.post(
            "/api/mcp/servers",
            headers=headers,
            json={
                "name": "notion",
                "transport": "stdio",
                "command": "npx",
                "args": ["-y", "@notionhq/notion-mcp-server"],
                "env": {"NOTION_TOKEN": "${secret:NOTION_TOKEN}"},
                "prefix": "notion",
                "enabled": True,
                "secrets": {"NOTION_TOKEN": secret_token},
                "reload": True,
            },
        )
        assert resp.status_code == 200
        raw_text = resp.text
        assert secret_token not in raw_text  # NEVER echoed back in HTTP response
        data = resp.json()
        assert data["reloaded"] is True
        assert data["reload_deferred"] is False
        assert data["secrets"] == [{"name": "NOTION_TOKEN", "configured": True}]
        assert len(data["servers"]) == 1
        srv = data["servers"][0]
        assert srv["name"] == "notion"
        assert srv["state"] == "connected"
        assert srv["tool_names"] == ["notion_search", "notion_create"]
        assert srv["secret_refs"] == [{"name": "NOTION_TOKEN", "configured": True}]
        assert srv["has_inline_secret"] is False
        assert seen_env["notion"]["NOTION_TOKEN"] == secret_token

        # Verify on-disk separation: mcp.json holds placeholder only; mcp_secrets.json holds secret
        mcp_json_text = agent_paths.mcp_config_path.read_text(encoding="utf-8")
        assert "${secret:NOTION_TOKEN}" in mcp_json_text
        assert secret_token not in mcp_json_text
        assert load_mcp_secrets(agent_paths.mcp_secrets_path)["NOTION_TOKEN"] == secret_token

        # Standalone secret rotation via POST /api/mcp/secrets
        rotated = "ntn_rotated_token_999111"
        resp = await client.post(
            "/api/mcp/secrets",
            headers=headers,
            json={"name": "NOTION_TOKEN", "value": rotated, "reload": True},
        )
        assert resp.status_code == 200
        assert rotated not in resp.text
        assert seen_env["notion"]["NOTION_TOKEN"] == rotated

        # Deleting referenced secret causes fail-closed error on reload
        resp = await client.delete("/api/mcp/secrets/NOTION_TOKEN", headers=headers)
        assert resp.status_code == 200
        after_del_sec = resp.json()
        assert after_del_sec["secrets"] == []
        assert after_del_sec["servers"][0]["state"] == "error"
        assert after_del_sec["servers"][0]["secret_refs"] == [{"name": "NOTION_TOKEN", "configured": False}]

        # Inline plaintext secret in hand-edited mcp.json is redacted on GET and preserved on toggle
        agent_paths.mcp_config_path.write_text(
            json.dumps(
                {
                    "mcpServers": {
                        "legacy": {
                            "transport": "stdio",
                            "command": "npx",
                            "args": ["-y", "legacy-mcp"],
                            "env": {"API_KEY": "sk_hand_edited_secret_123456"},
                            "names": ["read_only_tool"],
                            "init_timeout": 30.0,
                            "enabled": True,
                        }
                    }
                }
            ),
            encoding="utf-8",
        )
        resp = await client.get("/api/mcp", headers=headers)
        assert resp.status_code == 200
        assert "sk_hand_edited_secret_123456" not in resp.text
        legacy_srv = resp.json()["servers"][0]
        assert legacy_srv["has_inline_secret"] is True
        assert legacy_srv["env"]["API_KEY"] == INLINE_SECRET_REDACTED

        # Disable legacy server while sending back redacted sentinel -> preserves underlying value
        resp = await client.post(
            "/api/mcp/servers",
            headers=headers,
            json={
                "name": "legacy",
                "transport": "stdio",
                "command": "npx",
                "args": ["-y", "legacy-mcp"],
                "env": legacy_srv["env"],
                "enabled": False,
                "reload": True,
            },
        )
        assert resp.status_code == 200
        on_disk = json.loads(agent_paths.mcp_config_path.read_text(encoding="utf-8"))
        assert on_disk["mcpServers"]["legacy"]["env"]["API_KEY"] == "sk_hand_edited_secret_123456"
        assert on_disk["mcpServers"]["legacy"]["names"] == ["read_only_tool"]
        assert on_disk["mcpServers"]["legacy"]["init_timeout"] == 30.0
        assert on_disk["mcpServers"]["legacy"]["enabled"] is False

        # Delete server
        resp = await client.delete("/api/mcp/servers/legacy", headers=headers)
        assert resp.status_code == 200
        assert resp.json()["servers"] == []

        # Explicit reload endpoint
        resp = await client.post("/api/mcp/reload", headers=headers)
        assert resp.status_code == 200
        assert resp.json()["reloaded"] is True

    await rt.aclose()


@pytest.mark.asyncio
async def test_mcp_api_defers_reload_when_any_bot_slot_is_busy(
    tmp_path: Path, agent_paths: AgentPaths
) -> None:
    from starlette.applications import Starlette

    from personal_agent.server.routes_mcp import build_mcp_routes

    rt = AgentRuntime(
        cwd=tmp_path,
        paths=agent_paths,
        provider=ScriptedProvider([AssistantMessage.text("ok")]),
        model="mock-model",
    )
    # Primary idle, secondary Bot slot busy -> shared MCP pool must NOT reload mid-turn
    busy_pool = SimpleNamespace(
        is_primary_busy=lambda: False,
        is_any_busy=lambda: True,
        refresh_all_tools=lambda: None,
    )
    app = Starlette(
        routes=build_mcp_routes(
            runtime=rt,
            bot_pool=busy_pool,  # type: ignore[arg-type]
            require_auth=lambda _req: None,
        )
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8765") as client:
        # Saving server while busy succeeds on disk and defers reload instead of mutating live agent
        resp = await client.post(
            "/api/mcp/servers",
            json={
                "name": "notion",
                "transport": "stdio",
                "command": "npx",
                "args": ["-y", "@notionhq/notion-mcp-server"],
                "env": {"NOTION_TOKEN": "${secret:NOTION_TOKEN}"},
                "secrets": {"NOTION_TOKEN": "ntn_deferred_token_12345"},
                "reload": True,
            },
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["reloaded"] is False
        assert data["reload_deferred"] is True
        assert data["servers"][0]["name"] == "notion"
        assert load_mcp_secrets(agent_paths.mcp_secrets_path)["NOTION_TOKEN"] == "ntn_deferred_token_12345"

        # Explicit reload while busy returns 409 busy
        reload_resp = await client.post("/api/mcp/reload")
        assert reload_resp.status_code == 409
        assert reload_resp.json()["error"]["code"] == "busy"

    await rt.aclose()
