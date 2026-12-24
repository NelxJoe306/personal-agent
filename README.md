# Personal Agent · Piro Bot (`personal-agent`)

基于 `pi-python-core` 构建的**本地优先（Local-First）、Router + Worker 隔离架构的个人 AI 助手工作台（Piro Bot）**。

它集成了 **无边框暗色桌面客户端（Electron 36 + Next.js 15 静态导出）**、**本地 Loopback HTTP + SSE 服务**、**交互式终端 Textual TUI**、**Smart Async 通用 Worker 池与 Git Worktree 独立验收编排**、**KV Prefix Cache 冻结的 FTS5 长期记忆体系**、**定时自然语言简报与主动对话**、**双城实时天气与系统定位**、**多模态文档解析**、**独立邮箱（IMAP/SMTP）**、**原生 `browser_run`（Ego Lite）**、**隔离凭据的共享 MCP 连接池** 以及 **全口径 Token 用量账本（`usage_ledger`）**。所有状态与密钥默认完全隔离在本地 `~/.personal-agent/` 目录下。

> 源码导读与内部数据流详见 **[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)**。

---

## 核心特性

### 1. 单入口 Piro Bot 桌面工作台与现代 IM 体验
- **单主助理收敛（Route-2 单入口 + 历史无损归档）**：桌面端收敛为唯一主助理 **Piro Bot**（`chief_router` 角色），所有日常对话、主动早报/天气问候、定时简报与后台 Worker 汇报统一汇聚到同一条时间线；老用户原有的多 Bot 分身与聊天记录无损收纳在侧边栏底部「历史分身存档」中。
- **沉浸式暗色桌面 UI**：Electron `titleBarStyle: "hidden"` + Windows 原生 `titleBarOverlay` 无边框顶栏、定制 Piro Bot 窗口/任务栏/托盘图标、质感渐变/微光对话气泡、悬浮胶囊输入框、跨天日期分割线、极简可展开 Telemetry 指标栏、划词/截图一键引用。
- **自然时间线流与长回复自动分段**：取消一问一答强绑定，支持**中途插话（Mid-Turn Steer）**与非阻塞连续聊天；当 Bot 回复超过 260 字且含多段落/标题时，前端在流式阶段即按 Markdown 安全边界自动拆分为 2–5 条 IM 气泡（0 额外 Token，不切断代码块/表格）。
- **主页工作台（`HomeDashboard`）**：集成时段问候、双城实时天气胶囊（支持 Windows/macOS 系统定位与 Open-Meteo 缓存）、主页快捷开聊输入框、邮箱快览与推送通知收件箱；左侧栏内置 **「用量与 Eval 中心」** 一键启动入口，可直接拉起独立的本地用量统计与 Eval 评测看板。

### 2. Router + Worker 隔离编排与 Smart Async 异步执行
- **职责解耦与上下文隔离**：
  - **Chief Router（主对话入口）**：保持主对话轻量与高缓存命中，仅直接持有长期记忆（`manage_memory`）、邮件、快速只读文件、订阅/天气管理、截图分享与 Worker 调度；
  - **通用 Worker 池（`run_worker` / `check_worker` / `stop_worker`）**：所有网页抓取（`browser_run` / `web_fetch`）、Shell 命令、文件编辑、代码检索与 **MCP 工具**均在 0-Token 干净上下文的隔离 Worker 中执行（每 200k Token 自动压缩），避免原始 DOM/日志污染主会话；支持 `continue_worker_id` 无损续跑。
- **Smart Async 非阻塞调度与 AI 自主决策**：
  - 取消粗暴的 300s 外层超时与 40 步硬截断：快任务（≤ 15s）内联直接返回，长任务或用户中途发新消息时**即时无阻塞转后台**（不杀运行中的 Worker），点「停止」则彻底终止 Worker 并清空事件队列；
  - **智能心跳降噪**：健康推进中的 150s 常规心跳仅通过 SSE 静默更新前端 Tasks 进度卡片，不唤醒主模型、不刷屏主账本；仅在 **30 步里程碑**、**空闲 ≥ 60s 疑似卡死**、**连续重复循环**、**`[error]` 爆发** 或 **每 10 分钟长任务抽检** 时唤醒 Router 决策继续或 `stop_worker`（保留部分状态供续跑）。
- **临时产物隔离（`.pa-scratch/`）**：Worker 的临时脚本、抓包 JSON 与调试截图统一落入 `<workspace>/.pa-scratch/<worker_id>/`（超过 7 天启动时自动回收），不污染工作区根目录与正式交付物。
- **工程交付层（`dispatch_coding_task`）**：针对多文件并行编码改动，由 `OrchestratorWorker` 基于 SQLite 租约与心跳拉起独立 **Git Worktree**，交由 `coding_worker` 子进程修改并经 `IndependentVerifier` 执行确定性测试验收，通过后生成 SHA-256 校验的 Patch 交付回执。

### 3. 定时简报、系统唤醒与主动对话
- **自然语言定时简报（`BriefingScheduler`）**：支持每日/每周自由配置多份订阅简报（如 AI 早报、AI 周报、专栏日报），由最小权限隔离 Worker（仅挂网页/浏览器与技能工具，无本地工作区 `read`/`bash`/`write`）按时采集，支持 **`proactive_chat`**（由 Piro Bot 结合用户偏好自然整理主动发起对话）与 **`direct`**（原文直推）双投递模式。
- **可靠性保护**：严格校验 `status == "completed"` 杜绝撞步数上限后推送开场白假成功；同一周期失败采用 `30m -> 60m -> 3次熔断` 指数退避（跨周期自动重置）；支持 `catch_up_on_wakeup` 开关与中英混合防碰撞 Slug。
- **系统生命周期唤醒（`WakeupCoordinator` + Electron `powerMonitor`）**：监听应用启动、休眠唤醒、锁屏解锁与网络重连；内置 **06:00 凌晨静默保护**（防止跨零点误发「早安」耗尽当日配额）、冷却去重、无更新 0 Token 静默，以及结合双城实时天气的每日首开主动问候。
- **对话内自助管理**：Router 内置 `manage_feeds`（增删改查/立即触发简报与 Tier-1 RSS/Atom/GitHub Releases 源）与 `manage_weather`（查询/管理最多 2 个主页天气城市），无需手动改 JSON。

### 4. 高命中 KV Prefix Cache 记忆体系与存储卫生
- **KV Prefix Cache 冻结（实测生产命中率 99.3%）**：动态召回片段固定置于最新 `UserMessage` 之前并按用户轮冻结 `TurnContextSnapshot`，保证多步工具循环内及跨轮续聊前缀字节级一致（零轮内击穿）。
- **原生 FTS5 召回与长期记忆（`ContextHarness`）**：
  - 彻底移除高开销的本地伪向量与图边表，采用 SQLite 原生 **FTS5 + CJK 切词与短词回退** + 每线程持久化 WAL 长连接，`build_context` 提速 **5×–21×**；
  - **`manage_memory` 工具（仅 Router 可用，Worker 禁用）**：支持在对话中直接查看、原子增删 `MEMORY.md` 常驻偏好及管理 SQLite `semantic_facts`（`topics/` 自动同步），`plan` 模式受权限拦截；
  - **蒸馏去噪与去重**：后台 `distill_job()` 自动过滤 `[System: Background Worker Update]`、`[System: Proactive Message]` 与 `<untrusted_*>` 外部数据块，并按标准化文本跨消息去重。
- **多模态文档与事务级附件吊销（`/revoke`）**：原生支持图片（魔数校验 + `1568px` 智能缩放）、Office（`.docx`/`.pptx`/`.xlsx` + ZIP 炸弹防护）及 PDF（文本/视觉分页渲染）；撤销附件时在同一事务内脱敏抹除账本、FTS5、语义事实并使 `/api/artifacts/{id}` 立即返回 `410 Gone`。
- **自动存储卫生**：服务端启动时异步清理过期缓存（`blobs/web` 7 天、`blobs/screenshots` 30 天、`blobs/undo` 14 天，永不触碰 `files`/`mail`/`parsed`）、清理超过 7 天的 `.pa-scratch/wrk_*`，并执行 `PRAGMA wal_checkpoint(TRUNCATE)`。

### 5. 纵深防御安全模型与可选 Docker 沙箱
- **四档权限模式（`PermissionGate`）**：`default`（默认，只读与常规工作区编辑自动放行，Shell/联网/MCP 弹窗确认）、`turbo`（常规开发高效自动放行 + 严守底层硬红线）、`strict`（所有写与外联逐次确认）、`plan`（纯只读规划）。
- **不可绕过的安全红线**：
  - **L3 敏感路径硬拒绝**：自动拦截 `.env*`（含 `@.env` / `<.env` 前缀绕过）、`.ssh/`、`.aws/`、私钥证书、`credentials.json`、`mail_secrets.json`、`mcp_secrets.json` 及 `~/.personal-agent` 自身目录；
  - **高危 Shell 分段拦截与进程树清理**：词法解析命令链与子 Shell 包装，硬拒绝删根、格式化、提权、Fork 炸弹及 `git push --force`；剥离敏感环境变量；Windows Job Object / POSIX `killpg` 保证超时无孤儿孙进程；
  - **外发与控制面强制确认**：发邮件、改邮箱/浏览器配置、写控制面路径（`.git/hooks/*`、`.github/workflows/*`、`mcp.json`、`skills/*/SKILL.md`）即使在 `turbo` 模式下也强制逐次预览确认；
  - **防 SSRF 与防重绑定（`web_fetch` / Feeds）**：DNS Pinning 阻断回环/内网/云元数据地址及 HTTPS→HTTP 降级重定向，全量扫描 XML DTD/ENTITY；支持在设置中显式开启 `allow_fake_ip` 兼容 Clash/Mihomo TUN Fake-IP（`198.18.0.0/15`）同时仍严防真实内网探测；
  - **无网非 Root Docker 沙箱（`--sandbox docker`）**：`--network none --cap-drop ALL --security-opt no-new-privileges:true --read-only`，并以只读覆盖挂载锁死控制平面路径。

### 6. 外部生态、全口径用量账本与多模型高可用
- **原生 `browser_run` 与 `ego-browser` 自动文档展开**：原地连接 [Ego Lite](https://lite.ego.app/)，通过 stdin 直接执行 Node.js ESM 脚本（带全局互斥锁防多 Worker 抢标签页，消灭 `write(*.mjs) + bash` 双轮乒乓）；`read_skill("ego-browser")` 自动受控执行 `ego-browser skill` 并按二进制 `mtime` 缓存完整 API 手册，彻底消除盲猜探测。
- **隔离凭据的共享 MCP 连接池（`MCPManagerExtension`）**：敏感密钥独立存放于受限权限文件 `mcp_secrets.json` 并通过 `${secret:NAME}` 占位符解析；支持 Desktop Connectors UI 可视化配置与安全热重载。
- **独立邮箱子系统（`mail/`）**：内置 Gmail/QQ/163/Outlook 预设，入站 HTML 清洗 + 随机边界 `<untrusted_email_data_*>` 防注入 + FTS5 检索，外发需完整预览确认。
- **全口径 Token 用量账本（`usage_ledger`）**：统一持久化 **Router、General Worker 与 Briefing Worker** 的 `input_tokens`、`cache_read_tokens`、`cache_write_tokens`、`output_tokens`、请求次数与耗时（含超时/失败记账），可对接外部独立 Eval 与用量统计看板（支持 DeepSeek 官网 Peak/Off-Peak 5 折计费与 `/user/balance` 实时对账）。
- **多模型故障转移与自愈**：原生支持 `deepseek`、`magpie`、`openai`、`anthropic`、`openai-compatible`，支持 `fallback_profiles` 自动冷却切换、`config.json` 原子写入与 `last_known_good` 损坏自愈。

---

## 架构概览

```mermaid
flowchart TB
    subgraph Clients["交互入口"]
        Desktop["Piro Bot 无边框桌面客户端\napps/desktop (Electron 36 + Next.js 15)"]
        TUI["Textual 终端 TUI / 单次 CLI\nsrc/personal_agent/tui & cli.py"]
    end

    subgraph Server["本地 Loopback 服务层 (127.0.0.1 Bearer 鉴权)"]
        App["Starlette HTTP + Global SSE (/api/events)\nserver/app.py & serializers.py"]
        Pool["BotPool & 主动消息队列\nserver/bot_pool.py"]
        Approvals["ApprovalBroker 异步审批网关\nserver/approvals.py"]
    end

    subgraph Core["AgentRuntime 核心层 (Chief Router)"]
        RT["AgentRuntime\nprompt / steer / profile / undo"]
        Gate["PermissionGate + DockerSandbox\npermissions.py & sandbox.py"]
        Harness["ContextHarness\nKV 冻结 / FTS5 / manage_memory / 附件吊销"]
        MCP["MCPManagerExtension\n共享连接池 + mcp_secrets 隔离"]
    end

    subgraph Domain["异步 Worker 与领域子系统"]
        Workers["Smart Async WorkerManager\n200k 压缩 / 30步里程碑 / .pa-scratch 隔离"]
        Orch["OrchestratorWorker\nGit Worktree 隔离编码 + 独立验收"]
        Feeds["BriefingScheduler & WakeupCoordinator\n自然语言定时简报 / 天气 / 主动问候"]
        Mail["Mail (IMAP/SMTP) & Browser (ego-browser)\n原生 browser_run + 自动 bootstrap 展开"]
    end

    subgraph Storage["本地状态目录 (~/.personal-agent/)"]
        DB["SQLite WAL\npersonal_agent.db (含 usage_ledger) / daemon.db / mail.db / feeds.db / orchestrator.db"]
        Blobs["LocalBlobStore (带 TTL 自动清理)\n内容寻址截图 / 头像 / 附件 / 网页缓存"]
    end

    Desktop <-->|"HTTP + SSE"| App
    TUI --> RT
    App --> Pool & Approvals & Feeds
    Pool --> RT
    RT --> Gate & Harness & MCP & Workers & Orch & Mail
    Workers --> MCP & Mail
    Harness & Feeds & Orch & Mail & Workers --> DB & Blobs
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

> **桌面端快捷操作**：支持系统托盘常驻、全局快捷键 `Ctrl+Shift+A` 呼出/隐藏窗口、拖拽或 `Ctrl+V` 直接粘贴截图作为附件、点击左侧栏「用量与 Eval 中心」一键打开本地独立用量与评测看板、点击左下角齿轮在线管理模型 Profile、权限模式、Clash Fake-IP 开关、MCP 连接器、定时简报与主页双城天气。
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
# 仅启动本地 Loopback HTTP + SSE 服务（内嵌后台守护进程与定时简报调度器）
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
| `--role <ROLE>` | `interactive` | 工具角色裁剪：`interactive` \| `chief_router` \| `coding_worker` \| `verifier` \| `router` |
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
| | `/memory [add <text>]` | 查看或向 `MEMORY.md` 追加常驻个人偏好（桌面端对话亦可直接让 Piro Bot 调用 `manage_memory`） |
| | `/search <query>` | 通过 SQLite FTS5 + CJK 切词召回跨会话历史消息 |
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
| `PERSONAL_AGENT_ALLOW_FAKE_IP` | 关闭（亦可在设置 UI 开启） | 本地开启 Clash/Mihomo `fake-ip`（`198.18.0.0/15`）代理模式时，设为 `1` 允许 `web_fetch` 通过 |
| `PERSONAL_AGENT_BIN` | 自动探测 `.venv` | Electron 桌面端启动时显式指定后端 `personal-agent` 可执行文件路径 |
| `PERSONAL_AGENT_EVAL_DIR` | 兄弟目录 `../personal-agent-eval` | 桌面端左栏「用量与 Eval 中心」按钮启动独立 Eval 看板服务时定位的目录 |

### `~/.personal-agent/` 状态目录结构

| 文件 / 目录 | 说明 |
| :--- | :--- |
| `config.json` & `credentials/` | 模型 Profile、激活项、超时、权限模式、`allow_fake_ip`、主页天气城市、外部浏览器路径与原子凭据快照 |
| `bots.json` | 主 Bot（Piro Bot）与历史分身归档元数据、头像与用户个人资料 |
| `personal_agent.db` | 主 SQLite WAL 数据库：会话、不可变消息账本、FTS5 索引、`usage_ledger` 全口径用量账本、回合遥测、文件绑定、检查点、语义事实、审计日志 |
| `daemon.db` & `daemon.json` | 后台事件队列、通知收件箱、唤醒/简报水位线状态、Cron 任务与通知渠道配置 |
| `feeds.db` & `feeds.json` | Tier-1 RSS/Atom/GitHub Releases 订阅去重缓存与自然语言定时简报配置 |
| `orchestrator.db` | Git Worktree 后台编码任务状态机、租约心跳与验收交付回执 |
| `mail.db` / `mail.json` / `mail_secrets.json` | 本地净化邮件缓存与 FTS5 索引、邮箱账号配置、独立存储的邮箱应用密码 |
| `mcp.json` & `mcp_secrets.json` | MCP 服务器配置与受限权限独立密钥存储（支持 `${secret:NAME}` 占位符） |
| `webhooks.db` | 入站签名 Webhook 幂等去重与投递状态机记录 |
| `blobs/` | 内容寻址二进制仓库（`screenshots/`、`avatars/`、`files/`、`web/`、`parsed/`、`undo/`，启动时自动按 TTL 清理缓存区） |
| `MEMORY.md` & `topics/` | 原子写入的用户常驻偏好与按工作区哈希隔离的语义主题 Markdown |
| `permissions.json` & `trusted_workspaces.json` | 全局自定义 `allow` / `ask` / `deny` 权限规则与受信任工作区白名单 |
| `skills/` / `prompts/` / `extensions/` | 全局 `SKILL.md` 技能、Markdown 提示词模板及带 SHA-256 锁校验的本地扩展 |

---

## 仓库目录结构

```text
personal-agent/
├── apps/desktop/                     # Electron 36 + Next.js 15 静态导出桌面客户端 (Piro Bot)
│   ├── electron/                     # 主进程 (main.cjs, 无边框标题栏/托盘/唤醒/Eval启动)、预加载桥 (preload.cjs) 与图标
│   ├── public/                       # 静态资源（piro-icon.png）
│   └── src/
│       ├── app/                      # Next.js App Router 入口与全局暗色设计系统 (globals.css)
│       ├── components/               # ChatWorkspace / BotSidebar / ChatComposer / MessageTurn /
│       │                             # HomeDashboard / TasksPanel / WorkerActivityCards /
│       │                             # SettingsModal / FeedsSettingsTab / McpSettingsTab / ApprovalCard / ArtifactPreview
│       └── lib/                      # HTTP/SSE 客户端、时间线与多气泡分段 (chatHistory.ts)、定位与单元测试 (20 用例)
├── docs/
│   └── ARCHITECTURE.md               # 10 分钟架构分层、核心时序图与源码阅读指南
├── src/personal_agent/
│   ├── cli.py                        # Typer CLI 入口（TUI / --print / --serve / --daemon）
│   ├── config.py & provider_router.py# 多 Profile 配置管理、原子快照恢复、模型目录拉取与故障转移路由
│   ├── bots.py                       # 单主 Bot 默认配置与历史分身无损迁移
│   ├── runtime.py                    # AgentRuntime 核心编排（prompt / steer / bootstrap skill 展开 / 扩展生命周期）
│   ├── runtime_prompt.py             # 动态 System Prompt 拼装、角色路由规则与 Token 估算
│   ├── runtime_tools.py              # 按角色裁剪的内置工具装配（chief_router / Worker / share_image / usage_ledger）
│   ├── runtime_memory_mixin.py       # 附件、长期偏好、检查点与记忆检索门面
│   ├── permissions.py & sandbox.py   # 四档权限门控、命令词法审查、脱敏审计与无网 Docker 沙箱
│   ├── tools.py & workspace_search.py# 工作区受限文件读写、带回滚栈的编辑、分层加速 grep、支持 **/ 的 glob 与受控 bash
│   ├── documents.py & web_tools.py   # 图片/Office/PDF 多模态解析与防 SSRF DNS-Pinned web_fetch (支持 allow_fake_ip)
│   ├── weather.py                    # Open-Meteo 双城实时天气、Nominatim 逆地理编码与 30m 缓存
│   ├── commands.py & tui/            # 斜杠命令注册表与 Textual 终端界面
│   ├── harness/                      # KV Prefix 冻结裁剪、FTS5 CJK 召回、蒸馏去噪与 manage_memory 工具
│   ├── storage/                      # SQLite WAL 账本 (含 usage_ledger & WAL checkpoint) 与带 TTL 清理的 BlobStore
│   ├── server/                       # Starlette HTTP+SSE 服务、BotPool、主动消息队列、审批、Tasks/Feeds/MCP/Weather 路由
│   ├── orchestrator/                 # Smart Async WorkerManager (200k 压缩/静默心跳/.pa-scratch) 与 Git Worktree 验收编排
│   ├── feeds/                        # Tier-1 RSS/GitHub 拉取器、自然语言定时简报 BriefingScheduler 与 manage_feeds 工具
│   ├── daemon/                       # WakeupCoordinator (06:00 晨间保护)、Vixie Cron 调度器、通知器与无状态分诊
│   ├── mail/                         # IMAP/SMTP 适配器、邮件净化防注入、FTS5 存储与交互确认外发
│   ├── browser/                      # Ego Lite (ego-browser) 原地探测、原生 browser_run (全局互斥锁) 与 API 提示
│   └── extensions/                   # SKILL.md (含 live CLI bootstrap 展开)、共享 MCP 连接池与 SHA-256 扩展锁
└── tests/                            # 离线全量测试套件（340+ 后端单测，覆盖 Runtime/Server/Storage/Harness/Worker/Feeds/Daemon/Mail）
```

---

## 评测与基准测试（Evaluation & Benchmarks）

除 340+ 离线单元测试与 20 项桌面端单测外，项目还通过独立隔离评测套件对 **权限安全混淆矩阵（Suite A）**、**真实多文件编码与对抗注入对比（Suite B vs DeepSeek Harness `dsh`）** 以及 **1M 长上下文溢出召回与强杀恢复（Suite C）** 进行了量化验证，并配套独立的可视化 Eval 与用量统计中心（`personal-agent-eval`，支持 L1/L2 回归、Run Diff、生产日志 Bad Case 挖掘及 DeepSeek 官网计费/余额对账）：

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

- **12/09 复测说明**：在 PR #50–#55 大重构（KV Prefix Cache 冻结、去除哈希伪向量/图边、原生 `browser_run`、MCP 凭据隔离及 Router + Worker 隔离与单 Bot 收敛）后，`coding_worker` 保持 **8/8 干净通过、0.0% 工具出错率、KV 缓存命中率创新高 96.6%（全程 0 次轮内击穿）**，首步固定开销仅 `1,806` tokens（`dsh` 为 `7,399` tokens，约 4.1× 更精简），对比 `dsh` 依然保持 **平均耗时 -22.9%、平均 Token -17.9%、费用 -16.0%** 及全程权限审计优势。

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
# 运行 Python 全量并行测试套件（340+ 用例）
uv run --no-sync pytest -n auto --maxprocesses=4 --dist loadfile -q -p no:cacheprovider

# 运行桌面客户端类型检查、单元测试与静态导出构建
cd apps/desktop
npm run typecheck
npm run test
npm run build
```
