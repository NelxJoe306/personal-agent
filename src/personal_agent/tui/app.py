from __future__ import annotations

import json
from typing import Any

from pi_python import AssistantMessage, Event, TextContent
from rich.text import Text
from textual import work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.widgets import Input, Markdown, Static

from ..config import ModelProfile
from ..runtime import AgentRuntime
from .setup_modal import SetupModal

HELP_TEXT = """[bold #a7f3f0]可用命令[/]
  [#a7f3f0]/setup[/]  [#667085](F2)[/]      配置 Provider、Base URL、模型名与 API Key
  [#a7f3f0]/status[/]           查看当前模型、工作目录与独立配置路径
  [#a7f3f0]/clear[/]  [#667085](Ctrl+L)[/]  重置当前会话上下文并清屏
  [#a7f3f0]/help[/]             显示此帮助
  [#a7f3f0]/quit[/]   [#667085](Ctrl+C)[/]  退出程序（生成中按 Esc 中断）"""


class PersonalAgentApp(App[None]):
    TITLE = "Personal Agent"
    BINDINGS = [
        Binding("f2", "open_setup", "Setup"),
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
    .msg-assistant MarkdownH1, .msg-assistant MarkdownH2, .msg-assistant MarkdownH3 {
        color: #a7f3f0;
    }
    .msg-assistant MarkdownFence {
        background: #161b21;
        border: none;
        padding: 1 2;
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

    def __init__(self, runtime: AgentRuntime) -> None:
        super().__init__()
        self.runtime = runtime
        self._busy = False
        self._stream_buffer = ""
        self._active_md: Markdown | None = None
        self.runtime.subscribe(self._on_agent_event)

    def compose(self) -> ComposeResult:
        with Horizontal(id="top-bar"):
            yield Static("◈ personal-agent", id="top-brand")
            yield Static("", id="top-model")
        yield VerticalScroll(id="transcript")
        with Vertical(id="composer-wrap"):
            yield Input(placeholder="› 输入消息，或输入 /setup（F2）配置模型...", id="composer")
            with Horizontal(id="status-bar"):
                yield Static("", id="status-left")
                yield Static("F2 setup · Ctrl+L clear · Esc stop · Ctrl+C quit", id="status-right")

    async def on_mount(self) -> None:
        self._refresh_chrome("ready")
        banner = (
            f"[bold #a7f3f0]personal-agent[/]  [#667085]pi-python-core[/]\n"
            f"[#667085]cwd[/]    [#d8dee9]{self.runtime.cwd}[/]\n"
            f"[#667085]home[/]   [#d8dee9]{self.runtime.paths.home}[/]  [#526070](isolated from tau & octo)[/]\n"
            f"[#667085]model[/]  [#9cffb1]{self.runtime.active_label}[/]"
        )
        self._transcript().mount(Static(banner, id="welcome-card"))
        self.query_one("#composer", Input).focus()

    async def on_unmount(self) -> None:
        await self.runtime.aclose()

    def _refresh_chrome(self, state: str) -> None:
        top_model = self.query_one("#top-model", Static)
        status_left = self.query_one("#status-left", Static)
        dot_color = "#a7f3f0" if state != "ready" else "#9cffb1"
        top_model.update(f"[#667085]{self.runtime.cwd.name}[/]  ·  [#a7f3f0]{self.runtime.active_label}[/]")
        status_left.update(f"[{dot_color}]●[/] [#aab4c2]{state}[/]  [#526070]|[/]  [#667085]{self.runtime.cwd}[/]")

    def _transcript(self) -> VerticalScroll:
        return self.query_one("#transcript", VerticalScroll)

    def _scroll_bottom(self) -> None:
        self._transcript().scroll_end(animate=False)

    def _append_system(self, text: str, *, classes: str = "msg-system") -> None:
        self._transcript().mount(Static(text, classes=classes))
        self._scroll_bottom()

    def _append_user(self, text: str) -> None:
        self._transcript().mount(Static(Text(text), classes="msg-user"))
        self._scroll_bottom()

    def _ensure_assistant_markdown(self) -> Markdown:
        if self._active_md is None:
            self._active_md = Markdown("", classes="msg-assistant")
            self._transcript().mount(self._active_md)
        return self._active_md

    def _on_agent_event(self, event: Event) -> None:
        if event.type == "message_update":
            delta_type = event.data.get("delta_type")
            delta = event.data.get("delta", "")
            if delta_type == "text_delta" and delta:
                self._stream_buffer += str(delta)
                md = self._ensure_assistant_markdown()
                md.update(self._stream_buffer)
                self._scroll_bottom()
            elif delta_type == "thinking_delta":
                self._refresh_chrome("thinking...")
        elif event.type == "tool_execution_start":
            name = event.data.get("tool_name") or event.data.get("name") or "tool"
            args = event.data.get("args")
            args_preview = ""
            if args is not None:
                raw = json.dumps(args, ensure_ascii=False)
                args_preview = f"  [#667085]{raw[:100]}{'…' if len(raw) > 100 else ''}[/]"
            self._append_system(f"[#a7f3f0]▶[/] [bold]{name}[/]{args_preview}", classes="msg-tool")
            self._refresh_chrome(f"tool: {name}")
        elif event.type == "tool_execution_end":
            result = event.data.get("result") or {}
            blocks = result.get("content") or []
            preview = " ".join(
                str(b.get("text", "[image]")) for b in blocks if isinstance(b, dict)
            ).strip()
            if len(preview) > 140:
                preview = preview[:140] + "…"
            is_err = bool(event.data.get("is_error") or result.get("is_error"))
            icon = "[#ff4f4f]✖[/]" if is_err else "[#9cffb1]✔[/]"
            self._append_system(f"{icon} [#667085]{event.call_id}[/]  {preview or '(empty)'}", classes="msg-tool")
            self._active_md = None
            self._stream_buffer = ""
            self._refresh_chrome("streaming...")

    async def on_input_submitted(self, event: Input.Submitted) -> None:
        text = event.value.strip()
        event.input.value = ""
        if not text:
            return
        if text.startswith("/"):
            await self._handle_slash_command(text)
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

    async def _handle_slash_command(self, raw: str) -> None:
        cmd = raw.split()[0].lower()
        if cmd in ("/setup", "/model", "/config"):
            self.action_open_setup()
        elif cmd == "/help":
            self._append_system(HELP_TEXT)
        elif cmd == "/status":
            self._append_system(
                f"[#667085]model[/]   [#a7f3f0]{self.runtime.active_label}[/]\n"
                f"[#667085]cwd[/]     {self.runtime.cwd}\n"
                f"[#667085]config[/]  {self.runtime.paths.config_path}"
            )
        elif cmd == "/clear":
            await self.action_clear_chat()
        elif cmd in ("/quit", "/exit"):
            self.exit()
        else:
            self._append_system(f"未知命令：{cmd}（输入 /help 查看可用命令）", classes="msg-error")

    @work(exclusive=True)
    async def _run_prompt(self, text: str) -> None:
        self._busy = True
        self._stream_buffer = ""
        self._active_md = None
        self._refresh_chrome("streaming...")
        try:
            result = await self.runtime.prompt(text)
            final_text = _extract_final_text(result)
            if final_text and not self._stream_buffer:
                md = self._ensure_assistant_markdown()
                md.update(final_text)
                self._scroll_bottom()
            if result.status != "completed":
                err_detail = "; ".join(str(e) for e in (result.errors or [])) or result.status
                self._append_system(f"运行结束（{result.status}）：{err_detail}", classes="msg-error")
        except Exception as exc:
            self._append_system(f"错误：{exc}", classes="msg-error")
        finally:
            self._busy = False
            self._active_md = None
            self._stream_buffer = ""
            self._refresh_chrome("ready")

    def action_open_setup(self) -> None:
        if self._busy:
            self._append_system("请等待当前生成结束或按 Esc 中断后再修改配置。", classes="msg-error")
            return
        self.push_screen(SetupModal(self.runtime.config.active), self._on_setup_dismissed)

    def _on_setup_dismissed(self, profile: ModelProfile | None) -> None:
        if profile is None:
            return
        self._apply_profile_worker(profile)

    @work(exclusive=True)
    async def _apply_profile_worker(self, profile: ModelProfile) -> None:
        try:
            await self.runtime.apply_profile(profile)
            self._refresh_chrome("ready")
            self._append_system(
                f"[#9cffb1]✔[/] 已保存并切换至 [#a7f3f0]{self.runtime.active_label}[/]\n"
                f"[#667085]{self.runtime.paths.config_path}[/]"
            )
        except Exception as exc:
            self._append_system(f"保存配置失败：{exc}", classes="msg-error")

    async def action_clear_chat(self) -> None:
        if self._busy:
            self.runtime.abort()
        await self.runtime.reset_session()
        await self._transcript().remove_children()
        self._append_system("会话上下文已清空。")

    def action_abort_run(self) -> None:
        if self._busy:
            self.runtime.abort()
            self._refresh_chrome("aborting...")

    def action_quit_or_abort(self) -> None:
        if self._busy:
            self.action_abort_run()
        else:
            self.exit()


def _extract_final_text(result: Any) -> str:
    messages = getattr(result, "messages", None) or []
    for msg in reversed(messages):
        if isinstance(msg, AssistantMessage):
            return "".join(
                block.text for block in msg.content if isinstance(block, TextContent)
            ).strip()
    return ""
