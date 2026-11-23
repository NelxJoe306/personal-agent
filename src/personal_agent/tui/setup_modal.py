from __future__ import annotations

from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import Button, Input, Label, Select, Static

from ..config import PROVIDER_DEFAULTS, ModelProfile, ProviderKind

PROVIDER_OPTIONS: list[tuple[str, ProviderKind]] = [
    ("OpenAI Compatible (中转站 / Ollama / vLLM / DeepSeek)", "openai-compatible"),
    ("DeepSeek (官方)", "deepseek"),
    ("OpenAI (官方)", "openai"),
    ("Anthropic Claude (官方)", "anthropic"),
]


class SetupModal(ModalScreen[ModelProfile | None]):
    BINDINGS = [("escape", "cancel", "取消")]

    DEFAULT_CSS = """
    SetupModal {
        align: center middle;
        background: rgba(0, 0, 0, 0.78);
    }
    #setup-dialog {
        width: 74;
        max-width: 92%;
        height: auto;
        padding: 1 2;
        background: #0b0f14;
        border: round #2d3748;
        color: #d8dee9;
    }
    #setup-title {
        color: #a7f3f0;
        text-style: bold;
        margin-bottom: 0;
    }
    #setup-subtitle {
        color: #667085;
        margin-bottom: 1;
    }
    .field-label {
        margin-top: 1;
        color: #8b98ab;
    }
    SetupModal Input {
        background: #101419;
        color: #e5e7eb;
        border: tall #2d3748;
    }
    SetupModal Input:focus {
        border: tall #a7f3f0;
    }
    SetupModal Select > SelectCurrent {
        background: #101419;
        color: #e5e7eb;
        border: tall #2d3748;
    }
    SetupModal Select:focus > SelectCurrent {
        border: tall #a7f3f0;
    }
    #setup-error {
        color: #ff4f4f;
        margin-top: 1;
        height: auto;
    }
    #setup-actions {
        margin-top: 1;
        height: auto;
        align-horizontal: right;
    }
    #setup-actions Button {
        margin-left: 1;
        min-width: 12;
        background: #141922;
        color: #d8dee9;
        border: none;
    }
    #setup-actions Button:hover {
        background: #1f2937;
    }
    #setup-actions #save-btn {
        background: #a7f3f0;
        color: #061a1a;
        text-style: bold;
    }
    #setup-actions #save-btn:hover {
        background: #c4faf8;
    }
    """

    def __init__(self, current: ModelProfile | None = None) -> None:
        super().__init__()
        self._current = current or ModelProfile()

    def compose(self) -> ComposeResult:
        with Vertical(id="setup-dialog"):
            yield Static("Model & Provider Setup", id="setup-title")
            yield Static("保存至独立配置 ~/.personal-agent/config.json（不影响 tau / octo）", id="setup-subtitle")
            yield Label("Provider", classes="field-label")
            yield Select(PROVIDER_OPTIONS, value=self._current.provider, id="provider-select", allow_blank=False)
            yield Label("Model ID", classes="field-label")
            yield Input(value=self._current.model, placeholder="deepseek-chat / gpt-4o / claude-sonnet-4-5", id="model-input")
            yield Label("Base URL（留空使用官方默认地址）", classes="field-label")
            yield Input(value=self._current.base_url, placeholder="https://api.deepseek.com/v1", id="baseurl-input")
            yield Label("API Key（留空自动读取环境变量）", classes="field-label")
            yield Input(value=self._current.api_key, placeholder="sk-...", password=True, id="apikey-input")
            yield Static("", id="setup-error")
            with Horizontal(id="setup-actions"):
                yield Button("取消", id="cancel-btn")
                yield Button("保存并启用", id="save-btn")

    def on_select_changed(self, event: Select.Changed) -> None:
        if event.select.id != "provider-select" or not isinstance(event.value, str):
            return
        kind = event.value
        if kind not in PROVIDER_DEFAULTS:
            return
        defaults = PROVIDER_DEFAULTS[kind]  # type: ignore[index]
        base_input = self.query_one("#baseurl-input", Input)
        model_input = self.query_one("#model-input", Input)
        known_urls = {d["base_url"] for d in PROVIDER_DEFAULTS.values()} | {"https://api.deepseek.com/v1", ""}
        known_models = {d["model"] for d in PROVIDER_DEFAULTS.values()} | {""}
        if base_input.value.strip() in known_urls:
            base_input.value = str(defaults["base_url"])
        if model_input.value.strip() in known_models:
            model_input.value = str(defaults["model"])

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "cancel-btn":
            self.dismiss(None)
            return
        if event.button.id == "save-btn":
            self._submit()

    def on_input_submitted(self, _event: Input.Submitted) -> None:
        self._submit()

    def action_cancel(self) -> None:
        self.dismiss(None)

    def _submit(self) -> None:
        provider_val = self.query_one("#provider-select", Select).value
        model = self.query_one("#model-input", Input).value.strip()
        base_url = self.query_one("#baseurl-input", Input).value.strip()
        api_key = self.query_one("#apikey-input", Input).value.strip()
        error_box = self.query_one("#setup-error", Static)

        if not isinstance(provider_val, str) or provider_val not in PROVIDER_DEFAULTS:
            error_box.update("请选择有效的 Provider 类型。")
            return
        if not model:
            error_box.update("模型名称不能为空。")
            return

        profile = ModelProfile(
            provider=provider_val,  # type: ignore[arg-type]
            model=model,
            base_url=base_url,
            api_key=api_key,
            context_window=self._current.context_window,
            max_tokens=self._current.max_tokens,
        )
        self.dismiss(profile)
