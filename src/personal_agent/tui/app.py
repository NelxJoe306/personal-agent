from __future__ import annotations

import asyncio
import json
import time
from itertools import islice, zip_longest
from typing import Any

from pi_python import AssistantMessage, Event, Message, TextContent, ToolResultMessage, UserMessage
from rich.markup import escape as escape_markup
from rich.text import Text
from textual import events, work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.timer import Timer
from textual.widgets import Collapsible, Input, Markdown, Static

from ..commands import CommandRegistry, create_default_command_registry
from ..config import ModelProfile, ThinkingLevel
from ..permissions import ApprovalOutcome, ApprovalRequest
from ..runtime import AgentRuntime, PlanItem
from .pickers import ModelPickerModal, ResumeSessionModal
from .setup_modal import SetupModal


_SPINNER_FRAMES = ("⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏")


class PersonalAgentApp(App[None]):
    TITLE = "Personal Agent"
    BINDINGS = [
        Binding("f2", "open_setup", "Setup"),
        Binding("ctrl+t", "toggle_thinking", "Thinking"),
        Binding("ctrl+o", "toggle_tool_card", "Tool"),
        Binding("ctrl+l", "clear_chat", "Clear"),
        Binding("escape", "abort_run", "Abort"),
        Binding("ctrl+c", "quit_or_abort", "Quit"),
    ]

    DEFAULT_CSS = """
    Screen {
        background: #000000;
        color: #d8dee9;
        layout: vertical;
    }

    #top-bar {
        height: 1;
        padding: 0 2;
        background: #000000;
        border-bottom: solid #141922;
        color: #d8dee9;
    }
    #top-brand {
        width: auto;
        color: #a7f3f0;
        text-style: bold;
    }
    #top-model {
        width: 1fr;
        text-align: right;
        color: #667085;
    }

    #transcript {
        height: 1fr;
        background: #000000;
        padding: 1 2;
        overflow-y: auto;
        scrollbar-background: #000000;
        scrollbar-color: #2d3748;
        scrollbar-color-hover: #6ea6a0;
        scrollbar-color-active: #a7f3f0;
        scrollbar-size: 1 1;
    }

    #welcome-card {
        margin: 0 0 1 0;
        padding: 1 2;
        background: #000000;
        border-left: thick #a7f3f0;
        color: #d8dee9;
    }

    .msg-user {
        margin: 1 0 0 0;
        padding: 1 2;
        background: #101419;
        border-left: thick #7c8ea6;
        color: #e5e7eb;
    }

    .msg-assistant {
        margin: 1 0 0 0;
        padding: 0 2;
        background: #000000;
        border-left: thick #6ea6a0;
        color: #d8dee9;
    }
    .msg-assistant-stream {
        margin: 1 0 0 0;
        padding: 0 2;
        background: #000000;
        border-left: thick #6ea6a0;
        color: #d8dee9;
    }
    .msg-assistant MarkdownH1, .msg-assistant MarkdownH2, .msg-assistant MarkdownH3 {
        color: #a7f3f0;
    }
    .msg-assistant MarkdownFence {
        background: #161b21;
        border: none;
        padding: 1 2;
    }

    .thinking-box {
        margin: 1 0 0 0;
        padding: 0 1;
        background: #080b0f;
        border-left: thick #4c566a;
        color: #7b8698;
    }
    .thinking-box CollapsibleTitle {
        color: #8892a4;
        padding: 0 1;
    }
    .thinking-content {
        padding: 0 2 1 2;
        color: #7b8698;
        text-style: italic;
    }

    .tool-card {
        margin: 0 0 0 0;
        padding: 0 1;
        background: #06080c;
        border-left: thick #2e3440;
        color: #667085;
    }
    .tool-card CollapsibleTitle {
        color: #7b8698;
        padding: 0 1;
    }
    .tool-card-body {
        padding: 0 2 1 2;
        color: #7b8698;
    }

    #plan-bar {
        display: none;
        height: auto;
        max-height: 8;
        padding: 0 1;
        background: #080c12;
        border-top: solid #141922;
        border-left: thick #6ea6a0;
        color: #cbd5e1;
    }
    #plan-bar.visible {
        display: block;
    }
    #plan-body {
        padding: 0 2 0 2;
        color: #cbd5e1;
    }

    #approval-bar {
        display: none;
        height: auto;
        padding: 0 2;
        background: #1b1307;
        border-top: solid #8a7a52;
        border-left: thick #f59e0b;
        color: #fde68a;
    }
    #approval-bar.visible {
        display: block;
    }

    #activity-bar {
        display: none;
        height: 1;
        padding: 0 2;
        background: #000000;
        color: #a7f3f0;
    }
    #activity-bar.visible {
        display: block;
    }

    .msg-tool {
        margin: 1 0 0 0;
        padding: 0 2;
        background: #000000;
        border-left: thick #8a7a52;
        color: #cbd5e1;
    }

    .msg-system {
        margin: 1 0 0 0;
        padding: 0 2;
        background: #000000;
        border-left: thick #526070;
        color: #aab4c2;
    }

    .msg-error {
        margin: 1 0 0 0;
        padding: 0 2;
        background: #000000;
        border-left: thick #ff4f4f;
        color: #ffb4b4;
    }

    #composer-wrap {
        dock: bottom;
        height: auto;
        background: #000000;
        padding: 0 2 0 2;
    }

    #slash-suggestions {
        display: none;
        height: auto;
        max-height: 9;
        padding: 0 2;
        margin-bottom: 0;
        background: #0b0f14;
        border-top: solid #141922;
        border-left: thick #2d3748;
        color: #aab4c2;
    }
    #slash-suggestions.visible {
        display: block;
    }

    #composer {
        background: #101419;
        color: #e5e7eb;
        border: round #2d3748;
        padding: 0 1;
        height: 3;
    }
    #composer:focus {
        border: round #a7f3f0;
    }

    #status-bar {
        height: 1;
        padding: 0 1;
        background: #000000;
        color: #667085;
    }
    #status-left {
        width: 1fr;
        color: #667085;
    }
    #status-right {
        width: auto;
        color: #526070;
    }
    """

    def __init__(
        self,
        runtime: AgentRuntime,
        *,
        commands: CommandRegistry | None = None,
    ) -> None:
        super().__init__()
        self.runtime = runtime
        self.commands = commands or create_default_command_registry()
        self._busy = False
        self._stream_buffer = ""
        self._stream_dirty = False
        self._active_stream_widget: Static | None = None
        self._thinking_buffer = ""
        self._thinking_dirty = False
        self._thinking_started_at: float | None = None
        self._active_thinking_box: Collapsible | None = None
        self._active_thinking_body: Static | None = None
        self._last_thinking_box: Collapsible | None = None
        self._tool_cards: dict[str, tuple[Collapsible, Static, str, str, float]] = {}
        self._last_tool_card: Collapsible | None = None
        self._pending_approval: asyncio.Future[ApprovalOutcome] | None = None
        self._pending_approval_session_key: str = ""
        self._activity_phase = "Working"
        self._activity_started_at: float | None = None
        self._spinner_index = 0
        self._spinner_timer: Timer | None = None
        self._approval_lock: asyncio.Lock | None = None
        self.runtime.subscribe(self._on_agent_event)
        self.runtime.subscribe_plan(self._on_plan_updated)
        self.runtime.set_approval_handler(self._request_approval)

    def compose(self) -> ComposeResult:
        with Horizontal(id="top-bar"):
            yield Static("◈ personal-agent", id="top-brand")
            yield Static("", id="top-model")
        yield VerticalScroll(id="transcript")
        with Vertical(id="composer-wrap"):
            yield Static("", id="slash-suggestions")
            yield Collapsible(Static("", id="plan-body"), title="Plan", collapsed=False, id="plan-bar")
            yield Static("", id="approval-bar")
            yield Static("", id="activity-bar")
            yield Input(placeholder="› 输入消息，或输入 / 查看全部命令（F2 配置 · Ctrl+T 思考 · Ctrl+O 工具）...", id="composer")
            with Horizontal(id="status-bar"):
                yield Static("", id="status-left")
                yield Static("F2 setup · Ctrl+T think · Ctrl+O tool · Esc stop", id="status-right")

    async def on_mount(self) -> None:
        self._refresh_chrome("ready")
        banner = (
            f"[bold #a7f3f0]personal-agent[/]  [#667085]pi-python-core · SQLite WAL[/]\n"
            f"[#667085]session[/] [#d8dee9]{escape_markup(self.runtime.session.id)}[/]  "
            f"[#526070]({escape_markup(self.runtime.session.title or 'new')})[/]\n"
            f"[#667085]cwd[/]     [#d8dee9]{escape_markup(str(self.runtime.cwd))}[/]\n"
            f"[#667085]home[/]    [#d8dee9]{escape_markup(str(self.runtime.paths.home))}[/]  [#526070](isolated)[/]\n"
            f"[#667085]model[/]   [#9cffb1]{escape_markup(self.runtime.active_label)}[/]"
        )
        self._transcript().mount(Static(banner, id="welcome-card"))
        # If started with --resume, render existing history
        restored = self.runtime.store.load_messages(self.runtime.session.id)
        if restored:
            self._render_messages(restored)
        self.query_one("#composer", Input).focus()

    async def on_unmount(self) -> None:
        await self.runtime.aclose()

    def _refresh_chrome(self, state: str) -> None:
        top_model = self.query_one("#top-model", Static)
        status_left = self.query_one("#status-left", Static)
        dot_color = "#a7f3f0" if state != "ready" else "#9cffb1"
        raw_title = (self.runtime.session.title or "").strip()
        short_title = (raw_title[:18] + "…") if len(raw_title) > 18 else raw_title
        title_part = f" · {short_title}" if short_title else ""
        safe_label = escape_markup(self.runtime.active_label)
        top_model.update(
            Text.assemble(
                (self.runtime.active_label, "#a7f3f0"),
                ("  |  ", "#526070"),
                (f"{self.runtime.cwd.name}{title_part}", "#667085"),
            )
        )
        status_left.update(
            f"[{dot_color}]●[/] [#aab4c2]{escape_markup(state)}[/]  [#526070]|[/]  "
            f"[#9cffb1]{safe_label}[/]  [#526070]|[/]  "
            f"[#667085]mode:{escape_markup(self.runtime.permissions.mode)} · {escape_markup(self.runtime.session.id)}[/]"
        )

    def _transcript(self) -> VerticalScroll:
        return self.query_one("#transcript", VerticalScroll)

    def _scroll_bottom(self) -> None:
        self._transcript().scroll_end(animate=False)

    def _append_system(self, text: str, *, classes: str = "msg-system", markup: bool = True) -> None:
        self._transcript().mount(Static(text, classes=classes, markup=markup))
        self._scroll_bottom()

    def _append_user(self, text: str) -> None:
        self._transcript().mount(Static(Text(text), classes="msg-user"))
        self._scroll_bottom()

    def _ensure_stream_widget(self) -> Static:
        if self._active_stream_widget is None:
            self._active_stream_widget = Static(Text(""), classes="msg-assistant-stream")
            self._transcript().mount(self._active_stream_widget)
        return self._active_stream_widget

    def _ensure_thinking_box(self) -> tuple[Collapsible, Static]:
        if self._active_thinking_box is None or self._active_thinking_body is None:
            self._thinking_started_at = time.monotonic()
            body = Static(Text(""), classes="thinking-content")
            box = Collapsible(body, title="✦ Thinking...", collapsed=False, classes="thinking-box")
            self._transcript().mount(box)
            self._active_thinking_box = box
            self._active_thinking_body = body
            self._last_thinking_box = box
        return self._active_thinking_box, self._active_thinking_body

    def _finalize_thinking_box(self) -> None:
        if self._active_thinking_box is None or self._active_thinking_body is None:
            return
        if self._thinking_buffer:
            self._active_thinking_body.update(Text(self._thinking_buffer))
        elapsed = (
            max(0.1, time.monotonic() - self._thinking_started_at)
            if self._thinking_started_at is not None
            else 0.1
        )
        self._active_thinking_box.title = f"Thought for {elapsed:.1f}s (click or Ctrl+T to toggle)"
        self._active_thinking_box.collapsed = True
        self._active_thinking_box = None
        self._active_thinking_body = None
        self._thinking_buffer = ""
        self._thinking_dirty = False
        self._thinking_started_at = None

    def _finalize_stream_markdown(self) -> None:
        text = self._stream_buffer
        widget = self._active_stream_widget
        self._active_stream_widget = None
        self._stream_buffer = ""
        self._stream_dirty = False
        if widget is not None:
            widget.remove()
        if text.strip():
            self._transcript().mount(Markdown(text, classes="msg-assistant"))
            self._scroll_bottom()

    def _start_activity(self, phase: str) -> None:
        self._activity_phase = phase
        if self._activity_started_at is None:
            self._activity_started_at = time.monotonic()
        bar = self.query_one("#activity-bar", Static)
        bar.add_class("visible")
        self._render_activity_bar()
        if self._spinner_timer is None:
            self._spinner_timer = self.set_interval(0.09, self._tick_activity)

    def _stop_activity(self) -> None:
        if self._spinner_timer is not None:
            self._spinner_timer.stop()
            self._spinner_timer = None
        self._activity_started_at = None
        bar = self.query_one("#activity-bar", Static)
        bar.remove_class("visible")
        bar.update("")

    def _render_activity_bar(self) -> None:
        frame = _SPINNER_FRAMES[self._spinner_index % len(_SPINNER_FRAMES)]
        elapsed = (
            time.monotonic() - self._activity_started_at
            if self._activity_started_at is not None
            else 0.0
        )
        bar = self.query_one("#activity-bar", Static)
        bar.update(
            f"[#a7f3f0]{frame}[/] [#d8dee9]{self._activity_phase}...[/] [#667085]({elapsed:.1f}s · Esc to stop)[/]"
        )

    def _tick_activity(self) -> None:
        self._spinner_index = (self._spinner_index + 1) % len(_SPINNER_FRAMES)
        if self._busy:
            self._render_activity_bar()
        if self._thinking_dirty and self._active_thinking_body is not None:
            self._active_thinking_body.update(Text(self._thinking_buffer))
            self._thinking_dirty = False
            self._scroll_bottom()
        if self._stream_dirty and self._active_stream_widget is not None:
            self._active_stream_widget.update(Text(self._stream_buffer))
            self._stream_dirty = False
            self._scroll_bottom()

    def action_toggle_thinking(self) -> None:
        boxes = list(self._transcript().query(".thinking-box"))
        target = self._active_thinking_box or self._last_thinking_box or (boxes[-1] if boxes else None)
        if isinstance(target, Collapsible):
            target.collapsed = not target.collapsed

    def action_toggle_tool_card(self) -> None:
        cards = list(self._transcript().query(".tool-card"))
        target = self._last_tool_card or (cards[-1] if cards else None)
        if isinstance(target, Collapsible):
            target.collapsed = not target.collapsed

    def _on_plan_updated(self, items: list[PlanItem]) -> None:
        try:
            plan_bar = self.query_one("#plan-bar", Collapsible)
            plan_body = self.query_one("#plan-body", Static)
        except Exception:
            return
        if not items:
            plan_bar.remove_class("visible")
            plan_body.update("")
            return
        done = sum(1 for i in items if i.status == "done")
        plan_bar.title = f"Plan ({done}/{len(items)} done)"
        lines: list[str] = []
        for item in items:
            safe_title = escape_markup(item.title)
            if item.status == "done":
                lines.append(f"  [#9cffb1]✔[/] [#667085]{safe_title}[/]")
            elif item.status == "in_progress":
                lines.append(f"  [#a7f3f0]●[/] [bold #e5e7eb]{safe_title}[/]")
            elif item.status == "blocked":
                lines.append(f"  [#ff4f4f]![/] [#ffb4b4]{safe_title}[/]")
            else:
                lines.append(f"  [#667085]○[/] [#aab4c2]{safe_title}[/]")
        plan_body.update("\n".join(lines))
        plan_bar.collapsed = done == len(items)
        plan_bar.add_class("visible")

    async def _request_approval(self, req: ApprovalRequest) -> ApprovalOutcome:
        if self._approval_lock is None:
            self._approval_lock = asyncio.Lock()
        async with self._approval_lock:
            loop = asyncio.get_running_loop()
            fut: asyncio.Future[ApprovalOutcome] = loop.create_future()
            self._pending_approval = fut
            self._pending_approval_session_key = req.session_key
            composer = self.query_one("#composer", Input)
            composer.disabled = True
            bar = self.query_one("#approval-bar", Static)
            safe_tool = escape_markup(req.tool_name)
            safe_summary = escape_markup(req.summary)
            session_opt = (
                rf"   [#a7f3f0]\[A] 本会话允许 ({escape_markup(req.session_key)})[/]"
                if req.session_key
                else ""
            )
            bar.update(
                f"[bold #f59e0b]⚠ 权限确认[/]  [#e5e7eb]{safe_tool}[/]: [#fde68a]{safe_summary}[/]\n"
                rf"  [#9cffb1]\[Y] 允许一次[/]{session_opt}   [#ff4f4f]\[N / Esc] 拒绝[/]"
            )
            bar.add_class("visible")
            self._refresh_chrome(f"approve {req.tool_name}?")
            try:
                return await fut
            finally:
                self._pending_approval = None
                self._pending_approval_session_key = ""
                bar.remove_class("visible")
                bar.update("")
                composer.disabled = False
                composer.focus()
                self._refresh_chrome("working...")

    def _render_messages(self, messages: list[Message]) -> None:
        for msg in messages:
            if isinstance(msg, UserMessage):
                text = _message_text(msg)
                if text:
                    self._append_user(text)
            elif isinstance(msg, AssistantMessage):
                thinking_text = _thinking_text(msg)
                if thinking_text:
                    box = Collapsible(
                        Static(Text(thinking_text), classes="thinking-content"),
                        title="Thought (click or Ctrl+T to toggle)",
                        collapsed=True,
                        classes="thinking-box",
                    )
                    self._transcript().mount(box)
                    self._last_thinking_box = box
                text = _message_text(msg)
                if text:
                    self._transcript().mount(Markdown(text, classes="msg-assistant"))
            elif isinstance(msg, ToolResultMessage):
                preview = _message_text(msg)
                if len(preview) > 140:
                    preview = preview[:140] + "…"
                tool_label = escape_markup(str(getattr(msg, "name", None) or getattr(msg, "tool_name", "tool")))
                self._append_system(
                    f"[#9cffb1]✔[/] [#667085]{tool_label}[/]  {escape_markup(preview or '(empty)')}",
                    classes="msg-tool",
                )
        self._scroll_bottom()

    def _suggest_slash_items(self, raw: str, *, limit: int = 8) -> list[tuple[str, str, str]]:
        """Return (insert_prefix, usage_label, description) combining built-in commands, /skill:<name>, and prompts."""
        text = raw.strip()
        if not text.startswith("/"):
            return []
        token = text[1:].split(maxsplit=1)[0].lower() if len(text) > 1 else ""
        commands = [(f"/{c.name} ", c.usage, c.description) for c in self.commands.all_commands()]
        skills = [
            (f"/skill:{s.name} ", f"/skill:{s.name}", f"[skill] {s.description}")
            for s in self.runtime.skills_ext.skills
        ]
        prompts: list[tuple[str, str, str]] = []
        for p in self.runtime.skills_ext.prompts:
            if self.commands.prompt_name_conflict(p.name) is not None:
                continue
            key = f"/{p.name}"
            hint = f" {p.argument_hint}" if p.argument_hint else ""
            prompts.append((f"{key} ", f"{key}{hint}", f"[prompt] {p.description}"))

        if not token:
            items = (item for group in zip_longest(commands, skills, prompts) for item in group if item is not None)
            return list(islice(items, limit))

        resolved = self.commands.resolve(token)
        canonical = resolved.name.lower() if resolved is not None else ""
        skill_query = token.removeprefix("skill:")

        def rank(item: tuple[str, str, str]) -> int:
            name = item[0][1:].strip().lower()
            skill_name = name[len("skill:") :] if name.startswith("skill:") else ""
            if name == token or name == canonical:
                return 0
            if token == "skill" and skill_name:
                return 1
            if name.startswith(token) or (skill_name and skill_name.startswith(skill_query)):
                return 2
            if token in name or (skill_name and skill_query in skill_name):
                return 3
            return 4

        items = [item for item in commands + skills + prompts if rank(item) < 4]
        return sorted(items, key=rank)[:limit]

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id != "composer":
            return
        box = self.query_one("#slash-suggestions", Static)
        val = event.value
        if not val.startswith("/"):
            box.remove_class("visible")
            box.update("")
            return
        matches = self._suggest_slash_items(val, limit=8)
        if not matches:
            box.remove_class("visible")
            box.update("")
            return
        lines = [
            f"[#a7f3f0]{escape_markup(usage):<24}[/] [#667085]{escape_markup(desc[:72])}[/]"
            for _insert, usage, desc in matches
        ]
        box.update("\n".join(lines))
        box.add_class("visible")

    def on_key(self, event: events.Key) -> None:
        if self._pending_approval is not None and not self._pending_approval.done():
            key = event.key.lower()
            if key == "y":
                self._pending_approval.set_result("allow_once")
                event.prevent_default()
                event.stop()
                return
            if key == "a" and self._pending_approval_session_key:
                self._pending_approval.set_result("allow_session")
                event.prevent_default()
                event.stop()
                return
            if key in {"n", "escape"}:
                self._pending_approval.set_result("deny")
                event.prevent_default()
                event.stop()
                return
        if event.key != "tab":
            return
        composer = self.query_one("#composer", Input)
        if not composer.has_focus or not composer.value.startswith("/") or " " in composer.value:
            return
        matches = self._suggest_slash_items(composer.value, limit=1)
        if matches:
            composer.value = matches[0][0]
            composer.cursor_position = len(composer.value)
            event.prevent_default()

    def _on_agent_event(self, event: Event) -> None:
        if event.type == "message_update":
            delta_type = event.data.get("delta_type")
            delta = event.data.get("delta", "")
            if delta_type == "thinking_delta" and delta:
                self._ensure_thinking_box()
                self._thinking_buffer += str(delta)
                self._thinking_dirty = True
                self._activity_phase = "Thinking"
                self._refresh_chrome("thinking...")
            elif delta_type == "text_delta" and delta:
                if self._active_thinking_box is not None:
                    self._finalize_thinking_box()
                self._ensure_stream_widget()
                self._stream_buffer += str(delta)
                self._stream_dirty = True
                self._activity_phase = "Responding"
                self._refresh_chrome("streaming...")
        elif event.type == "tool_execution_start":
            self._finalize_thinking_box()
            self._finalize_stream_markdown()
            name = str(event.data.get("tool_name") or event.data.get("name") or "tool")
            call_id = str(getattr(event, "call_id", "") or event.data.get("call_id") or f"{name}-{time.monotonic_ns()}")
            args = event.data.get("arguments") if "arguments" in event.data else event.data.get("args")
            short_arg = _format_tool_short_arg(args)
            args_full = json.dumps(args, ensure_ascii=False, indent=2) if args is not None else "{}"
            body = Static(Text(f"args:\n{args_full}"), classes="tool-card-body")
            safe_name = escape_markup(name)
            safe_arg = escape_markup(short_arg)
            title = f"{safe_name}({safe_arg}) · running..." if safe_arg else f"{safe_name} · running..."
            card = Collapsible(body, title=title, collapsed=True, classes="tool-card")
            self._transcript().mount(card)
            self._tool_cards[call_id] = (card, body, name, short_arg, time.monotonic())
            self._last_tool_card = card
            self._scroll_bottom()
            self._activity_phase = f"Running {name}"
            self._refresh_chrome(f"tool: {name}")
        elif event.type == "tool_execution_end":
            result = event.data.get("result") or {}
            blocks = result.get("content") or []
            full_out = "\n".join(
                str(b.get("text", "[image]")) for b in blocks if isinstance(b, dict)
            ).strip()
            compact_out = " ".join(full_out.split())
            if len(compact_out) > 80:
                compact_out = compact_out[:80] + "…"
            is_err = bool(event.data.get("is_error") or result.get("is_error"))
            icon = "✖" if is_err else "✔"
            call_id = str(getattr(event, "call_id", "") or event.data.get("call_id") or "")
            entry = self._tool_cards.pop(call_id, None)
            if entry is not None:
                card, body, name, short_arg, started_at = entry
                elapsed = max(0.0, time.monotonic() - started_at)
                safe_name = escape_markup(name)
                safe_arg = escape_markup(short_arg)
                head = f"{safe_name}({safe_arg})" if safe_arg else safe_name
                status_note = " · error" if is_err else ""
                card.title = f"{head} · {elapsed:.1f}s{status_note}"
                out_display = full_out if len(full_out) <= 4000 else full_out[:4000] + f"\n... [{len(full_out) - 4000} more chars]"
                prev_text = str(body.render())
                body.update(Text(f"{prev_text}\n\noutput:\n{out_display or '(empty)'}"))
            else:
                self._append_system(
                    f"{icon} [#667085]{escape_markup(call_id)}[/]  {escape_markup(compact_out or '(empty)')}",
                    classes="msg-tool",
                )
            self._activity_phase = "Thinking"
            self._refresh_chrome("streaming...")

    async def on_input_submitted(self, event: Input.Submitted) -> None:
        # Defense-in-depth: ignore submissions from any modal or non-composer Input widget
        if event.input.id != "composer":
            return
        text = event.value.strip()
        event.input.value = ""
        self.query_one("#slash-suggestions", Static).remove_class("visible")
        if not text:
            return
        if text.startswith("/"):
            cmd_token = text[1:].split(maxsplit=1)[0].lower() if len(text) > 1 else ""
            is_skill_cmd = text.startswith("/skill:")
            is_prompt_tpl = (
                bool(cmd_token)
                and self.commands.prompt_name_conflict(cmd_token) is None
                and self.runtime.skills_ext.get_prompt(cmd_token) is not None
            )
            if not is_skill_cmd and not is_prompt_tpl:
                await self._dispatch_slash(text)
                return
        if self._busy:
            self._append_system("当前正在生成中，请稍候或按 Esc 中断。", classes="msg-error")
            return
        if not self.runtime.is_ready:
            self._append_system("尚未配置模型，正在打开配置窗口...", classes="msg-error")
            self.action_open_setup()
            return
        self._append_user(text)
        self._run_prompt(text)

    async def _dispatch_slash(self, raw: str) -> None:
        parts = raw.strip()[1:].split(maxsplit=1)
        cmd_token = parts[0].lower() if parts else ""
        cmd_args = parts[1].strip() if len(parts) > 1 else ""
        resolved_cmd = self.commands.resolve(cmd_token)
        canonical = resolved_cmd.name if resolved_cmd is not None else cmd_token
        busy_allowed = {"help", "session", "tools", "prompts", "mcp", "system", "health", "files", "search", "audit", "quit"}
        is_readonly_busy = canonical in busy_allowed or (
            canonical in {"memory", "checkpoint", "mode", "topics", "skills"} and not cmd_args
        )
        if self._busy and not is_readonly_busy:
            self._append_system("当前正在生成中，请稍候或按 Esc 中断后再执行该命令。", classes="msg-error")
            return

        res = await self.commands.execute(self.runtime, raw)
        if res.action == "quit":
            self.exit()
            return
        if res.action == "open_setup":
            self.action_open_setup()
            return
        if res.action == "open_model_picker":
            self._open_model_picker()
            return
        if res.action == "open_resume_picker":
            self._open_resume_picker()
            return
        if res.action == "clear_transcript":
            await self._transcript().remove_children()
        elif res.action == "reload_transcript":
            await self._transcript().remove_children()
            if isinstance(res.payload, list):
                self._render_messages(res.payload)
        if res.output:
            self._append_system(
                res.output, classes="msg-error" if res.is_error else "msg-system", markup=res.output_markup
            )
        self._refresh_chrome("ready")

    @work(exclusive=True)
    async def _run_prompt(self, text: str) -> None:
        self._busy = True
        self._stream_buffer = ""
        self._stream_dirty = False
        self._active_stream_widget = None
        self._thinking_buffer = ""
        self._thinking_dirty = False
        self._active_thinking_box = None
        self._active_thinking_body = None
        self._start_activity("Thinking")
        self._refresh_chrome("working...")
        try:
            prev_thinking_box = self._last_thinking_box
            result = await self.runtime.prompt(text)
            had_streamed_thinking = (
                self._active_thinking_box is not None or self._last_thinking_box is not prev_thinking_box
            )
            self._finalize_thinking_box()
            final_thinking = _extract_final_thinking(result)
            if final_thinking and not had_streamed_thinking:
                box = Collapsible(
                    Static(Text(final_thinking), classes="thinking-content"),
                    title="Thought (click or Ctrl+T to toggle)",
                    collapsed=True,
                    classes="thinking-box",
                )
                self._transcript().mount(box)
                self._last_thinking_box = box
            final_text = _extract_final_text(result)
            if self._active_stream_widget is not None or self._stream_buffer:
                self._finalize_stream_markdown()
            elif final_text:
                self._transcript().mount(Markdown(final_text, classes="msg-assistant"))
                self._scroll_bottom()
            if result.status != "completed":
                err_detail = "; ".join(str(e) for e in (result.errors or [])) or result.status
                self._append_system(
                    f"运行结束（{escape_markup(str(result.status))}）：{escape_markup(err_detail)}",
                    classes="msg-error",
                )
        except Exception as exc:
            self._finalize_thinking_box()
            self._finalize_stream_markdown()
            self._append_system(f"错误：{escape_markup(str(exc))}", classes="msg-error")
        finally:
            self._busy = False
            # Mark any unfinished tool cards as aborted/interrupted so they never stay stuck on 'running...'
            for _cid, (card, _body, name, short_arg, started_at) in list(self._tool_cards.items()):
                elapsed = max(0.0, time.monotonic() - started_at)
                safe_name = escape_markup(name)
                safe_arg = escape_markup(short_arg)
                head = f"{safe_name}({safe_arg})" if safe_arg else safe_name
                card.title = f"{head} · {elapsed:.1f}s · aborted"
            self._tool_cards.clear()
            self._stop_activity()
            self._refresh_chrome("ready")

    def action_open_setup(self) -> None:
        if self._busy:
            self._append_system("请等待当前生成结束或按 Esc 中断后再修改配置。", classes="msg-error")
            return
        self.push_screen(
            SetupModal(self.runtime.config.active, profile_name=self.runtime.config.active_profile),
            self._on_setup_dismissed,
        )

    def _on_setup_dismissed(self, result: tuple[str, ModelProfile] | None) -> None:
        if result is None:
            return
        name, profile = result
        self._apply_profile_worker(name, profile)

    @work(exclusive=True)
    async def _apply_profile_worker(self, name: str, profile: ModelProfile) -> None:
        try:
            saved_name = await self.runtime.apply_profile(profile, name=name)
            self._refresh_chrome("ready")
            self._append_system(
                f"[#9cffb1]✔[/] 已保存 Profile [{saved_name}] 并切换至 [#a7f3f0]{self.runtime.active_label}[/]\n"
                f"[#667085]{self.runtime.paths.config_path}[/]"
            )
        except Exception as exc:
            self._append_system(f"保存配置失败：{exc}", classes="msg-error")

    def _open_model_picker(self) -> None:
        if self._busy:
            self._append_system("请等待当前生成结束后再切换模型。", classes="msg-error")
            return
        self.push_screen(ModelPickerModal(self.runtime.config), self._on_model_picked)

    def _on_model_picked(self, result: tuple[str, ThinkingLevel] | str | None) -> None:
        if result is None:
            return
        if result == "__new__":
            self.action_open_setup()
            return
        name, thinking = result
        self._select_profile_worker(name, thinking)

    @work(exclusive=True)
    async def _select_profile_worker(self, name: str, thinking: ThinkingLevel) -> None:
        try:
            await self.runtime.select_profile(name, thinking_level=thinking)
            self._refresh_chrome("ready")
            self._append_system(f"[#9cffb1]✔[/] 已切换模型至 [#a7f3f0]{self.runtime.active_label}[/]")
        except Exception as exc:
            self._append_system(f"切换模型失败：{exc}", classes="msg-error")

    def _open_resume_picker(self) -> None:
        if self._busy:
            self._append_system("请等待当前生成结束后再切换会话。", classes="msg-error")
            return
        sessions = self.runtime.list_sessions(limit=30)
        self.push_screen(
            ResumeSessionModal(sessions, current_id=self.runtime.session.id),
            self._on_resume_picked,
        )

    def _on_resume_picked(self, session_id: str | None) -> None:
        if not session_id:
            return
        # Defer DOM swap until after MouseDown/Modal dismiss finishes to prevent Textual SelectStart crash
        self.call_after_refresh(self._resume_worker, session_id)

    @work(exclusive=True)
    async def _resume_worker(self, session_id: str) -> None:
        try:
            record, messages = await self.runtime.resume_session(session_id)
            await self._transcript().remove_children()
            self._render_messages(messages)
            self._refresh_chrome("ready")
            self._append_system(
                f"[#9cffb1]✔[/] 已恢复会话 [#a7f3f0]{escape_markup(record.id)}[/]"
                f"（{escape_markup(record.title or '未命名')}，共 {len(messages)} 条消息）"
            )
        except Exception as exc:
            self._append_system(f"恢复会话失败：{escape_markup(str(exc))}", classes="msg-error")

    async def action_clear_chat(self) -> None:
        if self._busy:
            self._append_system("当前正在生成中，请稍候或按 Esc 中断后再清空会话。", classes="msg-error")
            return
        record = await self.runtime.new_session()
        await self._transcript().remove_children()
        self._refresh_chrome("ready")
        self._append_system(f"上下文已清空，切换到新会话 [#a7f3f0]{record.id}[/]。")

    def action_abort_run(self) -> None:
        if self._pending_approval is not None and not self._pending_approval.done():
            self._pending_approval.set_result("deny")
            return
        if self._busy:
            self.runtime.abort()
            self._refresh_chrome("aborting...")

    def action_quit_or_abort(self) -> None:
        if self._busy:
            self.action_abort_run()
        else:
            self.exit()


def _format_tool_short_arg(args: Any) -> str:
    if not isinstance(args, dict) or not args:
        return ""
    for key in ("command", "path", "ref", "query", "task_id"):
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            clean = " ".join(val.split())
            return clean[:48] + ("…" if len(clean) > 48 else "")
    raw = json.dumps(args, ensure_ascii=False)
    return raw[:48] + ("…" if len(raw) > 48 else "")


def _thinking_text(msg: Any) -> str:
    content = getattr(msg, "content", None)
    if isinstance(content, list):
        parts = [
            getattr(b, "thinking", "")
            for b in content
            if isinstance(getattr(b, "thinking", None), str) and getattr(b, "thinking", "").strip()
        ]
        return "\n".join(parts).strip()
    return ""


def _message_text(msg: Any) -> str:
    content = getattr(msg, "content", None)
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts = [b.text for b in content if isinstance(b, TextContent) and b.text]
        return "".join(parts).strip()
    return ""


def _extract_final_thinking(result: Any) -> str:
    messages = getattr(result, "messages", None) or []
    for msg in reversed(messages):
        if isinstance(msg, AssistantMessage):
            return _thinking_text(msg)
    return ""


def _extract_final_text(result: Any) -> str:
    messages = getattr(result, "messages", None) or []
    for msg in reversed(messages):
        if isinstance(msg, AssistantMessage):
            return _message_text(msg)
    return ""
