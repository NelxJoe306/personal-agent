from __future__ import annotations

from textual import work
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, Input, Label, Select, Static

from ..config import (
    PROVIDER_DEFAULTS,
    THINKING_LEVELS,
    ModelProfile,
    ProviderKind,
    ThinkingLevel,
    detect_magpie_base_url,
    fetch_api_models,
)

PROVIDER_OPTIONS: list[tuple[str, ProviderKind]] = [
    ("Magpie 统一网关 (默认 127.0.0.1:3425/v1)", "magpie"),
    ("OpenAI Compatible (中转站 / Ollama / vLLM)", "openai-compatible"),
    ("DeepSeek (官方)", "deepseek"),
    ("OpenAI (官方)", "openai"),
    ("Anthropic Claude (官方)", "anthropic"),
]

THINKING_OPTIONS: list[tuple[str, ThinkingLevel]] = [(lvl, lvl) for lvl in THINKING_LEVELS]


class SetupModal(ModalScreen[tuple[str, ModelProfile] | None]):
    BINDINGS = [("escape", "cancel", "取消")]

    DEFAULT_CSS = """
    SetupModal {
        align: center middle;
        background: rgba(0, 0, 0, 0.78);
    }
    #setup-dialog {
        width: 76;
        max-width: 92%;
        height: 92%;
        max-height: 38;
        padding: 1 2;
        background: #0b0f14;
        border: round #2d3748;
        color: #d8dee9;
    }
    #setup-form {
        height: 1fr;
        overflow-y: auto;
    }
    #setup-title {
        color: #a7f3f0;
        text-style: bold;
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
    #model-row {
        height: auto;
    }
    #model-input {
        width: 1fr;
    }
    #fetch-models-btn {
        margin-left: 1;
        min-width: 16;
        background: #141922;
        color: #a7f3f0;
        border: tall #2d3748;
    }
    #fetched-models-select {
        display: none;
        margin-top: 1;
    }
    #fetched-models-select.visible {
        display: block;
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

    def __init__(
        self,
        current: ModelProfile | None = None,
        *,
        profile_name: str | None = None,
    ) -> None:
        super().__init__()
        self._current = current or ModelProfile(
            provider="magpie",
            model="deepseek/deepseek-chat",
            base_url=detect_magpie_base_url(),
        )
        self._profile_name = profile_name or self._current.provider

    def compose(self) -> ComposeResult:
        with Vertical(id="setup-dialog"):
            yield Static("Model & Provider Setup", id="setup-title")
            yield Static("保存至 ~/.personal-agent/config.json（支持多 Profile，与 tau / octo 隔离）", id="setup-subtitle")
            with VerticalScroll(id="setup-form"):
                yield Label("Profile 名称（用于 /model 快速切换）", classes="field-label")
                yield Input(value=self._profile_name, placeholder="例如 magpie / deepseek / claude", id="name-input")
                yield Label("Provider 类型", classes="field-label")
                yield Select(PROVIDER_OPTIONS, value=self._current.provider, id="provider-select", allow_blank=False)
                yield Label("Model ID（可直接输入，或点击右侧从 API 实时拉取）", classes="field-label")
                with Horizontal(id="model-row"):
                    yield Input(value=self._current.model, placeholder="deepseek/deepseek-chat", id="model-input")
                    yield Button("拉取 API 模型", id="fetch-models-btn")
                yield Select([], prompt="选择从 API 拉取到的模型...", id="fetched-models-select", allow_blank=True)
                yield Label("Base URL（留空使用默认或自动探测 Magpie 网关）", classes="field-label")
                yield Input(value=self._current.base_url, placeholder="http://127.0.0.1:3425/v1", id="baseurl-input")
                yield Label("API Key（Magpie 默认可留空；其他 Provider 留空读环境变量）", classes="field-label")
                yield Input(value=self._current.api_key, placeholder="magpie 或 sk-...", password=True, id="apikey-input")
                yield Label("推理强度（Thinking Level）", classes="field-label")
                yield Select(THINKING_OPTIONS, value=self._current.thinking_level, id="thinking-select", allow_blank=False)
                yield Static("", id="setup-error")
            with Horizontal(id="setup-actions"):
                yield Button("取消", id="cancel-btn")
                yield Button("保存并启用", id="save-btn")

    def on_select_changed(self, event: Select.Changed) -> None:
        if event.select.id == "fetched-models-select" and isinstance(event.value, str) and event.value:
            self.query_one("#model-input", Input).value = event.value
            return
        if event.select.id != "provider-select" or not isinstance(event.value, str):
            return
        kind = event.value
        if kind not in PROVIDER_DEFAULTS:
            return
        defaults = PROVIDER_DEFAULTS[kind]  # type: ignore[index]
        name_input = self.query_one("#name-input", Input)
        base_input = self.query_one("#baseurl-input", Input)
        model_input = self.query_one("#model-input", Input)
        known_names = set(PROVIDER_DEFAULTS.keys()) | {"default", ""}
        known_urls = {str(d["base_url"]) for d in PROVIDER_DEFAULTS.values()} | {
            detect_magpie_base_url(),
            "https://api.deepseek.com/v1",
            "",
        }
        known_models = {str(d["model"]) for d in PROVIDER_DEFAULTS.values()} | {""}
        if name_input.value.strip() in known_names:
            name_input.value = kind
        if base_input.value.strip() in known_urls:
            base_input.value = detect_magpie_base_url() if kind == "magpie" else str(defaults["base_url"])
        if model_input.value.strip() in known_models:
            model_input.value = str(defaults["model"])
        # Clear API key when switching to a different provider so secrets never leak to another endpoint
        if kind != self._current.provider:
            self.query_one("#apikey-input", Input).value = ""

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "cancel-btn":
            self.dismiss(None)
            return
        if event.button.id == "fetch-models-btn":
            self._fetch_models_worker()
            return
        if event.button.id == "save-btn":
            self._submit()

    @work(exclusive=True)
    async def _fetch_models_worker(self) -> None:
        error_box = self.query_one("#setup-error", Static)
        provider_val = self.query_one("#provider-select", Select).value
        base_url = self.query_one("#baseurl-input", Input).value.strip()
        api_key = self.query_one("#apikey-input", Input).value.strip()
        if not isinstance(provider_val, str) or provider_val not in PROVIDER_DEFAULTS:
            error_box.update("请先选择 Provider 类型。")
            return
        error_box.update("[#a7f3f0]正在从 API 拉取模型列表...[/]")
        try:
            models = await fetch_api_models(
                provider_val,  # type: ignore[arg-type]
                base_url=base_url,
                api_key=api_key,
            )
        except Exception as exc:
            error_box.update(f"拉取模型失败：{exc}")
            return
        if not models:
            error_box.update("API 返回了空的模型列表。")
            return
        select = self.query_one("#fetched-models-select", Select)
        select.set_options([(m, m) for m in models])
        select.add_class("visible")
        error_box.update(f"[#9cffb1]✔ 已从 API 获取 {len(models)} 个模型，请在下方下拉框选择。[/]")

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id != "baseurl-input":
            return
        # Clear inherited API key if user changes base_url to a different endpoint
        if (
            self._current.api_key
            and event.value.strip() != self._current.base_url.strip()
        ):
            api_input = self.query_one("#apikey-input", Input)
            if api_input.value == self._current.api_key:
                api_input.value = ""

    def on_input_submitted(self, event: Input.Submitted) -> None:
        event.stop()
        self._submit()

    def action_cancel(self) -> None:
        self.dismiss(None)

    def _submit(self) -> None:
        name = self.query_one("#name-input", Input).value.strip()
        provider_val = self.query_one("#provider-select", Select).value
        model = self.query_one("#model-input", Input).value.strip()
        base_url = self.query_one("#baseurl-input", Input).value.strip()
        api_key = self.query_one("#apikey-input", Input).value.strip()
        thinking_val = self.query_one("#thinking-select", Select).value
        error_box = self.query_one("#setup-error", Static)

        if not isinstance(provider_val, str) or provider_val not in PROVIDER_DEFAULTS:
            error_box.update("请选择有效的 Provider 类型。")
            return
        if not model:
            error_box.update("模型名称不能为空。")
            return
        thinking: ThinkingLevel = (
            thinking_val if isinstance(thinking_val, str) and thinking_val in THINKING_LEVELS else "off"  # type: ignore[assignment]
        )
        same_endpoint = (
            provider_val == self._current.provider
            and model == self._current.model
            and base_url == self._current.base_url.strip()
        )
        profile = ModelProfile(
            provider=provider_val,  # type: ignore[arg-type]
            model=model,
            base_url=base_url,
            api_key=api_key,
            thinking_level=thinking,
            context_window=self._current.context_window,
            max_tokens=self._current.max_tokens,
            resolved_model=self._current.resolved_model if same_endpoint else "",
            fallback_profiles=list(self._current.fallback_profiles),
            cooldown_seconds=self._current.cooldown_seconds,
        )
        self.dismiss((name or provider_val, profile))
