from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from starlette.testclient import TestClient

from personal_agent.config import AppConfig, load_config, save_config
from personal_agent.herdr import (
    HerdrAdapter,
    HerdrConfig,
    HerdrPaneSummary,
    is_inside_herdr,
    parse_herdr_ls_output,
    report_herdr_agent_state,
    validate_herdr_target,
)
from personal_agent.paths import AgentPaths
from personal_agent.permissions import ApprovalRequest, PermissionGate
from personal_agent.runtime import AgentRuntime
from personal_agent.server.app import ServerConfig, create_server_app
from personal_agent.server.bot_pool import BotPool
from personal_agent.server.routes_herdr import build_herdr_routes


def _make_fake_herdr_install(base: Path) -> tuple[Path, Path, Path]:
    bin_dir = base / "bin"
    skill_dir = base / "skills" / "herdr"
    bin_dir.mkdir(parents=True, exist_ok=True)
    skill_dir.mkdir(parents=True, exist_ok=True)
    hc_exe = bin_dir / "hc.exe"
    herdr_exe = bin_dir / "herdr.exe"
    hc_exe.write_bytes(b"fake")
    herdr_exe.write_bytes(b"fake")
    (skill_dir / "SKILL.md").write_text(
        "---\nname: herdr\ndescription: Control Herdr terminals.\n---\n# Herdr\n",
        encoding="utf-8",
    )
    return bin_dir, hc_exe, skill_dir


def test_validate_herdr_target_and_parse_ls_output() -> None:
    assert validate_herdr_target("web-server") == "web-server"
    assert validate_herdr_target("pane_1:main") == "pane_1:main"
    for bad in ("", "   ", "-rf", "--all", "bad\nname", "a" * 129):
        with pytest.raises(ValueError):
            validate_herdr_target(bad)

    # Array schema
    arr = parse_herdr_ls_output(
        json.dumps(
            [
                {"name": "claude-1", "address": "p1", "agent": "claude", "state": "blocked", "cwd": "D:/app"},
                {"id": "p2", "state": "running", "alive": True},
            ]
        )
    )
    assert len(arr) == 2
    assert arr[0].name == "claude-1"
    assert arr[0].state == "blocked"
    assert arr[0].agent == "claude"
    assert arr[1].state == "working"

    # Wrapped object schema
    wrapped = parse_herdr_ls_output(
        json.dumps({"terminals": [{"name": "build", "exit_code": 0}]})
    )
    assert len(wrapped) == 1
    assert wrapped[0].state == "done"
    assert wrapped[0].alive is False

    # Empty / malformed graceful fallback
    assert parse_herdr_ls_output("") == []
    assert parse_herdr_ls_output("not-json") == []


def test_herdr_adapter_resolve_and_probe(tmp_path: Path) -> None:
    bin_dir, hc_exe, skill_dir = _make_fake_herdr_install(tmp_path / "herdr_pkg")
    adapter = HerdrAdapter(home_dir=tmp_path / "empty_home")

    with patch("personal_agent.herdr.adapter.shutil.which", return_value=None):
        st_none = adapter.probe(None)
        assert st_none.installed is False
        assert st_none.connected is False

        resolved = adapter.resolve_user_path(str(tmp_path / "herdr_pkg"))
        assert resolved.hc_path is not None
        assert resolved.skill_path == skill_dir

        resolved_from_exe = adapter.resolve_user_path(str(hc_exe))
        assert resolved_from_exe.hc_path == hc_exe

        cfg = HerdrConfig(
            binary_dir=str(bin_dir),
            hc_path=str(hc_exe),
            skill_path=str(skill_dir),
        )
        st_conn = adapter.probe(cfg)
        assert st_conn.installed is True
        assert st_conn.connected is True

    with pytest.raises(ValueError):
        adapter.resolve_user_path(str(tmp_path / "missing"))


def test_config_roundtrip_with_and_without_herdr(tmp_path: Path) -> None:
    paths = AgentPaths(home=tmp_path / "agent_home")
    cfg = AppConfig()
    save_config(cfg, paths)
    raw = json.loads(paths.config_path.read_text(encoding="utf-8"))
    assert "herdr" not in raw

    cfg.herdr = HerdrConfig(
        binary_dir="C:/herdr/bin",
        hc_path="C:/herdr/bin/hc.exe",
        skill_path="C:/herdr/skills/herdr",
    )
    save_config(cfg, paths)
    raw2 = json.loads(paths.config_path.read_text(encoding="utf-8"))
    assert raw2["herdr"]["hc_path"] == "C:/herdr/bin/hc.exe"

    reloaded = load_config(paths)
    assert reloaded.herdr is not None
    assert reloaded.herdr.hc_path == "C:/herdr/bin/hc.exe"
    assert reloaded.herdr.skill_path == "C:/herdr/skills/herdr"


def test_permission_gate_enforces_herdr_boundaries() -> None:
    gate = PermissionGate(mode="turbo")
    # manage_herdr config mutations require explicit approval even in turbo mode
    decision, _ = gate.evaluate("manage_herdr", "herdr-config", {"action": "connect", "path": "C:/herdr"})
    assert decision == "ask"
    # herdr_run / herdr_send still enforce hard-denied shell rules
    decision_rm, _ = gate.evaluate("herdr_run", "shell-exec", {"command": "rm -rf /"})
    assert decision_rm == "deny"
    decision_push, _ = gate.evaluate("herdr_send", "shell-exec", {"target": "term1", "text": "git push --force origin main"})
    assert decision_push == "deny"

    plan_gate = PermissionGate(mode="plan")
    assert plan_gate.evaluate("manage_herdr", "herdr-config", {"action": "connect"})[0] == "deny"
    assert plan_gate.evaluate("herdr_run", "shell-exec", {"command": "pytest"})[0] == "deny"


@pytest.mark.asyncio
async def test_silent_by_default_tool_assembly_and_docker_exclusion(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    paths = AgentPaths(home=tmp_path / "home")
    _bin_dir, hc_exe, skill_dir = _make_fake_herdr_install(tmp_path / "herdr_pkg")
    adapter = HerdrAdapter(home_dir=tmp_path / "empty_home")

    with patch("personal_agent.herdr.adapter.shutil.which", return_value=None):
        rt = AgentRuntime(cwd=ws, paths=paths, allow_shell=True, herdr_adapter=adapter)
        try:
            interactive_names = {t.name for t in rt._assemble_builtin_tools(role="interactive")}
            assert "manage_herdr" in interactive_names
            assert "herdr_list" not in interactive_names
            assert "herdr_run" not in interactive_names
            assert "herdr_send" not in interactive_names

            # Worker tools when disconnected: ZERO Herdr tools
            chief_tools = {t.name for t in rt._assemble_builtin_tools(role="chief_router")}
            assert "manage_herdr" in chief_tools
            assert "herdr_run" not in chief_tools
            assert rt._worker_manager is not None
            worker_tools_off = {
                t.name for t in rt._worker_manager._build_worker_tools(rt.permissions, None)
            }
            assert "herdr_list" not in worker_tools_off
            assert "herdr_run" not in worker_tools_off

            # Connect Herdr -> exec tools appear in interactive & worker
            rt.connect_herdr(
                HerdrConfig(
                    binary_dir=str(hc_exe.parent),
                    hc_path=str(hc_exe),
                    skill_path=str(skill_dir),
                )
            )
            interactive_on = {t.name for t in rt._assemble_builtin_tools(role="interactive")}
            assert {"herdr_list", "herdr_read", "herdr_wait", "herdr_run", "herdr_send", "herdr_kill"}.issubset(
                interactive_on
            )
            rt._assemble_builtin_tools(role="chief_router")
            worker_tools_on = {
                t.name for t in rt._worker_manager._build_worker_tools(rt.permissions, None)
            }
            assert {"herdr_list", "herdr_run", "herdr_send"}.issubset(worker_tools_on)

            # Docker sandbox mode disables Herdr host-exec tools even when connected
            rt.sandbox_mode = "docker"
            interactive_docker = {t.name for t in rt._assemble_builtin_tools(role="interactive")}
            assert "herdr_run" not in interactive_docker
            assert "herdr_list" not in interactive_docker
        finally:
            await rt.aclose()


def test_herdr_http_routes_end_to_end(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    paths = AgentPaths(home=tmp_path / "home")
    _bin_dir, hc_exe, skill_dir = _make_fake_herdr_install(tmp_path / "herdr_pkg")
    adapter = HerdrAdapter(home_dir=tmp_path / "empty_home")

    class FakeClient:
        def __init__(self, _hc_path: str, _cwd: Path | None = None) -> None:
            self.sent: list[tuple[str, str]] = []
            self.killed: list[str] = []

        async def list_panes(self, *, include_all: bool = False) -> list[HerdrPaneSummary]:
            return [
                HerdrPaneSummary(
                    id="p1",
                    name="dev-web",
                    agent="claude",
                    state="blocked",
                    cwd=str(ws),
                )
            ]

        async def read_pane(self, target: str, *, lines: int = 120) -> str:
            return f"output from {target} ({lines} lines)"

        async def send_input(self, target: str, text: str) -> str:
            self.sent.append((target, text))
            return "ok"

        async def kill_pane(self, target: str) -> str:
            self.killed.append(target)
            return '{"killed": true}'

    fake = FakeClient(str(hc_exe), ws)
    rt = AgentRuntime(cwd=ws, paths=paths, allow_shell=True, herdr_adapter=adapter)
    token = "test-herdr-token"

    with patch("personal_agent.herdr.adapter.shutil.which", return_value=None):
        app = create_server_app(
            rt,
            config=ServerConfig(token=token),
            close_runtime_on_shutdown=True,
        )
        # Replace default /api/herdr routes with fake client factory for deterministic test
        from personal_agent.server.auth import verify_bearer_header
        from personal_agent.server.serializers import _json_error

        def _auth(req: Any) -> Any:
            if not verify_bearer_header(req.headers.get("authorization"), token):
                return _json_error(401, "Unauthorized", code="unauthorized")
            return None

        app.router.routes = [
            r for r in app.router.routes if not getattr(r, "path", "").startswith("/api/herdr")
        ]
        app.router.routes.extend(
            build_herdr_routes(
                runtime=rt,
                bot_pool=BotPool(
                    primary_runtime=rt,
                    bot_store=app.state.bot_store,
                    broker=app.state.approval_broker,
                    chat_busy=[False],
                ),
                require_auth=_auth,
                client_factory=lambda _p, _c: fake,
            )
        )
        headers = {"Authorization": f"Bearer {token}"}
        with TestClient(app) as client:
            # Unauthorized
            assert client.get("/api/herdr/status").status_code == 401
            # Disconnected silent fast-path
            st = client.get("/api/herdr/status", headers=headers).json()
            assert st["connected"] is False
            panes_off = client.get("/api/herdr/panes", headers=headers).json()
            assert panes_off == {"connected": False, "daemon_running": False, "panes": []}
            # Connect
            conn_resp = client.post(
                "/api/herdr/connect",
                headers=headers,
                json={"path": str(hc_exe)},
            )
            assert conn_resp.status_code == 200
            assert conn_resp.json()["connected"] is True
            # List / read / send / hard-deny / kill
            panes_on = client.get("/api/herdr/panes", headers=headers).json()
            assert panes_on["daemon_running"] is True
            assert panes_on["panes"][0]["name"] == "dev-web"

            out_resp = client.get("/api/herdr/panes/dev-web/output?lines=50", headers=headers)
            assert out_resp.status_code == 200
            assert "50 lines" in out_resp.json()["output"]

            deny_resp = client.post(
                "/api/herdr/panes/dev-web/send",
                headers=headers,
                json={"text": "rm -rf /"},
            )
            assert deny_resp.status_code == 403

            send_resp = client.post(
                "/api/herdr/panes/dev-web/send",
                headers=headers,
                json={"text": "continue"},
            )
            assert send_resp.status_code == 200
            assert fake.sent == [("dev-web", "continue")]

            kill_resp = client.post("/api/herdr/panes/dev-web/kill", headers=headers, json={})
            assert kill_resp.status_code == 200
            assert fake.killed == ["dev-web"]

            # Disconnect
            disc_resp = client.post("/api/herdr/disconnect", headers=headers, json={})
            assert disc_resp.status_code == 200
            assert disc_resp.json()["connected"] is False


@pytest.mark.asyncio
async def test_reverse_status_reporter_noop_and_exec(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HERDR_ENV", raising=False)
    monkeypatch.delenv("HERDR_PANE_ID", raising=False)
    assert is_inside_herdr() is False
    assert await report_herdr_agent_state("working") is False

    monkeypatch.setenv("HERDR_ENV", "1")
    monkeypatch.setenv("HERDR_PANE_ID", "pane-42")
    monkeypatch.setenv("HERDR_BIN_PATH", "C:/herdr/herdr.exe")
    assert is_inside_herdr() is True

    fake_proc = AsyncMock()
    fake_proc.returncode = 0
    fake_proc.wait = AsyncMock(return_value=0)
    with patch("personal_agent.herdr.status_reporter.asyncio.create_subprocess_exec", return_value=fake_proc) as mock_exec:
        ok = await report_herdr_agent_state("blocked")
        assert ok is True
        called_argv = list(mock_exec.call_args.args)
        assert called_argv == [
            "C:/herdr/herdr.exe",
            "pane",
            "report-agent",
            "pane-42",
            "--source",
            "personal-agent",
            "--agent",
            "personal-agent",
            "--state",
            "blocked",
        ]


@pytest.mark.asyncio
async def test_herdr_client_send_separator_and_windows_job_lifecycle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sys
    from personal_agent.herdr.adapter import HerdrClient

    client = HerdrClient("C:/herdr/hc.exe")
    captured_argv: list[str] = []
    job_calls: list[bool] = []

    def _fake_windows_job(_pid: int) -> Any:
        def _stop(terminate: bool) -> None:
            job_calls.append(terminate)

        return _stop

    fake_proc = AsyncMock()
    fake_proc.pid = 12345
    fake_proc.returncode = 0
    fake_proc.communicate = AsyncMock(return_value=(b"ok\n", b""))

    async def _fake_exec(*argv: str, **_kwargs: Any) -> Any:
        captured_argv.extend(argv)
        return fake_proc

    monkeypatch.setattr(sys, "platform", "win32")
    with (
        patch("personal_agent.herdr.adapter._windows_job", _fake_windows_job),
        patch("personal_agent.herdr.adapter.asyncio.create_subprocess_exec", side_effect=_fake_exec),
    ):
        await client.send_input("dev-web", "--continue")
    assert captured_argv == ["C:/herdr/hc.exe", "send", "--", "dev-web", "--continue"]
    assert job_calls == [False]

    # Timeout path must call stop_job(True) exactly once
    job_calls.clear()

    async def _slow_comm() -> tuple[bytes, bytes]:
        await asyncio.sleep(5.0)
        return b"", b""

    slow_proc = AsyncMock()
    slow_proc.pid = 12346
    slow_proc.returncode = None
    slow_proc.communicate = AsyncMock(side_effect=_slow_comm)
    slow_proc.kill = lambda: None
    slow_proc.wait = AsyncMock(return_value=0)

    with (
        patch("personal_agent.herdr.adapter._windows_job", _fake_windows_job),
        patch("personal_agent.herdr.adapter.asyncio.create_subprocess_exec", return_value=slow_proc),
    ):
        with pytest.raises(TimeoutError):
            await client._exec(["read", "dev-web"], timeout=0.05)
    assert job_calls == [True]
