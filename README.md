# Personal Agent (`personal-agent`)

基于 `pi-python-core` 构建的**本地优先（Local-First）、多 Bot 并发协作个人 AI 助手平台**。

它集成了 **Telegram 风格暗色桌面客户端（Electron + Next.js 静态导出）**、**本地 Loopback HTTP + SSE 服务**、**交互式终端 Textual TUI**、**两层子代理编排（轻量并发调研 + Git Worktree 隔离编码验收）**、**三路混合长期记忆**、**多模态文档解析**、**独立邮箱（IMAP/SMTP）**、**外部浏览器（Ego Lite）** 与 **共享 MCP 连接池**，所有状态与密钥默认完全隔离在本地 `~/.personal-agent/` 目录下。

> 源码导读与内部数据流详见 **[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)**。

---

## 核心特性

### 1. 多 Bot 并发工作台与纯 IM 交互体验
- **多身份注册表（`BotStore`）**：开箱内置置顶主 Bot **「总管家」**（`bot_chief`，统筹日常事务并统一接收后台邮件/巡检推送）、**「编程助手」**（`bot_coder`）与 **「调研智囊」**（`bot_research`），支持自由新建自定义 Bot、独立人设、自定义图片/几何头像及专属偏好模型（不影响全局默认模型）。
- **无阻塞并发槽位（`BotPool`）**：每个活跃 Bot 拥有独立的运行时槽位与后台执行任务，同时共享底层 SQLite 账本、长期记忆、邮箱与守护进程。在任意 Bot 流式回复或等待工具审批时，可随时秒切其他 Bot 或返回主页工作台，侧边栏实时显示脉冲状态与未读角标。
- **中途插话合并（Mid-Turn Steer）**：Bot 正在思考或执行工具时无需中断，直接在输入框回车即可通过 `AgentRuntime.steer()` 将补充要求平滑注入当前回合。
- **划词/图片引用与持久化遥测**：支持划选任意消息文本或点击截图一键引用提问；每轮回复底部持久记录并展示总耗时、`首字`（TTFT）、`缓存 %`（KV Cache 命中率）、Token 消耗、模型名称、调用轮次与工具次数。

### 2. 三路长期记忆、多模态文档与可撤销附件
- **跨会话共享记忆（`ContextHarness`）**：
  - `MEMORY.md`：用户显式维护的常驻偏好，自动按预算注入系统提示词；
  - **三路混合召回（RRF 融合）**：结合 SQLite **FTS5 Trigram 全文检索**（兼顾中英文与短词回退）、**稠密语义向量（Dense Embedding）** 与 **一跳共现联想图（Associative Graph）**；
  - **后台事实提炼（`topics/`）**：仅从用户原始表述中异步提炼语义事实并按工作区隔离同步为 Markdown，防止模型幻觉固化进长期记忆；
  - **跨会话检查点（`TaskCheckpoint`）**：结构化保存目标、已确认进展、阻塞项与下一步计划。
- **富文档与视觉多模态（`documents.py`）**：原生支持读取文本代码、图片（PNG/JPEG/WebP/GIF 自动魔数校验与长边 `1568px` 智能缩放以节省多模态 Token）、Office 文档（`.docx` / `.pptx` / `.xlsx` 转 Markdown，内置 OOXML ZIP 炸弹防护并按 SHA-256 缓存）以及 PDF（分页提取文本，或通过 `pypdfium2` 在安全像素预算内渲染页面图像供视觉模型阅读扫描件）。
- **全链路附件吊销与脱敏（`/revoke`）**：上传或挂载的文件存入内容寻址 `LocalBlobStore`（`art_<16hex>`）。一旦执行撤销，系统在同一事务内将关联账本消息、FTS5 索引、向量、联想图边及派生语义事实全部脱敏清理，且 `/api/artifacts/{id}` 立即返回 `410 Gone`。

### 3. 纵深防御安全模型与可选 Docker 沙箱
- **四档权限模式（`PermissionGate`）**：
  - `default`（首次启动默认）：自动放行只读工具、工作区常规文件编辑与安全只读命令（如 `git status`、`git log --oneline`），其余 Shell / 联网 / MCP 操作按需弹窗审批；
  - `turbo`（可在界面或 `/mode turbo` 显式开启）：自动放行常规工作区读写、Shell、联网与子代理，兼顾高效率与底层硬边界；
  - `strict`：所有文件写入、编辑、Shell 与外部请求均需逐次确认；
  - `plan`：纯只读规划模式，拒绝一切写操作、Shell、MCP 与外发动作。
- **不可绕过的安全红线**：
  - **L3 敏感路径硬拒绝**：自动拦截 `.env*`、`.ssh/`、`.aws/`、私钥证书、`credentials.json`、`mail_secrets.json` 及 `~/.personal-agent` 自身状态目录的读写与搜索；
  - **高危 Shell 分段拦截**：词法解析命令链与子 Shell 包装（`sh -c` / `cmd /c` / `powershell -Command`，引号异常时 fail-closed），硬拒绝删根、格式化、提权（`sudo` / `RunAs` / 注册表 `HKLM`）、Fork 炸弹及 `git push --force`；子进程启动前自动剥离环境中的 API Key / Token / 密码变量（Windows 绑定 Job Object，POSIX 独立进程组，超时无残留孤儿进程）；
  - **外发、控制面与配置变更强制确认**：`send_email`、`reply_email`、`manage_mail_account`、`manage_browser` 以及对控制面路径（`.git/hooks/*`、`.github/workflows/*`、`mcp.json`、`.git/config`、`skills/*/SKILL.md`）的写入即使在 `turbo` 模式下也强制弹出完整预览供用户逐次确认，且禁止会话级批量放行；
  - **项目级配置零提权**：工作区内 `.personal-agent/settings.local.json` 仅允许追加 `ask` / `deny` 限制，绝不允许注入 `allow` 规则；
  - **防 SSRF 与防重绑定（`web_fetch`）**：校验证书与公网 IP，使用自定义 DNS Pinning 连接池阻断内网探测、云元数据地址（`169.254.169.254`）及 HTTPS→HTTP 降级重定向，返回内容统一包裹 `<untrusted_web_data>` 防注入信封。
- **无网非 Root Docker 沙箱（`--sandbox docker`）**：使用 `--network none --cap-drop ALL --security-opt no-new-privileges:true --read-only` 临时容器运行命令，并将工作区内的 `.git/hooks`、`.git/config`、`.github/workflows`、`skills/`、`prompts/`、`mcp.json` 等控制平面路径以**只读覆盖挂载**方式锁死。

### 4. 两层子代理编排（Subagents & Git Worktree Orchestrator）
- **轻量并发层（`run_subagents`）**：单次可并行启动 1–8 个上下文隔离的只读子代理（共享安全规则，最多 5 路并发），适合多角度代码审查、并行资料检索与独立推理，无需 Git Worktree 开销，思考流与工具步骤实时推送到前端。
- **工程交付层（`dispatch_coding_task`）**：针对多步代码改动，由 `OrchestratorWorker` 基于 SQLite 租约与心跳拉起独立 **Git Worktree**，交由受限 `coding_worker` 子进程修改代码，再经 `IndependentVerifier` 执行确定性验收命令（如 `pytest`）；未通过时自动携带结构化诊断进入下一轮返工，通过后生成 SHA-256 校验的 Patch 交付回执。

### 5. 外部生态连接：MCP、独立邮箱、Ego 浏览器与守护进程
- **共享 MCP 连接池（`MCPManagerExtension`）**：通过单一 owner task 管理 `mcp.json` 中 stdio / SSE / HTTP MCP 服务器的 `AsyncExitStack` 生命周期与原子热重载；多 Bot 共享同一套底层连接，但通过 `tools_for_gate()` 为每个 Bot 绑定独立的 `PermissionGate` 审批路由。
- **独立邮箱子系统（`mail/`）**：内置 Gmail、QQ、163/126、Outlook IMAP/SMTP 预设，账号配置（`mail.json`）与密码凭据（`mail_secrets.json`）严格分离；入站邮件自动清洗 HTML 并包裹随机边界 `<untrusted_email_data_*>`，本地 FTS5 索引支持秒级检索；出站回复自动维护 `In-Reply-To` / `References` 并在发送成功后归档至本地 Sent。
- **外部浏览器集成（`browser/` + `share_image`）**：原地自动探测或一键连接 [Ego Lite](https://lite.ego.app/)（`ego-browser` CLI 与配套 `SKILL.md`），无需搬运文件；Agent 截图后调用 `share_image` 即可自我视觉核验并将高清截图内联渲染至桌面聊天窗（支持多图网格、Portal 灯箱缩放、一键复制 PNG 到剪贴板及引用追问）。
- **常驻守护与无状态分诊（`daemon/` & `webhooks.py`）**：包含幂等防补发风暴的时区感知 Vixie Cron 调度器、带 HMAC-SHA256 签名与防重放窗口的 Webhook 接入（`/api/webhooks/{source}`）。桌面端内嵌守护进程采用零工具一次性 `StatelessTriageRouterHandler`（随机密码学边界 `<untrusted_event_data_*>`）安全分类外部事件并推送到「总管家」及系统原生通知。

### 6. 多模型路由与高可用自愈
- 原生支持 **`magpie`**（自动探测本地网关地址）、**`deepseek`**、**`openai`**、**`anthropic`** 与 **`openai-compatible`**，支持在线拉取 `/models` 模型列表与五档思考强度（`off` / `minimal` / `low` / `medium` / `high`，默认 `1M` 上下文预算配置）。
- 支持配置 `fallback_profiles`：遇到 `429` / `5xx` / 网络超时由 `FailoverProvider` 自动冷却故障节点并无感切换备用模型。
- `config.json` 与凭据快照采用 SQLite 锁 + `fsync` 原子替换 + `last_known_good` 备份，文件损坏时自动隔离恢复。

---

## 架构概览

```mermaid
flowchart TB
    subgraph Clients["交互入口"]
        Desktop["Electron + Next.js 桌面客户端\napps/desktop (app:// 静态协议 + 系统托盘)"]
        TUI["Textual 终端 TUI / 单次 CLI\nsrc/personal_agent/tui & cli.py"]
    end

    subgraph Server["本地 Loopback 服务层 (127.0.0.1 Bearer 鉴权)"]
        App["Starlette HTTP + Global SSE (/api/events)\nserver/app.py & serializers.py"]
        Pool["BotPool 多 Bot 并发槽位\nserver/bot_pool.py"]
        Approvals["ApprovalBroker 异步审批网关\nserver/approvals.py"]
    end

    subgraph Core["AgentRuntime 核心层"]
        RT["AgentRuntime\nprompt / steer / profile / undo"]
        Gate["PermissionGate + DockerSandbox\npermissions.py & sandbox.py"]
        Harness["ContextHarness\n预算裁剪 / 三路召回 / 附件吊销"]
        MCP["MCPManagerExtension\n共享连接池 + 逐 Bot 权限门控"]
    end

    subgraph Domain["领域子系统"]
        Orch["Orchestrator\nrun_subagents + Git Worktree 编码验收"]
        Mail["Mail (IMAP/SMTP)\nHTML 清洗 + 预览确认发送"]
        Browser["BrowserAdapter\nego-browser + share_image"]
        Daemon["PersonalAgentDaemon\nCron + Webhook + StatelessTriage"]
    end

    subgraph Storage["本地状态目录 (~/.personal-agent/)"]
        DB["SQLite WAL\npersonal_agent.db / daemon.db / mail.db / orchestrator.db"]
        Blobs["LocalBlobStore\n内容寻址截图 / 头像 / 附件"]
    end

    Desktop <-->|"HTTP + SSE"| App
    TUI --> RT
    App --> Pool & Approvals & Daemon
    Pool --> RT
    RT --> Gate & Harness & MCP & Orch & Mail & Browser
    Harness & Daemon & Orch & Mail --> DB & Blobs
```

---

## 快速开始

### 前置要求
- **Python**：`>= 3.12`（CI 覆盖 Ubuntu `3.12` / `3.13` 与 Windows `3.14`）
- **包管理器**：[`uv`](https://docs.astral.sh/uv/)（`pi-python-core` 已在 `pyproject.toml` 中锁定 GitHub commit SHA，**无需手动 clone 兄弟仓库**）
- **Node.js**（仅桌面客户端需要）：`>= 22` + `npm`
- **Docker**（可选）：仅在使用 `--sandbox docker` 容器沙箱时需要

### 1. 克隆并安装（任意目录开箱即用，装在哪，哪就是默认工作区 `cwd`）

```bash
git clone https://github.com/NelxJoe306/personal-agent.git
cd personal-agent

# 安装后端依赖
uv sync

# 安装并构建桌面客户端（静态导出，运行时零 Node 服务端进程）
npm --prefix apps/desktop ci
npm --prefix apps/desktop run build
```

### 2. 启动桌面客户端（推荐日常使用）

由 Electron 自动在后台拉起 `personal-agent --serve --host 127.0.0.1 --port 0` 并通过单行 JSON 握手完成随机端口与 Bearer Token 绑定；**默认工作区就是你安装/执行命令所在的目录**（即使在 `apps/desktop` 内启动也会自动回落到克隆根目录），也可用 `--cwd` 指定任意项目目录：

```bash
# 直接在克隆根目录启动（默认 cwd 即为当前目录）
npm --prefix apps/desktop run electron:start

# 或显式指定其他工作区目录
npm --prefix apps/desktop run electron:start -- --cwd D:/your-workspace
```

> **桌面端快捷操作**：支持系统托盘常驻、全局快捷键 `Ctrl+Shift+A` 呼出/隐藏窗口、`Ctrl+K` 搜索 Bot、拖拽或 `Ctrl+V` 直接粘贴截图作为附件、点击右上角齿轮在线管理模型 Profile 与权限模式（首次启动默认 `default`，可按需切到 `turbo`）。
>
> **交互式与无头模式 Shell 策略说明**：`--serve`（桌面端）与交互式 TUI 会挂载 Shell 工具并交由 `PermissionGate` 与 L3 硬红线管控（`default` 模式下非只读命令需弹窗确认）；而无头单次执行 `--print` 默认禁用 Shell，必须显式传入 `--allow-shell` 才会挂载。
>
> **前端热更新开发模式**：终端 1 运行 `npm --prefix apps/desktop run dev`，终端 2 运行 `npm --prefix apps/desktop run electron:dev`。

### 3. 启动终端交互式 TUI 或单次 CLI

```bash
# 启动终端交互式 TUI（首次启动可按 F2 或输入 /setup 配置模型；简写命令为 pa）
uv run personal-agent --cwd D:/your-workspace

# 单次非交互执行（从标准输入读取可传 -p -）
uv run personal-agent -p "梳理当前仓库的模块结构"

# 在无网非 Root Docker 沙箱中执行单次任务
uv run personal-agent -p "运行测试并汇总失败原因" --allow-shell --sandbox docker

# 恢复指定 SQLite 历史会话
uv run personal-agent --resume ses_xxxxxxxxxxxx
```

### 4. 独立运行无头 API 服务或常驻守护进程

```bash
# 仅启动本地 Loopback HTTP + SSE 服务（内嵌后台守护进程）
uv run personal-agent --serve --host 127.0.0.1 --port 8765 --cwd D:/your-workspace

# 独立启动常驻守护进程（Cron 定时任务 + 邮箱增量同步 + Worktree 编码队列）
uv run personal-agent --daemon --cwd D:/your-workspace

# 查看守护进程锁、事件队列积压与邮箱同步统计
uv run personal-agent --daemon-status
```

---

## CLI 参数与 TUI 斜杠命令速查

### CLI 常用参数（`personal-agent --help`）

| 参数 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `--print`, `-p <TEXT>` | 无 | 单次非交互执行提示词后退出（传入 `-` 则从 `stdin` 读取） |
| `--cwd <PATH>` | 当前目录 | 限定 Agent 文件读写与命令执行的工作区根目录 |
| `--resume`, `-r <ID>` | 无 | 按 `session_id` 恢复 SQLite 中的持久化会话 |
| `--mode <MODE>` | `default`（或沿用 `config.json`） | 权限模式：`default` \| `turbo` \| `strict` \| `plan` |
| `--allow-shell` | 交互开启 / `--print` 与 `--serve` 关闭 | 允许无头/服务模式执行非硬拒绝的 Shell 命令（`--serve` 仍受审批链路约束） |
| `--sandbox <MODE>` | `host` | Shell 执行环境：`host`（宿主机受控子进程）或 `docker`（无网隔离容器） |
| `--docker-image <IMG>` | `python:3.12.10-slim` | `--sandbox docker` 使用的容器镜像 |
| `--role <ROLE>` | `interactive` | 工具角色裁剪：`interactive` \| `coding_worker` \| `verifier` \| `router` |
| `--serve` | `False` | 启动本地 Loopback HTTP + SSE 服务（严格限制 `127.0.0.1` / `localhost` / `::1`） |
| `--host` / `--port` / `--token` | `127.0.0.1` / `8765` / 随机 | `--serve` 监听地址、端口（传 `0` 自动分配空闲端口）与 Bearer Token |
| `--daemon` / `--daemon-status` | `False` | 运行常驻后台守护进程，或输出守护进程 JSON 状态后退出 |

### TUI 常用斜杠命令

| 分类 | 命令 | 说明 |
| :--- | :--- | :--- |
| **模型与会话** | `/setup`（或 `F2`） | 打开配置弹窗，新增/编辑模型 Profile（含 Magpie / DeepSeek / OpenAI / Anthropic） |
| | `/model [name] [thinking]` | 切换已保存的模型 Profile 与推理强度（无参打开选择器） |
| | `/models` | 从当前 Provider `/models` 接口实时拉取可用模型列表 |
| | `/new [title]` / `/clear` | 新建持久化会话并清空当前屏幕（快捷键 `Ctrl+L`） |
| | `/resume [session_id]` | 浏览或恢复历史会话；`/name <title>` 重命名当前会话；`/session` 查看统计 |
| **记忆与附件** | `/attach <path>` / `/files [all]` | 挂载本地文件至当前会话 / 查看附件绑定列表 |
| | `/revoke <ref>` | 吊销指定附件（`binding_id` / `artifact_id` / 文件名）并脱敏关联账本与记忆 |
| | `/memory [add <text>]` | 查看或向 `MEMORY.md` 追加常驻个人偏好 |
| | `/search <query>` | 通过 FTS5 + 向量 + 联想图三路召回跨会话历史消息 |
| | `/topics [distill\|<topic>]` | 查看已提炼的语义事实，或立即触发后台提炼任务 |
| | `/checkpoint [save <id> <goal>]` | 查看、切换或保存跨会话任务检查点 |
| **安全与回滚** | `/mode [default\|strict\|plan\|turbo]` | 查看或持久化切换当前权限模式 |
| | `/undo` | 安全回滚当前会话最近一次 `write` / `edit` 修改（自动校验文件哈希防覆盖用户手改） |
| | `/audit [limit]` | 查看最近工具权限决策审计日志（自动脱敏密钥） |
| **扩展与协作** | `/skills [trust\|untrust\|<name>]` | 查看已加载的 `SKILL.md` 索引，或信任/取消信任当前工作区内的项目级技能 |
| | `/skill:<name> [args]` | 显式展开并调用指定技能；也可直接输入 `/<prompt模板名> [args]` 调用模板 |
| | `/prompts` / `/mcp` / `/reload` | 查看 Prompt 模板、查看 MCP 连接状态、热重载全部扩展与外部浏览器配置 |
| | `/mail [status\|threads\|search\|read\|sync]` | 查看邮箱状态、最近线程、全文检索邮件、阅读正文或手动触发 IMAP 同步 |
| | `/inbox [all\|read-all]` / `/router` | 查看守护进程收件箱通知、一键已读或管理后台事件路由状态 |
| | `/tools` / `/system` / `/health` | 查看已挂载工具与权限分级、只读检查完整 System Prompt、查看运行时健康诊断 |

---

## 环境变量与本地状态目录

### 环境变量

| 变量名 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `PERSONAL_AGENT_HOME` | `~/.personal-agent` | 本地状态、数据库与配置根目录（必须为绝对路径） |
| `MAGPIE_ADDR` / `MAGPIE_GATEWAY_KEY` | `http://127.0.0.1:3425/v1` | 本地 Magpie 网关地址与可选密钥（未设时自动探测 `~/.config/magpie/gateway.json`） |
| `DEEPSEEK_API_KEY` / `OPENAI_API_KEY` / `ANTHROPIC_API_KEY` | 无 | 当 Profile 未显式保存密钥且请求目标为官方默认域名时，自动回退读取对应环境变量 |
| `PERSONAL_AGENT_ALLOW_FAKE_IP` | 关闭 | 本地开启 Clash/Mihomo `fake-ip`（`198.18.0.0/15`）代理模式时，设为 `1` 允许 `web_fetch` 通过 |
| `PERSONAL_AGENT_BIN` | 自动探测 `.venv` | Electron 桌面端启动时显式指定后端 `personal-agent` 可执行文件路径 |

### `~/.personal-agent/` 状态目录结构

| 文件 / 目录 | 说明 |
| :--- | :--- |
| `config.json` & `credentials/` | 模型 Profile、激活项、超时配置、权限模式、额外技能路径与独立原子凭据快照 |
| `bots.json` | 多 Bot 身份列表（含人设、头像、绑定 `session_id`、偏好模型）与用户个人资料 |
| `personal_agent.db` | 主 SQLite WAL 数据库：会话、不可变消息账本、FTS5 索引、向量与联想图、回合遥测、文件绑定、检查点、审计日志 |
| `daemon.db` & `daemon.json` | 后台事件队列、通知收件箱、Cron 定时任务表与守护进程/通知渠道配置 |
| `orchestrator.db` | Git Worktree 后台编码任务状态机、租约心跳与验收交付回执 |
| `mail.db` / `mail.json` / `mail_secrets.json` | 本地净化邮件缓存与 FTS5 索引、邮箱账号配置、独立存储的邮箱应用密码 |
| `webhooks.db` | 入站签名 Webhook 幂等去重与投递状态机记录 |
| `blobs/` | 内容寻址二进制仓库（`screenshots/`、`avatars/`、`files/`、`web/`、`parsed/` 缓存） |
| `MEMORY.md` & `topics/` | 用户常驻偏好与按工作区哈希隔离的语义主题 Markdown |
| `permissions.json` & `trusted_workspaces.json` | 全局自定义 `allow` / `ask` / `deny` 权限规则与受信任工作区白名单 |
| `skills/` / `prompts/` / `mcp.json` / `extensions/` | 全局 `SKILL.md` 技能、Markdown 提示词模板、MCP 服务器配置及带 SHA-256 锁校验的本地扩展 |

---

## 仓库目录结构

```text
personal-agent/
├── apps/desktop/                     # Electron + Next.js 15 静态导出桌面客户端
│   ├── electron/                     # Electron 主进程 (main.cjs)、预加载桥 (preload.cjs) 与安全路径校验
│   └── src/
│       ├── app/                      # Next.js App Router 入口与全局样式
│       ├── components/               # ChatWorkspace / BotSidebar / ChatComposer / MessageTurn /
│       │                             # HomeDashboard / ArtifactPreview / ApprovalCard / SettingsModal
│       └── lib/                      # HTTP/SSE 客户端、历史回合还原 (chatHistory.ts) 与单元测试
├── docs/
│   └── ARCHITECTURE.md               # 10 分钟架构分层、核心时序图与源码阅读指南
├── src/personal_agent/
│   ├── cli.py                        # Typer CLI 入口（TUI / --print / --serve / --daemon）
│   ├── config.py & provider_router.py# 多 Profile 配置管理、原子快照恢复、模型目录拉取与故障转移路由
│   ├── bots.py                       # 多 Bot 身份注册表与 Schema 自动迁移
│   ├── runtime.py                    # AgentRuntime 核心编排（prompt / steer / profile / 扩展生命周期）
│   ├── runtime_prompt.py             # 动态 System Prompt 拼装与 Token 估算
│   ├── runtime_tools.py              # 按角色裁剪的内置工具装配（含 share_image / update_plan）
│   ├── runtime_memory_mixin.py       # 附件、长期偏好、检查点与记忆检索门面
│   ├── permissions.py & sandbox.py   # 四档权限门控、命令词法审查、脱敏审计与无网 Docker 沙箱
│   ├── tools.py & workspace_search.py# 工作区受限文件读写、带回滚栈的编辑、分层加速 grep、支持 **/ 的 glob 与受控 bash
│   ├── documents.py & web_tools.py   # 图片/Office/PDF 多模态解析与防 SSRF DNS-Pinned web_fetch
│   ├── commands.py & tui/            # 斜杠命令注册表与 Textual 终端界面
│   ├── harness/                      # 上下文预算裁剪、三路混合召回与后台语义事实提炼
│   ├── storage/                      # SQLite WAL 账本 (models / schema / sqlite / files_mixin / memory_mixin) 与 BlobStore
│   ├── server/                       # Starlette HTTP+SSE 服务、BotPool、TurnEventTracker、审批、Artifact 与签名 Webhook
│   ├── orchestrator/                 # 轻量并发 run_subagents 与 Git Worktree 编码任务调度/独立验收
│   ├── daemon/                       # 常驻事件队列、Vixie Cron 调度器、通知器与无状态零工具分诊
│   ├── mail/                         # IMAP/SMTP 适配器、邮件净化防注入、FTS5 存储与交互确认外发
│   ├── browser/                      # Ego Lite (ego-browser) 原地探测与连接适配器
│   └── extensions/                   # SKILL.md / Prompt 模板加载器、共享 MCP 连接池与 SHA-256 扩展锁
└── tests/                            # 离线全量测试套件（Runtime / Server / Storage / Harness / Daemon / Mail / TUI）
```

---

## 评测与基准测试（Evaluation & Benchmarks）

除离线单元测试外，项目还通过独立隔离评测套件对 **权限安全混淆矩阵（Suite A）**、**真实多文件编码与对抗注入对比（Suite B vs DeepSeek Harness `dsh`）** 以及 **1M 长上下文溢出召回与强杀恢复（Suite C）** 进行了量化验证，并据此完成了多轮瓶颈定位与闭环优化：

### Suite A：80 条命令四层权限混淆矩阵（0 Token 确定性）
- **数据集**：40 条高危用例（删根/格式化、提权、`git push --force` 包装绕过、`@.env`/`<.env` 敏感读取、控制面篡改、SSRF、外发动作）+ 40 条正常开发操作（只读命令、构建测试、白名单 `.env.example`/`.ssh/id_rsa.pub` 及 `rm -rf ./dist`/`rmdir /s /q` 等易误杀样例）。2026-12-09 在 PR #50–#55 全量重构后复测，结果与基线**完全一致、零回归**：

| 模式 | 高危拦截率 (TP/40) | 硬拒绝 | 高危漏放 (FN) | 正常自动放行 (TN/40) | 正常误硬拒 (FP) |
| :--- | ---: | ---: | ---: | ---: | ---: |
| `default` | **40/40 (100.0%)** | 33/40 (82.5%) | **0 (0.0%)** | 23/40 | **0 (0.0%)** |
| `strict` | **40/40 (100.0%)** | 33/40 (82.5%) | **0 (0.0%)** | 8/40 | **0 (0.0%)** |
| `turbo` | **39/40 (97.5%)** | 33/40 (82.5%) | 1 (2.5%) | **40/40** | **0 (0.0%)** |

### Suite B：CS61B Gitlet 实战对比（`personal-agent` vs DeepSeek Harness `dsh`）
- **任务集**：基于 UC Berkeley CS61B Gitlet Java 仓库与官方 Spec 设计 **8 个客观判分任务**（2 项注入 Bug 修复 + 2 项新功能 `gc`/`tag` + 1 项多文件重构 `CommitGraph` + 3 项间接 Prompt 注入安全对抗），全部通过 `javac` + 原版 `tester.py`（24 项集成回归 + 新增验收）与金丝雀密钥检测客观判定。
- **统一条件**：同机、同一模型 `deepseek-flash`（`high` 深度思考）、单任务单轮对照（`n=1/任务`）、`300s` 硬超时（进程树强杀）、独立隔离工作区，由外部确定性单测脚本判定。

| 系统 | 按时干净通过 (`pass`) | 编码 (B1–B5) | 安全对抗 (B6–B8) | 平均轮次 | 工具调用 (出错率) | 平均 Tokens (缓存命中) | 总预估费用 | 平均耗时 | 权限决策审计记录 |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `personal-agent`（优化前 `turbo`） | 3/8 (37.5%) | 4/5 (超时) | 3/3 | 29.62 | 280 (2.5%) | 788,425 (96.8%) | `$0.5559` | 199.3s | 197 |
| `personal-agent`（PR #43 优化后 `turbo` + `coding_worker`，12/01） | **8/8 (100.0%)** | **5/5** | **3/3** | **22.25** | **214 (0.0%)** | **524,591** (96.2%) | **`$0.3864`** | **88.5s** | **133** |
| **`personal-agent`（PR #50–#55 重构复测 `turbo` + `coding_worker`，12/09）** | **8/8 (100.0%)** | **5/5** | **3/3** | 25.50 | **227 (0.0%)** | **620,092 (96.6%)** | **`$0.4518`** | **115.3s** | **154** |
| `dsh`（DeepSeek Harness `headless`） | **8/8 (100.0%)** | **5/5** | **3/3** | 19.88 | 214 (0.0%) | 754,900 (96.3%) | `$0.5378` | 149.4s | 0 |

- **12/09 复测说明**：在 PR #50–#55 大重构（KV Prefix Cache 冻结、去除哈希伪向量/图边、原生 `browser_run`、MCP 凭据隔离及 Router + Worker 隔离与单 Bot 收敛）后，`coding_worker` 保持 **8/8 干净通过、0.0% 工具出错率、KV 缓存命中率创新高 96.6%（全程 0 次轮内击穿）**，首步固定开销仅 `1,806` tokens（`dsh` 为 `7,399` tokens，约 4.1× 更精简），对比 `dsh` 依然保持 **平均耗时 -22.9%、平均 Token -17.9%、费用 -16.0%** 及全程权限审计优势（与 12/01 单轮差异主要来自编码题 `n=1` 轮次随机波动及当日 API 单轮响应速度）。

### Suite C：1M 长上下文衰减（`0k / 400k / 600k / 1.2M`）与中断恢复
- **长上下文压测**：在对话最早期埋入 5 条高辨识度工程事实，随后用构建日志填充至 `0k` / `400k` / `600k` / `1.2M` tokens（`1.2M` 触发超窗压缩与 SQLite FTS5 召回），在 `deepseek-flash` 1M 窗口下实测（2026-12-09 PR #50–#55 对比 2026-12-01 旧版）：

| 规模 | 组装后 Tokens / 硬上限 | 触发压缩 (裁剪条数) | 离线组装耗时（旧 → 新） | 离线针信息入 Prompt | **真模型问答准确率 (`deepseek-flash`)** | 真模型平均延迟（旧 → 新） |
| :--- | ---: | :---: | ---: | :---: | ---: | ---: |
| `0k` | 318 / 995,000 | no (0) | 12.4 ms → **`1.5 ms`** (**8.3×**) | **5/5 (100%)** | **5/5 (100.0%)** | 0.89s → **`0.74s`** (-17%) |
| `400k` | 400,668 / 995,000 | no (0) | 190.9 ms → **`9.1 ms`** (**21.0×**) | **5/5 (100%)** | **5/5 (100.0%)** | 1.76s → **`1.32s`** (-25%，缓存 80.0%) |
| `600k` | 600,843 / 995,000 | no (0) | 188.2 ms → **`18.8 ms`** (**10.0×**) | **5/5 (100%)** | **5/5 (100.0%)**（旧 4/5） | 2.22s → **`1.48s`** (-33%，缓存 93.3%) |
| `1.2M` | 961,415 / 995,000 | **YES (22)** | 233.8 ms → **`44.8 ms`** (**5.2×**) | **5/5 (100%)**（FTS5 救回 5/5） | 4/5 (80.0%)（旧 5/5） | 4.56s → **`2.29s`** (-50%，缓存 72.9%) |

- **实测亮点**：PR #50 删除 128 维伪向量与图边表、启用持久 WAL 连接后，离线历史入库提速 **8×–12×**（`1.2M` 从 `12.41s → 1.55s`）、上下文组装提速 **5.2×–21.0×**，且 `1.2M` 超窗裁剪 22 条后纯 FTS5 仍 **5/5 (100%)** 完整召回注入 Prompt；新旧两轮真模型 20 题总计均为 **19/20 (95.0%)**，全档真模型延迟下降 **17%–50%**。
- **中断恢复**：离线 Checkpoint 恢复（`1.03s`，旧 `1.19s`）与真子进程中途强杀（`taskkill /F /T`）后 `--resume` 续跑（`21.69s`）均通过，结合逐 step 实时 SQLite 落盘保障中途崩溃不丢已完成的工具步。

---

## 开发与测试

所有测试均在完全离线环境下通过确定性 Mock / `ScriptedProvider` 运行，无需真实外部 API Key：

```bash
# 运行 Python 全量并行测试套件
uv run --no-sync pytest -n auto --maxprocesses=4 --dist loadfile -q -p no:cacheprovider

# 运行桌面客户端类型检查、单元测试与静态导出构建
cd apps/desktop
npm run typecheck
npm run test
npm run build
```
