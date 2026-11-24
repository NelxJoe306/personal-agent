from __future__ import annotations

from rich.text import Text
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import Button, Label, OptionList, Select, Static
from textual.widgets.option_list import Option

from ..config import THINKING_LEVELS, AppConfig, ThinkingLevel
from ..storage import SessionRecord

THINKING_OPTIONS: list[tuple[str, ThinkingLevel]] = [(lvl, lvl) for lvl in THINKING_LEVELS]

PICKER_CSS = """
.picker-modal {
    align: center middle;
    background: rgba(0, 0, 0, 0.78);
}
.picker-dialog {
    width: 78;
    max-width: 92%;
    height: auto;
    max-height: 80%;
    padding: 1 2;
    background: #0b0f14;
    border: round #2d3748;
    color: #d8dee9;
}
.picker-title {
    color: #a7f3f0;
    text-style: bold;
}
.picker-subtitle {
    color: #667085;
    margin-bottom: 1;
}
.picker-list {
    height: auto;
    max-height: 14;
    background: #101419;
    border: tall #2d3748;
    color: #d8dee9;
}
.picker-list:focus {
    border: tall #a7f3f0;
}
.picker-label {
    margin-top: 1;
    color: #8b98ab;
}
.picker-actions {
    margin-top: 1;
    height: auto;
    align-horizontal: right;
}
.picker-actions Button {
    margin-left: 1;
    min-width: 12;
    background: #141922;
    color: #d8dee9;
    border: none;
}
.picker-actions .primary-btn {
    background: #a7f3f0;
    color: #061a1a;
    text-style: bold;
}
"""


class ModelPickerModal(ModalScreen[tuple[str, ThinkingLevel] | str | None]):
    """Pick a saved profile + thinking level, or jump to SetupModal via '__new__'."""

    BINDINGS = [("escape", "cancel", "取消")]
    DEFAULT_CSS = PICKER_CSS

    def __init__(self, config: AppConfig) -> None:
        super().__init__(classes="picker-modal")
        self._config = config
        self._names = config.list_profile_names()

    def compose(self) -> ComposeResult:
        active_thinking: ThinkingLevel = (
            self._config.active.thinking_level if self._config.active is not None else "off"
        )
        with Vertical(classes="picker-dialog"):
            yield Static("Switch Model Profile", classes="picker-title")
            yield Static("切换已保存的 Profile 与推理强度（保留当前对话历史）", classes="picker-subtitle")
            options: list[Option] = []
            for name in self._names:
                prof = self._config.profiles[name]
                mark = "● " if name == self._config.active_profile else "  "
                label = f"{mark}{name:<14} {prof.provider}/{prof.model}  [thinking={prof.thinking_level}]"
                options.append(Option(Text(label), id=name))
            if not options:
                options.append(Option("（暂无已保存 Profile，点击下方「新增/编辑」创建）", id="__empty__", disabled=True))
            yield OptionList(*options, id="model-option-list", classes="picker-list")
            yield Label("推理强度（Thinking Level）", classes="picker-label")
            yield Select(THINKING_OPTIONS, value=active_thinking, id="picker-thinking", allow_blank=False)
            with Horizontal(classes="picker-actions"):
                yield Button("新增 / 编辑", id="new-profile-btn")
                yield Button("取消", id="cancel-btn")
                yield Button("切换", id="apply-btn", classes="primary-btn")

    def on_mount(self) -> None:
        ol = self.query_one("#model-option-list", OptionList)
        if self._config.active_profile in self._names:
            ol.highlighted = self._names.index(self._config.active_profile)
        ol.focus()

    def on_option_list_option_highlighted(self, event: OptionList.OptionHighlighted) -> None:
        if event.option.id and event.option.id in self._config.profiles:
            target_prof = self._config.profiles[str(event.option.id)]
            self.query_one("#picker-thinking", Select).value = target_prof.thinking_level

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        if event.option.id and event.option.id != "__empty__":
            self._dismiss_with(str(event.option.id))

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "cancel-btn":
            self.dismiss(None)
        elif event.button.id == "new-profile-btn":
            self.dismiss("__new__")
        elif event.button.id == "apply-btn":
            ol = self.query_one("#model-option-list", OptionList)
            if ol.highlighted is not None and 0 <= ol.highlighted < len(self._names):
                self._dismiss_with(self._names[ol.highlighted])
            else:
                self.dismiss(None)

    def _dismiss_with(self, profile_name: str) -> None:
        val = self.query_one("#picker-thinking", Select).value
        thinking: ThinkingLevel = (
            val if isinstance(val, str) and val in THINKING_LEVELS else "off"  # type: ignore[assignment]
        )
        self.dismiss((profile_name, thinking))

    def action_cancel(self) -> None:
        self.dismiss(None)


class ResumeSessionModal(ModalScreen[str | None]):
    """Pick a persisted SQLite session to resume."""

    BINDINGS = [("escape", "cancel", "取消")]
    DEFAULT_CSS = PICKER_CSS

    def __init__(self, sessions: list[SessionRecord], *, current_id: str) -> None:
        super().__init__(classes="picker-modal")
        self._sessions = sessions
        self._current_id = current_id

    def compose(self) -> ComposeResult:
        with Vertical(classes="picker-dialog"):
            yield Static("Resume Session", classes="picker-title")
            yield Static("从独立 SQLite Ledger（~/.personal-agent/personal_agent.db）恢复历史会话", classes="picker-subtitle")
            options: list[Option] = []
            for rec in self._sessions:
                mark = "● " if rec.id == self._current_id else "  "
                title = rec.title or "(未命名)"
                model_str = f"{rec.provider}/{rec.model}" if rec.model else "unconfigured"
                label = f"{mark}{title[:32]:<32}  {rec.message_count:>3} msgs  {model_str}  ({rec.id})"
                options.append(Option(Text(label), id=rec.id))
            if not options:
                options.append(Option("（暂无历史会话）", id="__empty__", disabled=True))
            yield OptionList(*options, id="resume-option-list", classes="picker-list")
            with Horizontal(classes="picker-actions"):
                yield Button("取消", id="cancel-btn")
                yield Button("恢复会话", id="resume-btn", classes="primary-btn")

    def on_mount(self) -> None:
        ol = self.query_one("#resume-option-list", OptionList)
        ol.focus()

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        if event.option.id and event.option.id != "__empty__":
            self.dismiss(str(event.option.id))

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "cancel-btn":
            self.dismiss(None)
        elif event.button.id == "resume-btn":
            ol = self.query_one("#resume-option-list", OptionList)
            if ol.highlighted is not None and 0 <= ol.highlighted < len(self._sessions):
                self.dismiss(self._sessions[ol.highlighted].id)
            else:
                self.dismiss(None)

    def action_cancel(self) -> None:
        self.dismiss(None)
