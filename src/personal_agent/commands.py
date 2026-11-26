from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Literal

from rich.markup import escape as escape_markup

from .daemon import (
    ApprovalStatus,
    IllegalApprovalTransitionError,
    TaskResumeApprovalExecutor,
    probe_daemon_lock,
)
from .mail import MailSendApprovalExecutor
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
    output_markup: bool = True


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

    def prompt_name_conflict(self, name: str) -> str | None:
        command = self.resolve(name)
        if command is not None:
            return f"/{command.name}"
        if name.lower().lstrip("/").startswith("skill:"):
            return "/skill:<name>"
        return None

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
            return CommandResult(output=str(exc), is_error=True, output_markup=False)
        return CommandResult(
            output=f"已恢复会话 {record.id}（{record.title or '未命名'}，共 {len(messages)} 条消息）",
            action="reload_transcript",
            payload=messages,
            output_markup=False,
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
        tools = runtime.list_tools_with_tiers()
        if not tools:
            return CommandResult(output="当前会话未注册任何工具。")
        lines = ["[bold #a7f3f0]当前已注册工具（含权限分级）[/]"]
        for name, tier, desc in tools:
            first_line = desc.splitlines()[0] if desc else ""
            lines.append(f"  [#9cffb1]{name:<20}[/] [#667085][{tier:<15}][/]  [#aab4c2]{first_line}[/]")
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
        if diag["extensions_health"]:
            for eh in diag["extensions_health"]:
                mark = "[#9cffb1]ok[/]" if eh.ok else "[#ff4f4f]err[/]"
                lines.append(f"  [#667085]ext:{eh.kind:<7}[/] {eh.name} -> {mark} ({eh.detail})")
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

    async def _attach(runtime: AgentRuntime, args: str) -> CommandResult:
        if not args:
            return CommandResult(output="用法：/attach <文件路径>", is_error=True)
        try:
            rec = await asyncio.to_thread(runtime.attach_file, args)
        except Exception as exc:
            return CommandResult(output=f"挂载附件失败：{exc}", is_error=True)
        return CommandResult(
            output=(
                f"已挂载附件 [#a7f3f0]{rec.filename}[/] v{rec.version} "
                f"(binding={rec.id}, artifact={rec.artifact_id}, {rec.size_bytes}B)"
            )
        )

    async def _files(runtime: AgentRuntime, args: str) -> CommandResult:
        show_all = args.strip().lower() == "all"
        records = await asyncio.to_thread(runtime.list_attached_files, active_only=not show_all)
        if not records:
            return CommandResult(output="当前会话没有已挂载的附件（使用 /attach <路径> 挂载）。")
        lines = ["[bold #a7f3f0]当前会话附件列表[/]"]
        for r in records:
            badge = "[#9cffb1]active[/]" if r.status == "active" else "[#ff4f4f]revoked[/]"
            lines.append(
                f"  {badge}  {r.filename} v{r.version}  [#667085]id={r.id} · art={r.artifact_id} · {r.size_bytes}B[/]"
            )
        return CommandResult(output="\n".join(lines))

    async def _revoke(runtime: AgentRuntime, args: str) -> CommandResult:
        if not args:
            return CommandResult(output="用法：/revoke <binding_id | artifact_id | 文件名>", is_error=True)
        try:
            revoked = await asyncio.to_thread(runtime.revoke_files, args)
        except Exception as exc:
            return CommandResult(output=f"撤销附件失败：{exc}", is_error=True)
        latest = revoked[0]
        ver_note = f"（共 {len(revoked)} 个版本）" if len(revoked) > 1 else f" v{latest.version}"
        return CommandResult(
            output=(
                f"已撤销附件 [#ff4f4f]{latest.filename}[/]{ver_note} "
                f"(binding={latest.id}, artifact={latest.artifact_id})，后续轮次与账本检索将不再暴露该文件内容。"
            )
        )

    async def _memory(runtime: AgentRuntime, args: str) -> CommandResult:
        if args.startswith("add "):
            pref = args[4:].strip()
            if not pref:
                return CommandResult(output="用法：/memory add <长期偏好>", is_error=True)
            bullet = await asyncio.to_thread(runtime.add_memory_preference, pref)
            return CommandResult(output=f"已写入 MEMORY.md：{bullet}")
        if args:
            return CommandResult(output="用法：/memory 或 /memory add <长期偏好>", is_error=True)
        content = await asyncio.to_thread(runtime.read_memory_preferences)
        if not content:
            return CommandResult(
                output=f"MEMORY.md 尚无记录（{runtime.paths.memory_md_path}），可用 /memory add <偏好> 添加。"
            )
        return CommandResult(output=f"[bold #a7f3f0]常驻偏好（MEMORY.md）[/]\n{content}")

    async def _checkpoint(runtime: AgentRuntime, args: str) -> CommandResult:
        if not args:
            cp = await asyncio.to_thread(runtime.get_active_checkpoint)
            if cp is None:
                return CommandResult(
                    output="当前未绑定任务检查点（用法：/checkpoint <task_id> 或 /checkpoint save <task_id> <goal>）。"
                )
            lines = [
                f"[bold #a7f3f0]当前任务检查点：{cp.task_id} (v{cp.version})[/]",
                f"  [#667085]goal[/]  {cp.goal}",
            ]
            for item in cp.confirmed_progress:
                lines.append(f"  [#9cffb1]✔[/] {item.text}")
            for item in cp.blockers:
                lines.append(f"  [#ff4f4f]![/] {item.text}")
            for item in cp.next_steps:
                lines.append(f"  [#a7f3f0]→[/] {item.text}")
            return CommandResult(output="\n".join(lines))
        if args.startswith("save "):
            rest = args[5:].strip().split(maxsplit=1)
            if len(rest) < 2:
                return CommandResult(output="用法：/checkpoint save <task_id> <目标描述>", is_error=True)
            task_id, goal = rest[0], rest[1]
            cp = await asyncio.to_thread(
                runtime.save_task_checkpoint, task_id=task_id, goal=goal,
                confirmed_progress=None, blockers=None, next_steps=None,
            )
            return CommandResult(output=f"已保存任务检查点 {cp.task_id} v{cp.version}：{cp.goal}")
        task_id = args.strip().split()[0]
        runtime.set_active_task(task_id)
        cp = await asyncio.to_thread(runtime.get_active_checkpoint, task_id)
        if cp is None:
            return CommandResult(output=f"已切换到任务 {task_id}（暂无已保存检查点）。")
        return CommandResult(output=f"已切换到任务检查点 {cp.task_id} v{cp.version}：{cp.goal}")

    async def _search(runtime: AgentRuntime, args: str) -> CommandResult:
        if not args:
            return CommandResult(output="用法：/search <关键词、错误码或语义查询>", is_error=True)
        hits = await asyncio.to_thread(runtime.recall_three_way, args, limit=8)
        if not hits:
            return CommandResult(output=f"未在账本中检索到匹配：{args}")
        lines = [f"[bold #a7f3f0]三路账本召回结果（{len(hits)} 条）[/]"]
        for h in hits:
            ch = "+".join(h.channels)
            lines.append(
                f"  [#9cffb1]{h.message_id}[/]  [#a7f3f0][{ch}][/]  "
                f"[#667085]{h.session_id} #{h.seq} ({h.role})[/]  {h.preview}"
            )
        return CommandResult(output="\n".join(lines))

    async def _topics(runtime: AgentRuntime, args: str) -> CommandResult:
        clean = args.strip()
        if clean.lower() == "distill":
            receipts = await asyncio.to_thread(runtime.distill_pending_memory)
            total_facts = sum(r.facts_committed for r in receipts)
            return CommandResult(
                output=f"后台语义提炼完成：处理 {len(receipts)} 个任务，提交 {total_facts} 条新语义事实。"
            )
        topic_filter = clean.lower() if clean else None
        facts = await asyncio.to_thread(runtime.list_semantic_facts, topic=topic_filter, limit=30)
        if not facts:
            hint = f"主题 {topic_filter} 下暂无语义事实" if topic_filter else "暂无已提炼的 topics/ 语义事实"
            return CommandResult(output=f"{hint}（可用 /topics distill 立即执行后台提炼）。")
        lines = [f"[bold #a7f3f0]语义事实（topics/ · {len(facts)} 条）[/]"]
        for f in facts:
            lines.append(
                f"  [#9cffb1]{f.topic:<10}[/]  {f.fact_text}  [#667085]({f.source_msg_id})[/]"
            )
        return CommandResult(output="\n".join(lines))

    async def _mode(runtime: AgentRuntime, args: str) -> CommandResult:
        if not args:
            return CommandResult(
                output=f"当前权限模式：[#a7f3f0]{runtime.permissions.mode}[/]（可选：default / strict / plan）"
            )
        try:
            new_mode = runtime.set_permission_mode(args)
        except Exception as exc:
            return CommandResult(output=str(exc), is_error=True)
        return CommandResult(output=f"已切换权限模式至：[#9cffb1]{new_mode}[/]")

    async def _audit(runtime: AgentRuntime, args: str) -> CommandResult:
        limit = 20
        if args.strip().isdigit():
            limit = max(1, min(int(args.strip()), 100))
        records = await asyncio.to_thread(runtime.store.list_tool_audit, limit=limit)
        if not records:
            return CommandResult(output="暂无工具权限审计记录。")
        lines = [f"[bold #a7f3f0]最近工具权限审计（{len(records)} 条）[/]"]
        for r in records:
            color = "#ff4f4f" if r.decision.startswith("deny") else "#9cffb1"
            lines.append(
                f"  [#667085]{r.created_at}[/]  [{color}]{r.decision:<24}[/]  "
                f"[#a7f3f0]{r.tool_name}[/]  [#aab4c2]{r.args_preview[:60]}[/]"
            )
        return CommandResult(output="\n".join(lines))

    async def _skills(runtime: AgentRuntime, args: str) -> CommandResult:
        clean = args.strip()
        if clean.lower() == "trust":
            runtime.trust_workspace_skills()
            return CommandResult(
                output=(
                    f"已信任当前工作区（{escape_markup(str(runtime.cwd))}），"
                    f"现已加载 {len(runtime.skills_ext.skills)} 个 Skills 与 {len(runtime.skills_ext.prompts)} 个 Prompts。"
                )
            )
        if clean.lower() == "untrust":
            runtime.untrust_workspace_skills()
            return CommandResult(
                output=(
                    f"已取消信任当前工作区，当前仅保留全局 Skills（{len(runtime.skills_ext.skills)} 个）。"
                )
            )
        if clean:
            skill = runtime.skills_ext.get_skill(clean)
            if skill is None:
                return CommandResult(output=f"未找到 Skill：{escape_markup(clean)}", is_error=True)
            lines = [
                f"[bold #a7f3f0]Skill: {escape_markup(skill.name)}[/]  [#667085]({escape_markup(skill.plugin or 'local')})[/]",
                f"  [#667085]desc[/]   {escape_markup(skill.description)}",
                f"  [#667085]path[/]   {escape_markup(str(skill.path))}",
                f"  [#667085]invoke[/] /skill:{escape_markup(skill.name)} [参数]  或由模型按需调用 read_skill",
            ]
            return CommandResult(output="\n".join(lines))
        skills = runtime.skills_ext.skills
        trust_hint = (
            ""
            if runtime.skills_ext.is_workspace_trusted
            else f"\n  [#667085]提示：当前工作区未信任，项目内 skills/ 默认不加载；如需加载请执行 /skills trust。[/]"
        )
        if not skills:
            return CommandResult(
                output=(
                    f"暂无已加载的 Skills。\n"
                    f"  [#667085]全局目录：[/]{escape_markup(str(runtime.paths.skills_dir))}\n"
                    f"  [#667085]项目目录：[/]{escape_markup(str(runtime.cwd / 'skills'))}"
                    f"{trust_hint}"
                )
            )
        lines = [f"[bold #a7f3f0]已加载 Skills（{len(skills)} 个 · 默认仅注入索引，按需展开）[/]"]
        for s in skills:
            lines.append(
                f"  [#9cffb1]{escape_markup(s.name):<20}[/] [#667085][{escape_markup(s.plugin or 'local')}][/]  "
                f"[#aab4c2]{escape_markup(s.description)}[/]"
            )
        if trust_hint:
            lines.append(trust_hint.lstrip("\n"))
        return CommandResult(output="\n".join(lines))

    async def _prompts(runtime: AgentRuntime, args: str) -> CommandResult:
        def _collision_note(name: str) -> str:
            conflict = registry.prompt_name_conflict(name)
            if conflict is None:
                return ""
            return f"[#f59e0b]名称由内置命令 {escape_markup(conflict)} 占用，请重命名模板后调用。[/]"

        clean = args.strip().lstrip("/")
        if clean:
            tpl = runtime.skills_ext.get_prompt(clean)
            if tpl is None:
                return CommandResult(output=f"未找到 Prompt 模板：/{escape_markup(clean)}", is_error=True)
            preview = tpl.content.strip()
            if len(preview) > 400:
                preview = preview[:400] + "\n... [truncated]"
            lines = [
                f"[bold #a7f3f0]Prompt 模板：/{escape_markup(tpl.name)}[/]  [#667085]({escape_markup(tpl.plugin or 'local')})[/]",
                f"  [#667085]desc[/]  {escape_markup(tpl.description)}",
                f"  [#aab4c2]{escape_markup(preview)}[/]",
            ]
            note = _collision_note(tpl.name)
            if note:
                lines.append(f"  {note}")
            return CommandResult(output="\n".join(lines))
        prompts = runtime.skills_ext.prompts
        if not prompts:
            return CommandResult(
                output=(
                    f"暂无已加载的 Prompt 模板。\n"
                    f"  [#667085]可将 .md 模板放入[/] {escape_markup(str(runtime.cwd / 'prompts'))} "
                    f"[#667085]或[/] {escape_markup(str(runtime.paths.prompts_dir))}[#667085]，再执行 /reload。[/]"
                )
            )
        lines = [f"[bold #a7f3f0]已加载 Prompt 模板（{len(prompts)} 个 · 直接输入 /模板名 [参数] 调用）[/]"]
        for p in prompts:
            note = _collision_note(p.name)
            hint = f" {p.argument_hint}" if p.argument_hint and not note else ""
            suffix = f"  {note}" if note else ""
            lines.append(
                f"  [#9cffb1]/{escape_markup(p.name)}{escape_markup(hint)}[/]  "
                f"[#667085]({escape_markup(p.plugin or 'local')})[/]  [#aab4c2]{escape_markup(p.description)}[/]"
                f"{suffix}"
            )
        return CommandResult(output="\n".join(lines))

    async def _mcp(runtime: AgentRuntime, _args: str) -> CommandResult:
        # Never race with an in-flight prompt setup; only initialize when idle.
        if not runtime._extensions_ready and not runtime._prompt_running:
            await runtime.ensure_extensions_setup()
        statuses = runtime.mcp_ext.statuses
        if not statuses:
            if not runtime._extensions_ready and runtime._prompt_running:
                return CommandResult(output="MCP 扩展正在初始化中，请稍后再执行 /mcp 查看。")
            return CommandResult(
                output=(
                    f"未配置 MCP 服务器（配置文件：{escape_markup(str(runtime.paths.mcp_config_path))}）。\n"
                    f"  [#667085]在 mcp.json 中配置 mcpServers 后执行 /reload 即可挂载。[/]"
                )
            )
        lines = [f"[bold #a7f3f0]MCP 服务器状态（{len(statuses)} 个 · 已暴露 {len(runtime.mcp_ext.tools)} 个工具）[/]"]
        for st in statuses:
            color = "#9cffb1" if st.state == "connected" else ("#667085" if st.state == "disabled" else "#ff4f4f")
            tools_note = f"  [{', '.join(st.tool_names[:6])}]" if st.tool_names else ""
            lines.append(
                f"  [{color}]{st.state:<9}[/]  [#a7f3f0]{escape_markup(st.name)}[/] ({st.transport})  "
                f"[#aab4c2]{escape_markup(st.detail)}{escape_markup(tools_note)}[/]"
            )
        return CommandResult(output="\n".join(lines))

    async def _reload(runtime: AgentRuntime, _args: str) -> CommandResult:
        summary = await runtime.reload_extensions()
        lines = [
            (
                f"已重载扩展：Skills={summary['skills']} · Prompts={summary['prompts']} · "
                f"MCP={summary['mcp_connected']}/{summary['mcp_servers']} ({summary['mcp_tools']} tools)"
            )
        ]
        for diag in summary["diagnostics"][:8]:
            lines.append(f"  [#ff4f4f]![/] {escape_markup(diag)}")
        return CommandResult(output="\n".join(lines))

    async def _undo(runtime: AgentRuntime, _args: str) -> CommandResult:
        try:
            entry = await asyncio.to_thread(runtime.undo_last_edit)
        except Exception as exc:
            return CommandResult(output=escape_markup(str(exc)), is_error=True)
        verb = "已恢复" if entry.existed else "已删除新建文件"
        return CommandResult(
            output=(
                f"{verb} [#a7f3f0]{escape_markup(entry.rel_path)}[/] "
                f"[#667085]（回滚 {escape_markup(entry.tool_name)}，剩余可撤销 {runtime.undo_stack.depth} 步）[/]"
            )
        )

    async def _inbox(runtime: AgentRuntime, args: str) -> CommandResult:
        token = args.strip().lower()
        if token in {"read-all", "read", "clear"}:
            count = await asyncio.to_thread(runtime.daemon_store.mark_notifications_read)
            return CommandResult(output=f"[#9cffb1]✔[/] 已将 {count} 条收件箱通知标记为已读。")
        unread_only = token != "all"
        rows = await asyncio.to_thread(
            runtime.daemon_store.list_notifications,
            unread_only=unread_only,
            limit=20,
        )
        if not rows:
            label = "未读通知" if unread_only else "通知记录"
            return CommandResult(output=f"[#667085]收件箱暂无{label}（输入 /inbox all 查看历史）。[/]")
        lines = [f"[bold #a7f3f0]Daemon 收件箱（{'未读' if unread_only else '全部'} · 共 {len(rows)} 条）[/]"]
        for r in rows:
            mark = "[#667085]已读[/]" if r.read_at else "[#f59e0b]未读[/]"
            extra: list[str] = []
            if r.approval_id:
                extra.append(f"approve:{r.approval_id}")
            if r.session_id:
                extra.append(f"session:{r.session_id}")
            if r.artifact_ids:
                extra.append(f"artifacts:{len(r.artifact_ids)}")
            meta = f" [#667085]({' · '.join(extra)})[/]" if extra else ""
            body_preview = " ".join(r.body.split())[:140]
            lines.append(
                f"  {mark} [#a7f3f0]{escape_markup(r.id)}[/] [[#d8dee9]{escape_markup(r.level.value)}[/]] "
                f"[bold #e5e7eb]{escape_markup(r.title)}[/]{meta}"
            )
            if body_preview and body_preview != r.title:
                lines.append(f"      [#aab4c2]{escape_markup(body_preview)}[/]")
        lines.append("  [#667085]提示：/inbox read-all 一键已读 · /resume <session_id> 查看 Router 对话 · /approve 处理待批项[/]")
        return CommandResult(output="\n".join(lines))

    async def _approve(runtime: AgentRuntime, args: str) -> CommandResult:
        parts = args.strip().split(maxsplit=2)
        if not parts or parts[0].lower() == "list":
            await asyncio.to_thread(runtime.daemon_store.expire_stale_approvals)
            rows = await asyncio.to_thread(
                runtime.daemon_store.list_approvals,
                status=ApprovalStatus.PENDING,
                limit=20,
            )
            if not rows:
                return CommandResult(output="[#667085]当前没有待审批项。[/]")
            lines = [f"[bold #f59e0b]待人工审批队列（{len(rows)} 条）[/]"]
            for r in rows:
                sess = f" · session:{r.session_id}" if r.session_id else ""
                exp = f" · expires:{r.expires_at}" if r.expires_at else ""
                lines.append(
                    f"  [#a7f3f0]{escape_markup(r.id)}[/] [[#fde68a]{escape_markup(r.kind)}[/]] "
                    f"[bold #e5e7eb]{escape_markup(r.title)}[/][#667085]{escape_markup(sess)}{escape_markup(exp)}[/]"
                )
                if r.kind == "mail_send" and isinstance(r.payload, dict):
                    to_preview = ", ".join(str(x) for x in r.payload.get("to_addrs", ()))
                    cc_list = [str(x) for x in r.payload.get("cc_addrs", ()) if str(x).strip()]
                    subj_preview = str(r.payload.get("subject", ""))
                    reply_preview = str(r.payload.get("in_reply_to", ""))
                    body_len = len(str(r.payload.get("body_text", "")))
                    meta = f"To: {to_preview}"
                    if cc_list:
                        meta += f" · Cc: {', '.join(cc_list)}"
                    meta += f" · Subject: {subj_preview} · body: {body_len} chars"
                    if reply_preview:
                        meta += f" · In-Reply-To: {reply_preview}"
                    lines.append(f"      [#9cffb1]{escape_markup(meta)}[/]")
                if r.summary:
                    lines.append(f"      [#aab4c2]{escape_markup(' '.join(r.summary.split())[:200])}[/]")
            lines.append("  [#667085]用法：/approve show <id> 查看完整收件人与正文 · /approve yes <id> [备注] · /approve no <id> [原因][/]")
            return CommandResult(output="\n".join(lines))

        verb = parts[0].lower()
        if verb == "show":
            if len(parts) < 2 or not parts[1].strip():
                return CommandResult(output="用法：/approve show <id>", is_error=True)
            aid = parts[1].strip()
            await asyncio.to_thread(runtime.daemon_store.expire_stale_approvals)
            rec = await asyncio.to_thread(runtime.daemon_store.get_approval, aid)
            if rec is None:
                return CommandResult(output=f"未找到审批项：{escape_markup(aid)}", is_error=True)
            lines = [
                f"[bold #f59e0b]审批详情：{escape_markup(rec.id)}[/] [[#fde68a]{escape_markup(rec.kind)}[/]]",
                f"  状态：{escape_markup(rec.status.value)}  ·  标题：{escape_markup(rec.title)}",
                f"  创建：{escape_markup(rec.created_at)}  ·  过期：{escape_markup(rec.expires_at or '(无)')}",
            ]
            if rec.session_id:
                lines.append(f"  会话：{escape_markup(rec.session_id)}")
            if rec.kind == "mail_send" and isinstance(rec.payload, dict):
                to_addrs = ", ".join(str(x) for x in rec.payload.get("to_addrs", ())) or "(none)"
                cc_addrs = ", ".join(str(x) for x in rec.payload.get("cc_addrs", ())) or "(none)"
                refs = " ".join(str(x) for x in rec.payload.get("references", ()))
                lines.extend(
                    [
                        f"  账号：{escape_markup(str(rec.payload.get('account_id', '')))}",
                        f"  To：{escape_markup(to_addrs)}",
                        f"  Cc：{escape_markup(cc_addrs)}",
                        f"  Subject：{escape_markup(str(rec.payload.get('subject', '')))}",
                    ]
                )
                if rec.payload.get("in_reply_to"):
                    lines.append(f"  In-Reply-To：{escape_markup(str(rec.payload.get('in_reply_to')))}")
                if refs:
                    lines.append(f"  References：{escape_markup(refs)}")
                full_body = str(rec.payload.get("body_text", ""))
                lines.extend(
                    [
                        f"  正文全文（{len(full_body)} 字符）：",
                        "  ---",
                        escape_markup(full_body),
                        "  ---",
                    ]
                )
            else:
                import json as _json

                if rec.summary:
                    lines.append(f"  摘要：{escape_markup(rec.summary)}")
                lines.append(f"  载荷：\n{escape_markup(_json.dumps(rec.payload, ensure_ascii=False, indent=2))}")
            lines.append(f"  [#667085]确认执行：/approve yes {escape_markup(rec.id)}  ·  拒绝：/approve no {escape_markup(rec.id)}[/]")
            return CommandResult(output="\n".join(lines))

        if verb not in {"yes", "no", "approve", "reject"} or len(parts) < 2:
            return CommandResult(
                output="用法：/approve [list | show <id> | yes <id> [note] | no <id> [note]]",
                is_error=True,
            )
        approve = verb in {"yes", "approve"}
        approval_id = parts[1].strip()
        note = parts[2].strip() if len(parts) > 2 else ""
        try:
            decided = await asyncio.to_thread(
                runtime.daemon_store.decide_approval,
                approval_id,
                approve=approve,
                note=note,
            )
        except (KeyError, IllegalApprovalTransitionError) as exc:
            return CommandResult(output=f"审批失败：{escape_markup(str(exc))}", is_error=True)

        if not approve:
            return CommandResult(output=f"[#ff4f4f]✖[/] 已拒绝审批项 [#a7f3f0]{escape_markup(decided.id)}[/]。")

        # If daemon is not running separately, execute local `task_resume` or `mail_send` immediately via exact-ID CAS.
        running, _pid = probe_daemon_lock(runtime.paths.daemon_lock_path)
        if not running and decided.kind == "task_resume":
            claimed = await asyncio.to_thread(runtime.daemon_store.claim_approval_for_execution, decided.id)
            if claimed is not None:
                try:
                    exec_res = await TaskResumeApprovalExecutor(runtime.orchestrator_store).execute(claimed)
                    await asyncio.to_thread(
                        runtime.daemon_store.mark_approval_executed,
                        claimed.id,
                        result=exec_res,
                        success=True,
                    )
                    runtime.ensure_orchestrator_running()
                    return CommandResult(
                        output=f"[#9cffb1]✔[/] 已批准并执行 [#a7f3f0]{escape_markup(claimed.id)}[/]：{escape_markup(exec_res)}"
                    )
                except Exception as exc:
                    await asyncio.to_thread(
                        runtime.daemon_store.mark_approval_executed,
                        claimed.id,
                        result=f"{type(exc).__name__}: {exc}",
                        success=False,
                    )
                    return CommandResult(
                        output=f"已批准但执行失败：{escape_markup(str(exc))}",
                        is_error=True,
                    )
        if not running and decided.kind == "mail_send":
            adapters = runtime.get_mail_adapters()
            account_id = str(decided.payload.get("account_id", "")).strip() if isinstance(decided.payload, dict) else ""
            if account_id and account_id in adapters:
                claimed = await asyncio.to_thread(runtime.daemon_store.claim_approval_for_execution, decided.id)
                if claimed is not None:
                    try:
                        exec_res = await MailSendApprovalExecutor(
                            adapters,
                            mail_store=runtime.mail_store,
                        ).execute(claimed)
                        await asyncio.to_thread(
                            runtime.daemon_store.mark_approval_executed,
                            claimed.id,
                            result=exec_res,
                            success=True,
                        )
                        return CommandResult(
                            output=f"[#9cffb1]✔[/] 已批准并发送 [#a7f3f0]{escape_markup(claimed.id)}[/]：{escape_markup(exec_res)}"
                        )
                    except Exception as exc:
                        await asyncio.to_thread(
                            runtime.daemon_store.mark_approval_executed,
                            claimed.id,
                            result=f"{type(exc).__name__}: {exc}",
                            success=False,
                        )
                        return CommandResult(
                            output=f"已批准但发信失败：{escape_markup(str(exc))}",
                            is_error=True,
                        )
        return CommandResult(
            output=f"[#9cffb1]✔[/] 已批准 [#a7f3f0]{escape_markup(decided.id)}[/]（等待常驻 Daemon 消费执行）。"
        )

    async def _mail(runtime: AgentRuntime, args: str) -> CommandResult:
        parts = args.strip().split(maxsplit=1)
        sub = parts[0].lower() if parts else "status"
        rest = parts[1].strip() if len(parts) > 1 else ""
        if sub == "status":
            mail_cfg = runtime.reload_mail_config()
            counts = await asyncio.to_thread(runtime.mail_store.summary_counts)
            accs = mail_cfg.accounts
            acc_lines = (
                [
                    f"    • {escape_markup(a.id)} ({escape_markup(a.email_address)}) [{escape_markup(a.adapter)}, "
                    f"{'enabled' if a.enabled else 'disabled'}]"
                    for a in accs
                ]
                if accs
                else ["    （尚未配置邮箱账号；在 ~/.personal-agent/mail.json 添加 accounts 即可启用）"]
            )
            return CommandResult(
                output="\n".join(
                    [
                        "[bold #a7f3f0]独立邮箱状态 (M5-B)[/]",
                        f"  已同步邮件：{counts['messages']} 封  ·  线程：{counts['threads']}  ·  语义摘要：{counts['digests']}（待处理 {counts['needs_action']}）",
                        f"  配置文件：[bold #e5e7eb]{escape_markup(str(runtime.paths.mail_config_path))}[/]",
                        "  已配置账号：",
                        *acc_lines,
                        "  [#667085]子命令：/mail status | threads | search <关键词> | read <msg_id> | sync[/]",
                    ]
                )
            )
        if sub == "threads":
            threads = await asyncio.to_thread(runtime.mail_store.list_threads, limit=15)
            if not threads:
                return CommandResult(output="[#667085]当前没有已同步的邮件线程。[/]")
            lines = [f"[bold #a7f3f0]最近邮件线程（{len(threads)} 条）[/]"]
            for t in threads:
                parts_str = ", ".join(t.participants[:3])
                lines.append(
                    f"  [#a7f3f0]{escape_markup(t.id)}[/] ({t.message_count}封) "
                    f"[bold #e5e7eb]{escape_markup(t.subject_norm or '(no subject)')}[/] "
                    f"[#667085]· {escape_markup(parts_str)} · {escape_markup(t.last_at)}[/]"
                )
            return CommandResult(output="\n".join(lines))
        if sub == "search":
            if not rest:
                return CommandResult(output="用法：/mail search <关键词>", is_error=True)
            msgs = await asyncio.to_thread(runtime.mail_store.search_messages, rest, limit=15)
            if not msgs:
                return CommandResult(output=f"[#667085]未找到匹配 {escape_markup(rest)!r} 的邮件。[/]")
            lines = [f"[bold #a7f3f0]邮件搜索结果（{len(msgs)} 条）[/]"]
            for m in msgs:
                lines.append(
                    f"  [#a7f3f0]{escape_markup(m.id)}[/] [bold #e5e7eb]{escape_markup(m.subject or '(no subject)')}[/] "
                    f"[#667085]· {escape_markup(m.from_addr)} · {escape_markup(m.received_at)}[/]"
                )
                if m.snippet:
                    lines.append(f"      [#aab4c2]{escape_markup(m.snippet[:140])}[/]")
            return CommandResult(output="\n".join(lines))
        if sub == "read":
            if not rest:
                return CommandResult(output="用法：/mail read <message_id>", is_error=True)
            msg = await asyncio.to_thread(runtime.mail_store.get_message, rest)
            if msg is None:
                return CommandResult(output=f"未找到邮件：{escape_markup(rest)}", is_error=True)
            body = await asyncio.to_thread(runtime.mail_store.get_message_body, msg.id, max_chars=2000)
            att_info = (
                f"  附件：{', '.join(f'{a.filename} ({a.size}B)' for a in msg.attachments)}"
                if msg.attachments
                else "  附件：无"
            )
            return CommandResult(
                output="\n".join(
                    [
                        f"[bold #a7f3f0]{escape_markup(msg.subject or '(no subject)')}[/] [#667085]({escape_markup(msg.id)})[/]",
                        f"  From: {escape_markup(msg.from_addr)}  ·  Date: {escape_markup(msg.received_at)}",
                        f"  Thread: {escape_markup(msg.thread_id)}",
                        escape_markup(att_info),
                        "",
                        escape_markup(body or "(空正文)"),
                    ]
                )
            )
        if sub == "sync":
            adapters = runtime.get_mail_adapters()
            if not adapters:
                return CommandResult(
                    output="未配置已启用的邮箱账号（请先在 ~/.personal-agent/mail.json 配置 accounts）。",
                    is_error=True,
                )
            total = 0
            errors: list[str] = []
            for acc_id, adapter in adapters.items():
                try:
                    synced = await adapter.sync_and_enqueue(runtime.mail_store, runtime.daemon_store.enqueue_event)
                    total += len(synced)
                except Exception as exc:
                    errors.append(f"{acc_id}: {exc}")
            if errors:
                return CommandResult(
                    output=f"同步新增 {total} 封邮件，但部分账号失败：{escape_markup('; '.join(errors))}",
                    is_error=True,
                )
            return CommandResult(output=f"[#9cffb1]✔[/] 邮箱同步完成，新增入库并入队 {total} 封邮件。")
        return CommandResult(
            output="用法：/mail [status | threads | search <query> | read <msg_id> | sync]",
            is_error=True,
        )

    async def _router(runtime: AgentRuntime, args: str) -> CommandResult:
        sub = args.strip().lower()
        if sub in {"", "status"}:
            running, pid = probe_daemon_lock(runtime.paths.daemon_lock_path)
            counts = await asyncio.to_thread(runtime.daemon_store.summary_counts)
            lock_label = f"[#9cffb1]running (pid={pid})[/]" if running else "[#667085]stopped[/]"
            pause_label = "[#f59e0b]paused[/]" if counts["router_paused"] else "[#9cffb1]active[/]"
            sid = counts["router_session_id"] or "(尚未创建)"
            return CommandResult(
                output="\n".join(
                    [
                        "[bold #a7f3f0]Daemon / Router 状态[/]",
                        f"  守护进程：{lock_label}  ·  路由开关：{pause_label}",
                        f"  专属会话：[bold #e5e7eb]{escape_markup(sid)}[/]",
                        f"  队列积压：{counts['pending_events']} pending / {counts['dead_events']} dead  ·  Cron：{counts['cron_enabled']} 启用",
                        f"  未读通知：{counts['unread_notifications']}  ·  待审批：{counts['pending_approvals']}",
                        "  [#667085]子命令：/router start | pause | resume | reset  ·  独立启动：personal-agent --daemon[/]",
                    ]
                )
            )
        if sub in {"pause", "stop"}:
            await asyncio.to_thread(runtime.daemon_store.set_state, "router_paused", "1")
            return CommandResult(output="[#f59e0b]⏸[/] 已暂停 Daemon 事件路由（队列事件将继续安全持久化，输入 /router start 恢复）。")
        if sub == "start":
            await asyncio.to_thread(runtime.daemon_store.set_state, "router_paused", "0")
            return CommandResult(output="[#9cffb1]▶[/] 已恢复 Daemon 事件路由。")
        if sub == "reset":
            await asyncio.to_thread(runtime.daemon_store.set_state, "router_session_id", "")
            return CommandResult(
                output="[#9cffb1]✔[/] 已重置 Router 对话窗口绑定（下次事件将开启全新干净的 ses_router；历史会话与队列均保留）。"
            )
        if sub == "resume":
            sid = await asyncio.to_thread(runtime.daemon_store.get_state, "router_session_id")
            if not sid:
                return CommandResult(output="尚无已创建的 Router 会话。", is_error=True)
            try:
                record, messages = await runtime.resume_session(sid)
            except KeyError:
                return CommandResult(output=f"未找到 Router 会话：{escape_markup(sid)}", is_error=True)
            return CommandResult(
                output=(
                    f"[#9cffb1]✔[/] 已切换到 Router 专属会话 [#a7f3f0]{escape_markup(record.id)}[/]（共 {len(messages)} 条消息）。\n"
                    "[#f59e0b]⚠ 已锁定低权 router 角色（禁用文件读写/Shell/账本检索，防止不可信事件提权；输入 /new 可回到常规会话）。[/]"
                ),
                action="reload_transcript",
                payload=messages,
            )
        return CommandResult(output="用法：/router [status | start | pause | resume | reset]", is_error=True)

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
    registry.register(SlashCommand("skills", "/skills [name]", "查看已加载的 SKILL.md 索引与详情", _skills))
    registry.register(SlashCommand("prompts", "/prompts [name]", "查看已加载的 Markdown Prompt 模板", _prompts))
    registry.register(SlashCommand("mcp", "/mcp", "查看本地/远程 MCP 服务器连接与暴露工具", _mcp))
    registry.register(SlashCommand("reload", "/reload", "热重载 Skills、Prompt 模板与 MCP 服务器连接", _reload))
    registry.register(SlashCommand("system", "/system", "只读查看当前 System Prompt", _system))
    registry.register(SlashCommand("attach", "/attach <path>", "挂载本地文件到 BlobStore 并绑定当前会话", _attach))
    registry.register(SlashCommand("files", "/files [all]", "查看当前会话挂载的附件及状态", _files))
    registry.register(SlashCommand("revoke", "/revoke <ref>", "主动撤销附件（后续上下文移除且禁止读取）", _revoke))
    registry.register(SlashCommand("memory", "/memory [add <text>]", "查看或追加 MEMORY.md 长期偏好", _memory))
    registry.register(SlashCommand("checkpoint", "/checkpoint [task_id]", "查看、切换或保存跨会话任务检查点", _checkpoint))
    registry.register(SlashCommand("search", "/search <query>", "通过 FTS5 + 向量 + 联想图三路召回历史账本", _search))
    registry.register(SlashCommand("topics", "/topics [distill|<topic>]", "查看或触发后台提炼 topics/ 语义事实", _topics))
    registry.register(SlashCommand("mode", "/mode [default|strict|plan]", "查看或切换工具权限模式", _mode))
    registry.register(SlashCommand("undo", "/undo", "回滚当前会话最近一次 write/edit 文件修改", _undo))
    registry.register(SlashCommand("audit", "/audit [limit]", "查看最近工具调用权限审计日志", _audit))
    registry.register(SlashCommand("inbox", "/inbox [all|read-all]", "查看 Daemon 收件箱通知与简报", _inbox))
    registry.register(SlashCommand("approve", "/approve [list|show <id>|yes <id>|no <id>]", "查看完整待审批内容并人工批准/拒绝", _approve))
    registry.register(SlashCommand("mail", "/mail [status|threads|search|read|sync]", "查看、搜索、阅读或手动同步独立邮箱", _mail))
    registry.register(SlashCommand("router", "/router [status|start|pause|resume|reset]", "查看或控制常驻 Daemon 与专属 Router 会话", _router))
    registry.register(SlashCommand("health", "/health", "查看 Runtime 超时、有界队列、故障转移与扩展状态", _health))
    registry.register(SlashCommand("clear", "/clear", "清空当前对话并开启新会话", _clear))
    registry.register(SlashCommand("help", "/help", "显示命令列表与快捷键", _help, aliases=("hotkeys",)))
    registry.register(SlashCommand("quit", "/quit", "退出程序", _quit, aliases=("exit",)))

    return registry
