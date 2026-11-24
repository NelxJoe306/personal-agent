# personal-agent

基于 `pi-python-core`（Python 版 Pi 内核）打造的独立 Personal Agent 底座与轻量 Textual TUI。状态目录与配置完全独立于 `~/.tau` 与 `~/.octo`。**状态：实验性（`v0.1.0`）。**

## 快速开始

**前置要求**：Python 3.12+、`uv`，且本地已有 `D:\pi-agent-core-python`。

```powershell
# 1. 进入项目目录并同步依赖（以可编辑模式链接本地 pi-python-core）
cd D:\personal-agent
uv sync

# 2. 运行离线测试验证环境与 TUI
uv run pytest -q

# 3. 启动交互式 TUI（首次启动可在界面内按 F2 或输入 /setup 直接配置模型）
uv run personal-agent
```

### 环境变量

| 变量名 | 是否必填 | 默认值 | 说明 |
| :--- | :--- | :--- | :--- |
| `PERSONAL_AGENT_HOME` | 选填 | `~/.personal-agent` | 独立状态与配置文件目录（与 `~/.tau` / `~/.octo` 完全隔离） |
| `DEEPSEEK_API_KEY` / `OPENAI_API_KEY` / `ANTHROPIC_API_KEY` | 选填 | 无 | 当 TUI 配置中未直接保存 API Key 时，按 Provider 类型自动回退读取对应环境变量 |

## 用法

- **启动交互式 TUI**：`uv run personal-agent`（也可使用简写 `uv run pa`）
- **TUI 内配置模型**：按 `F2` 或输入 `/setup`，选择 Provider（`deepseek` / `openai` / `anthropic` / `openai-compatible`），填写模型名、Base URL 与 API Key 后保存即生效，配置持久化到 `${PERSONAL_AGENT_HOME}/config.json`。
- **常用斜杠命令**：`/setup`（配置模型）、`/clear`（清空当前对话上下文）、`/status`（查看当前模型与目录）、`/help`（帮助）、`/quit`（退出）。
- **Shell 执行**：默认关闭。只在信任本次会话输入时用 `--allow-shell` 启动，命令会以当前用户权限运行。自定义 Provider 地址需单独配置该端点的 API Key。
- **单次非交互执行**：`uv run personal-agent --print "概括当前目录结构"`
- 用 `/skills` 查看可用技能，用 `/skill:<name> [参数]` 调用技能。模型用 `read_skill(name=...)` 读取技能正文。全局技能和受信任工作区技能可将 UTF-8 参考文件放在自身 `SKILL.md` 所在目录下，再用 `read_skill(name=..., path="references/example.md")` 按相对路径读取。

## 目录结构

- `src/personal_agent/paths.py`：独立状态目录解析（默认 `~/.personal-agent`）
- `src/personal_agent/config.py`：模型配置读写与 `pi_python` Provider 工厂
- `src/personal_agent/tools.py`：限定在工作目录内的文件工具，以及显式启用后可用的 Shell 工具
- `src/personal_agent/runtime.py`：对 `pi_python.Agent` 的薄封装（事件转发、配置热切换、中断与清理）
- `src/personal_agent/tui/`：极简 Textual TUI 与 `/setup` 配置弹窗（与底层运行时彻底解耦）
- `tests/`：离线单元测试与 Textual 无头端到端测试
