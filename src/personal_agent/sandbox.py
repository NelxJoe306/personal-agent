from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, Protocol
from uuid import uuid4

SandboxMode = Literal["host", "docker"]

DEFAULT_DOCKER_IMAGE = "python:3.12-slim"
MAX_DOCKER_RAW_BYTES = 2 * 1024 * 1024  # 2 MiB stdout/stderr read cap to prevent host OOM
DOCKER_CLEANUP_TIMEOUT_SECONDS = 5.0

_VALID_IMAGE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@-]{0,255}$")
_VALID_MEMORY_RE = re.compile(r"^[1-9][0-9]{0,5}[bkmgBKMG]?$")
_VALID_CPU_RE = re.compile(r"^(?:[0-9]+(?:\.[0-9]+)?|\.[0-9]+)$")
_VALID_USER_RE = re.compile(r"^[A-Za-z0-9_.-]+(?::[A-Za-z0-9_.-]+)?$")
_VALID_BIN_RE = re.compile(r"^[A-Za-z0-9_./\\:-]+$")


def validate_sandbox_mode(raw: str) -> SandboxMode:
    norm = raw.strip().lower()
    if norm == "host":
        return "host"
    if norm == "docker":
        return "docker"
    raise ValueError(f"Unsupported sandbox mode '{raw}'; expected 'host' or 'docker'.")


@dataclass(frozen=True, slots=True)
class ShellRunResult:
    exit_code: int | None
    output: str
    timed_out: bool = False


class ShellRunner(Protocol):
    mode: SandboxMode

    async def run(
        self,
        command: str,
        *,
        workspace: Path,
        timeout_seconds: int,
    ) -> ShellRunResult: ...


SubprocessExecFn = Callable[..., Awaitable[Any]]


@dataclass(frozen=True, slots=True)
class DockerSandboxConfig:
    """Hardened, non-root, network-isolated Docker container settings for bash execution."""

    image: str = DEFAULT_DOCKER_IMAGE
    memory_limit: str = "512m"
    cpu_limit: str = "1.0"
    pids_limit: int = 128
    network_mode: Literal["none"] = "none"
    read_only_root: bool = True
    user: str = "65534:65534"
    docker_bin: str = "docker"

    def __post_init__(self) -> None:
        if not _VALID_IMAGE_RE.fullmatch(self.image) or self.image.startswith("-"):
            raise ValueError(f"Invalid Docker sandbox image name: {self.image!r}")
        if not _VALID_MEMORY_RE.fullmatch(self.memory_limit):
            raise ValueError(f"Invalid Docker memory_limit: {self.memory_limit!r}")
        if not _VALID_CPU_RE.fullmatch(self.cpu_limit) or float(self.cpu_limit) <= 0:
            raise ValueError(f"Invalid Docker cpu_limit: {self.cpu_limit!r}")
        if self.pids_limit < 8 or self.pids_limit > 4096:
            raise ValueError(f"Invalid Docker pids_limit ({self.pids_limit}); must be between 8 and 4096.")
        if self.network_mode != "none":
            raise ValueError("DockerSandboxConfig only permits network_mode='none'.")
        if not _VALID_USER_RE.fullmatch(self.user) or self.user.startswith("-"):
            raise ValueError(f"Invalid Docker user specification: {self.user!r}")
        if not _VALID_BIN_RE.fullmatch(self.docker_bin) or self.docker_bin.startswith("-"):
            raise ValueError(f"Invalid Docker binary path: {self.docker_bin!r}")


def validate_docker_workspace_mount(
    workspace: Path,
    *,
    private_dir: Path | None = None,
) -> Path:
    """Ensure only a safe, concrete project workspace directory is bind-mounted into Docker."""
    resolved = workspace.resolve()
    if not resolved.is_dir():
        raise FileNotFoundError(f"Workspace directory not found: {workspace}")
    if resolved == resolved.parent:
        raise PermissionError(f"Refusing to mount filesystem root '{resolved}' into Docker sandbox.")
    home = Path.home().resolve()
    if resolved == home:
        raise PermissionError(f"Refusing to mount user home directory '{resolved}' into Docker sandbox.")
    if private_dir is not None:
        priv = private_dir.resolve()
        if resolved == priv or priv in resolved.parents or resolved in priv.parents:
            raise PermissionError(
                f"Refusing to mount path '{resolved}' that overlaps agent private state directory '{priv}'."
            )
    ws_str = str(resolved)
    if any(ch in ws_str for ch in (",", "\n", "\r", "\x00")):
        raise ValueError(
            f"Workspace path '{ws_str}' contains characters unsafe for Docker --mount syntax."
        )
    return resolved


async def _read_bounded_stream(stream: Any, limit_bytes: int) -> tuple[bytes, bool]:
    """Read stdout/stderr incrementally up to limit_bytes to avoid host OOM on runaway container logs."""
    if stream is None:
        return b"", False
    buf = bytearray()
    truncated = False
    while True:
        chunk = await stream.read(16_384)
        if not chunk:
            break
        remaining = limit_bytes - len(buf)
        if remaining > 0:
            buf.extend(chunk[:remaining])
        if len(chunk) > remaining:
            truncated = True
    return bytes(buf), truncated


class DockerSandboxRunner:
    """Executes shell commands inside an ephemeral, networkless, non-root Docker container."""

    mode: SandboxMode = "docker"

    def __init__(
        self,
        config: DockerSandboxConfig | None = None,
        *,
        private_dir: Path | None = None,
        exec_fn: SubprocessExecFn | None = None,
        env_provider: Callable[[], dict[str, str]] | None = None,
    ) -> None:
        self.config = config or DockerSandboxConfig()
        self.private_dir = private_dir.resolve() if private_dir is not None else None
        self._exec_fn: SubprocessExecFn = exec_fn or asyncio.create_subprocess_exec
        self._env_provider = env_provider

    def _docker_cli_env(self) -> dict[str, str]:
        if self._env_provider is not None:
            return self._env_provider()
        from .tools import scrub_subprocess_env

        return scrub_subprocess_env()

    def build_docker_command(
        self,
        command: str,
        *,
        workspace: Path,
        container_name: str,
    ) -> list[str]:
        safe_ws = validate_docker_workspace_mount(workspace, private_dir=self.private_dir)
        cfg = self.config
        argv: list[str] = [
            cfg.docker_bin,
            "run",
            "--rm",
            "--init",
            "--name",
            container_name,
            "--network",
            cfg.network_mode,
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges:true",
        ]
        if cfg.read_only_root:
            argv.extend(["--read-only", "--tmpfs", "/tmp:rw,noexec,nosuid,size=64m"])
        argv.extend(
            [
                "--memory",
                cfg.memory_limit,
                "--cpus",
                cfg.cpu_limit,
                "--pids-limit",
                str(cfg.pids_limit),
                "--user",
                cfg.user,
                "--mount",
                f"type=bind,source={safe_ws},target=/workspace",
                "--workdir",
                "/workspace",
                "--env",
                "HOME=/tmp",
                "--env",
                "PYTHONDONTWRITEBYTECODE=1",
                cfg.image,
                "sh",
                "-c",
                command,
            ]
        )
        return argv

    async def _force_remove_container(self, container_name: str) -> None:
        try:
            proc = await self._exec_fn(
                self.config.docker_bin,
                "rm",
                "-f",
                container_name,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
                env=self._docker_cli_env(),
            )
            await asyncio.wait_for(proc.wait(), timeout=DOCKER_CLEANUP_TIMEOUT_SECONDS)
        except Exception:
            pass

    async def run(
        self,
        command: str,
        *,
        workspace: Path,
        timeout_seconds: int,
    ) -> ShellRunResult:
        container_name = f"pa-sbx-{uuid4().hex[:12]}"
        argv = self.build_docker_command(
            command,
            workspace=workspace,
            container_name=container_name,
        )
        try:
            proc = await self._exec_fn(
                *argv,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                env=self._docker_cli_env(),
            )
        except FileNotFoundError as exc:
            raise RuntimeError(
                f"Docker CLI ('{self.config.docker_bin}') not found on PATH; "
                "install Docker Desktop / Engine or run with --sandbox host."
            ) from exc

        try:
            async with asyncio.timeout(max(1, timeout_seconds)):
                raw_out, was_capped = await _read_bounded_stream(proc.stdout, MAX_DOCKER_RAW_BYTES)
                exit_code = await proc.wait()
        except (TimeoutError, asyncio.CancelledError) as exc:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            await self._force_remove_container(container_name)
            try:
                await asyncio.wait_for(proc.wait(), timeout=2.0)
            except Exception:
                pass
            if isinstance(exc, asyncio.CancelledError):
                raise
            return ShellRunResult(exit_code=None, output="", timed_out=True)

        decoded = raw_out.decode("utf-8", errors="replace").strip()
        if was_capped:
            decoded += "\n... [container output capped at 2 MiB]"
        return ShellRunResult(exit_code=exit_code, output=decoded, timed_out=False)


def describe_docker_command(argv: Sequence[str]) -> str:
    return " ".join(argv)
