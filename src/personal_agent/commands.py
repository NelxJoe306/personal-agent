from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Literal

from .runtime import AgentRuntime

CommandAction = Literal[
    "none",
    "open_setup",
    "open_model_picker",
    "open_resume_picker",
    "clear_transcript",
    "reload_transcript",
    "quit",
]


@dataclass(frozen=True, slots=True)
class CommandResult:
    handled: bool = True
    output: str = ""
    action: CommandAction = "none"
    payload: Any = None
    is_error: bool = False


CommandHandler = Callable[[AgentRuntime, str], Awaitable[CommandResult]]


@dataclass(frozen=True, slots=True)
class SlashCommand:
    name: str
    usage: str
    description: str
    handler: CommandHandler
    aliases: tuple[str, ...] = field(default_factory=tuple)


class CommandRegistry:
    """Decoupled slash-command registry shared by TUI and future clients."""

    def __init__(self) -> None:
        self._commands: dict[str, SlashCommand] = {}
        self._aliases: dict[str, str] = {}

    def register(self, command: SlashCommand) -> None:
        key = command.name.lower().lstrip("/")
        self._commands[key] = command
        for alias in command.aliases:
            self._aliases[alias.lower().lstrip("/")] = key

    def all_commands(self) -> list[SlashCommand]:
        return list(self._commands.values())

    def resolve(self, name: str) -> SlashCommand | None:
        key = name.lower().lstrip("/")
        target = self._aliases.get(key, key)
        return self._commands.get(target)

    def suggest(self, raw_input: str, *, limit: int = 8) -> list[SlashCommand]:
        text = raw_input.strip()
        if not text.startswith("/"):
            return []
        token = text[1:].split(maxsplit=1)[0].lower() if len(text) > 1 else ""
        if not token:
            return self.all_commands()[:limit]
        starts = [c for c in self._commands.values() if c.name.startswith(token)]
        contains = [
            c
            for c in self._commands.values()
            if token in c.name and c not in starts
        ]
        return (starts + contains)[:limit]

    async def execute(self, runtime: AgentRuntime, raw_input: str) -> CommandResult:
        stripped = raw_input.strip()
        if not stripped.startswith("/"):
            return CommandResult(handled=False)
        parts = stripped[1:].split(maxsplit=1)
        if not parts:
            return CommandResult(handled=True, output="输入 /help 查看可用命令。", is_error=True)
        cmd_name = parts[0].lower()
        args = parts[1].strip() if len(parts) > 1 else ""
        command = self.resolve(cmd_name)
        if command is None:
            return CommandResult(
                handled=True,
                output=f"未知命令：/{cmd_name}（输入 /help 查看可用命令）",
                is_error=True,
            )
        return await command.handler(runtime, args)


def create_default_command_registry() -> CommandRegistry:
    registry = CommandRegistry()

    async def _setup(_runtime: AgentRuntime, _args: str) -> CommandResult:
        return CommandResult(action="open_setup")

    async def _model(runtime: AgentRuntime, args: str) -> CommandResult:
        if not args:
            return CommandResult(action="open_model_picker")
        parts = args.split()
        if len(parts) > 2:
            return CommandResult(output="用法：/model [name] [thinking]", is_error=True)
        profile_name = parts[0]
        thinking = parts[1] if len(parts) > 1 else None
        try:
            await runtime.select_profile(profile_name, thinking_level=thinking)
        except Exception as exc:
            return CommandResult(output=f"切换模型失败：{exc}", is_error=True)
        return CommandResult(output=f"已切换至 {runtime.active_label}")

    async def _new(runtime: AgentRuntime, args: str) -> CommandResult:
        record = await runtime.new_session(title=args)
        label = f"（{record.title}）" if record.title else ""
        return CommandResult(
            output=f"已新建会话 {record.id}{label}",
            action="clear_transcript",
        )

    async def _resume(runtime: AgentRuntime, args: str) -> CommandResult:
        if not args:
            return CommandResult(action="open_resume_picker")
        try:
            record, messages = await runtime.resume_session(args)
        except Exception as exc:
            return CommandResult(output=str(exc), is_error=True)
        return CommandResult(
            output=f"已恢复会话 {record.id}（{record.title or '未命名'}，共 {len(messages)} 条消息）",
            action="reload_transcript",
            payload=messages,
        )

    async def _name(runtime: AgentRuntime, args: str) -> CommandResult:
        if not args:
            return CommandResult(output="用法：/name <新会话标题>", is_error=True)
        record = runtime.rename_session(args)
        return CommandResult(output=f"会话已重命名为：{record.title}")

    async def _session(runtime: AgentRuntime, _args: str) -> CommandResult:
        stats = runtime.get_stats()
        resolved_note = (
            f"  (API 返回: {stats.resolved_model})"
            if stats.resolved_model and stats.resolved_model != stats.model
            else ""
        )
        lines = [
            f"[#667085]session[/]   [#a7f3f0]{stats.session_id}[/]  ({stats.title})",
            f"[#667085]model[/]     [#9cffb1]{stats.provider}/{stats.model}[/]{resolved_note}  thinking={stats.thinking_level}",
            f"[#667085]messages[/]  {stats.message_count} 条  ·  估算 ~{stats.estimated_tokens} tokens",
            f"[#667085]calls[/]     {stats.model_calls} 次  ·  累计耗时 {stats.total_duration_ms} ms",
            f"[#667085]cwd[/]       {stats.cwd}",
            f"[#667085]db[/]        {stats.database_path}",
            f"[#667085]config[/]    {stats.config_path}",
        ]
        return CommandResult(output="\n".join(lines))

    async def _models(runtime: AgentRuntime, _args: str) -> CommandResult:
        try:
            models = await runtime.fetch_available_models()
        except Exception as exc:
            return CommandResult(output=f"从 API 拉取模型列表失败：{exc}", is_error=True)
        if not models:
            return CommandResult(output="API 返回了空的模型列表。")
        preview = models[:30]
        lines = [f"[bold #a7f3f0]API 可用模型（共 {len(models)} 个）[/]"]
        lines.extend(f"  [#9cffb1]•[/] {m}" for m in preview)
        if len(models) > len(preview):
            lines.append(f"  [#667085]... 其余 {len(models) - len(preview)} 个可在 /setup 中拉取查看[/]")
        return CommandResult(output="\n".join(lines))

    async def _tools(runtime: AgentRuntime, _args: str) -> CommandResult:
        tools = runtime.list_tools()
        if not tools:
            return CommandResult(output="当前会话未注册任何工具。")
        lines = ["[bold #a7f3f0]当前已注册工具[/]"]
        for name, desc in tools:
            first_line = desc.splitlines()[0] if desc else ""
            lines.append(f"  [#9cffb1]{name:<10}[/]  [#aab4c2]{first_line}[/]")
        return CommandResult(output="\n".join(lines))

    async def _system(runtime: AgentRuntime, _args: str) -> CommandResult:
        return CommandResult(
            output=f"[bold #a7f3f0]当前 System Prompt（只读）[/]\n{runtime.effective_system_prompt()}"
        )

    async def _health(runtime: AgentRuntime, _args: str) -> CommandResult:
        diag = await asyncio.to_thread(runtime.runtime_diagnostics)
        t = diag["timeouts"]
        q = diag["queue"]
        lines = [
            "[bold #a7f3f0]Runtime 韧性与健康诊断[/]",
            f"  [#667085]timeouts[/]    model={t.model_request_timeout}s · tool={t.tool_execution_timeout}s · run={t.run_timeout}s · shutdown={t.shutdown_grace_timeout}s",
            f"  [#667085]queue[/]       pending={q['pending']}/{q['max_pending']} · batch={q['batch_size']} · rejected={q['rejected']} · processed={q['processed']}",
        ]
        if diag["recovery_notice"]:
            lines.append(f"  [#ff4f4f]recovery[/]    {diag['recovery_notice']}")
        if diag["provider_health"]:
            for th in diag["provider_health"]:
                state = f"cooldown {th.cooldown_remaining_s}s" if th.in_cooldown else "healthy"
                lines.append(f"  [#667085]provider[/]    {th.name} ({th.model}) -> {state}, failures={th.failure_count}")
        if diag["skipped_fallbacks"]:
            for fb_name, reason in diag["skipped_fallbacks"]:
                lines.append(f"  [#ff4f4f]fallback[/]    {fb_name} skipped: {reason}")
        if diag["extension_lock_recovery"]:
            lines.append(f"  [#ff4f4f]ext-lock[/]    {diag['extension_lock_recovery']}")
        if diag["extension_lock_error"]:
            lines.append(f"  [#ff4f4f]ext-locks[/]   error: {diag['extension_lock_error']}")
        else:
            lock_checks = diag["extension_lock_checks"]
            if lock_checks:
                ok_count = sum(1 for c in lock_checks if c.ok)
                lines.append(f"  [#667085]ext-locks[/]   {ok_count}/{len(lock_checks)} verified")
                for c in lock_checks:
                    if not c.ok:
                        lines.append(f"    [#ff4f4f]✖[/] {c.name}: {c.detail}")
            else:
                lines.append("  [#667085]ext-locks[/]   0 local extensions locked")
        return CommandResult(output="\n".join(lines))

    async def _clear(runtime: AgentRuntime, _args: str) -> CommandResult:
        record = await runtime.new_session()
        return CommandResult(
            output=f"上下文已清空，切换到新会话 {record.id}。",
            action="clear_transcript",
        )

    async def _help(_runtime: AgentRuntime, _args: str) -> CommandResult:
        lines = ["[bold #a7f3f0]可用斜杠命令[/]"]
        for cmd in registry.all_commands():
            lines.append(f"  [#a7f3f0]{cmd.usage:<24}[/]  [#aab4c2]{cmd.description}[/]")
        lines.append("  [#667085]快捷键：F2 配置模型 · Ctrl+L 清空会话 · Esc 中断生成 · Ctrl+C 退出[/]")
        return CommandResult(output="\n".join(lines))

    async def _quit(_runtime: AgentRuntime, _args: str) -> CommandResult:
        return CommandResult(action="quit")

    registry.register(SlashCommand("setup", "/setup", "新增或编辑模型 Profile（含 Magpie 网关）", _setup, aliases=("config",)))
    registry.register(SlashCommand("model", "/model [name] [thinking]", "切换已保存的模型 Profile 与推理强度", _model))
    registry.register(SlashCommand("models", "/models", "从当前 Provider API 实时拉取可用模型列表", _models))
    registry.register(SlashCommand("new", "/new [title]", "新建持久化会话并清空当前视图", _new))
    registry.register(SlashCommand("resume", "/resume [session_id]", "浏览并恢复 SQLite 中的历史会话", _resume))
    registry.register(SlashCommand("name", "/name <title>", "重命名当前会话", _name))
    registry.register(SlashCommand("session", "/session", "查看当前会话统计、Token 估算与存储路径", _session, aliases=("status",)))
    registry.register(SlashCommand("tools", "/tools", "列出当前会话可用工具", _tools))
    registry.register(SlashCommand("system", "/system", "只读查看当前 System Prompt", _system))
    registry.register(SlashCommand("health", "/health", "查看 Runtime 超时、有界队列、故障转移与扩展哈希状态", _health))
    registry.register(SlashCommand("clear", "/clear", "清空当前对话并开启新会话", _clear))
    registry.register(SlashCommand("help", "/help", "显示命令列表与快捷键", _help, aliases=("hotkeys",)))
    registry.register(SlashCommand("quit", "/quit", "退出程序", _quit, aliases=("exit",)))

    return registry
