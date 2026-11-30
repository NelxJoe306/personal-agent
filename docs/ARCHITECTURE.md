# Personal Agent 架构与源码导读

本文档面向仓库维护者与代码审阅者，用约 10 分钟梳理 `personal-agent` 的分层边界、核心数据流、磁盘状态目录与推荐阅读顺序。

---

## 1. 整体分层图

```mermaid
flowchart TB
    subgraph UI["前端与交互入口"]
        Desktop["Desktop UI (Electron + Next.js)\napps/desktop/src/components/ChatWorkspace.tsx"]
        CLI["CLI / Textual TUI (保留备用与测试)\nsrc/personal_agent/cli.py + tui/app.py"]
    end

    subgraph Server["本地 HTTP + SSE 服务层 (src/personal_agent/server/)"]
        App["app.py\n装配路由 / 聊天 / 全局 SSE / 内嵌 Daemon"]
        Pool["bot_pool.py\nBotPool 多 Bot 并发槽位 + GlobalEventHub"]
        Routes["routes_bots.py + routes_workspace.py\nBot/Profile/Home 与 Session/Model/File/Approval 路由"]
        Serial["serializers.py\nTurnEventTracker 统一事件流与遥测持久化"]
    end

    subgraph Core["Agent 核心运行时"]
        Runtime["runtime.py (AgentRuntime)\n会话/模型切换/prompt/steer/扩展生命周期"]
        RPrompt["runtime_prompt.py\nSystem Prompt 与 Token 估算"]
        RTools["runtime_tools.py\n按角色装配内置工具 (interactive/verifier/router)"]
        RMem["runtime_memory_mixin.py\n文件附件/记忆/Checkpoint/检索门面"]
        Perm["permissions.py\nPermissionGate (default/strict/plan/turbo)"]
        MCP["extensions/mcp.py\nMCPManagerExtension 共享连接池 + 逐 Bot 权限包装"]
    end

    subgraph Subsystems["领域子系统"]
        Bots["bots.py\nBotStore (bot_chief 统一推送 + v1→v2 迁移)"]
        Harness["harness/\nContextHarness (预算压缩/三路召回/提炼)"]
        Daemon["daemon/\nStatelessTriageRouterHandler / Cron / Notifiers"]
        Orch["orchestrator/\n轻量并行 subagent + Git Worktree 编码任务"]
        Mail["mail/ & browser/\n独立 IMAP/SMTP 邮箱 + ego-browser 集成"]
    end

    subgraph Storage["本地持久化 (~/.personal-agent/)"]
        SQLite["storage/sqlite.py (+ models/schema/mixins)\nSQLite WAL 账本 + FTS5 + 语义向量 + 遥测"]
        Blobs["storage/blobs.py\nLocalBlobStore (截图/头像/附件二进制)"]
    end

    Desktop <-->|"HTTP + /api/events SSE"| App
    CLI --> Runtime
    App --> Pool
    App --> Routes
    App --> Serial
    Pool --> Runtime
    Runtime --> RPrompt & RTools & RMem & Perm & MCP
    Runtime --> Harness & Orch & Mail
    App --> Bots & Daemon
    Harness & Bots --> SQLite & Blobs
    Daemon --> SQLite
```

---

## 2. 目录与模块职责索引

### 核心主路径（Desktop 日常使用必经）

| 路径 | 职责 | 阅读重点 |
| --- | --- | --- |
| `src/personal_agent/bots.py` | 多 Bot 身份与用户资料注册表 | `BotStore`、置顶主 Bot `bot_chief`（统一接收后台推送）、`v1 -> v2` 自动迁移 |
| `src/personal_agent/server/app.py` | Starlette 应用装配、聊天与全局 SSE、内嵌守护进程 | `create_server_app`、`api_chat_send`、`api_global_events`、`_lifespan` |
| `src/personal_agent/server/bot_pool.py` | 多 Bot 独立运行时槽位与全局事件广播 | `BotPool`（每 Bot 独立 `AgentRuntime` + `deepcopy(config)` + 共享 `mcp_ext`）、`GlobalEventHub` |
| `src/personal_agent/server/serializers.py` | 消息/通知序列化与回合事件追踪 | `TurnEventTracker`（`api_chat_send` 与 `api_chat_stream` 共享，负责 TTFT/缓存命中率/遥测落盘） |
| `src/personal_agent/server/routes_bots.py` | Bot CRUD、激活、重置、头像上传、Home 面板与邮箱同步 | `build_bot_and_home_routes` |
| `src/personal_agent/server/routes_workspace.py` | Session、模型 Profile、文件附件、Artifact、扩展与审批接口 | `build_workspace_routes`、按 `bot_id` 隔离的文件路由 |
| `src/personal_agent/runtime.py` | `AgentRuntime` 生命周期主类 | `prompt`、`steer`、`select_profile`、`ensure_extensions_setup`、`aclose` |
| `src/personal_agent/runtime_prompt.py` | System Prompt 拼装与上下文 Token 估算 | `build_effective_system_prompt` |
| `src/personal_agent/runtime_tools.py` | 内置工具装配（按角色分级裁剪） | `assemble_builtin_tools`、`share_image`、`update_plan` |
| `src/personal_agent/runtime_memory_mixin.py` | 文件绑定、Checkpoint、三路记忆召回门面 | `_RuntimeMemoryAndFilesMixin` |
| `src/personal_agent/extensions/mcp.py` | MCP Server 连接池与安全隔离 | `MCPManagerExtension`（单 owner task 管理 `AsyncExitStack`、`tools_for_gate`、原子 reload） |
| `src/personal_agent/storage/` | SQLite WAL 账本与本地二进制存储 | `models.py`（数据结构）、`schema.py`（建表/迁移）、`sqlite.py`（会话/账本/FTS/遥测）、`files_mixin.py`（撤回与脱敏）、`memory_mixin.py`（向量/图谱/提炼队列）、`blobs.py` |
| `apps/desktop/src/components/ChatWorkspace.tsx` | 桌面端核心状态编排与全局 SSE 消费 | `turnsByBot`、`busyByBot`、后台并发更新与中途插话 |
| `apps/desktop/src/components/BotSidebar.tsx` | 左侧可折叠 Bot 列表、置顶总管家卡片、搜索与设置入口 | 纯视图组件 |
| `apps/desktop/src/components/ChatComposer.tsx` | 底部输入框、引用预览、文件附件上传与发送/插话/中止按钮 | 纯视图组件 |
| `apps/desktop/src/lib/chatHistory.ts` | 历史消息转回合结构、引用解析与遥测还原 | `storedMessagesToTurns`、`parseQuotedMessage` |

### 独立子系统与备用入口

| 路径 | 职责 | 说明 |
| --- | --- | --- |
| `src/personal_agent/daemon/` | 后台事件队列、Cron 调度、通知器与分诊路由 | 桌面端内嵌模式使用 `StatelessTriageRouterHandler`（零工具一次性分诊）；独立 CLI `--daemon` 保留 `PersistentRouterSessionHandler` |
| `src/personal_agent/harness/` | 上下文窗口预算、历史压缩、三路记忆召回与后台提炼 | 所有 Bot 共享同一套 `MEMORY.md`、语义事实与账本检索 |
| `src/personal_agent/orchestrator/` | 两层子代理调度 | `run_subagents`（轻量并发调研/评审）与 `dispatch_coding_task`（独立 Git Worktree 编码 + 验收） |
| `src/personal_agent/mail/` & `browser/` | 独立邮箱（IMAP/SMTP）与外部浏览器（ego-browser）集成 | 通过工具按需调用 |
| `src/personal_agent/tui/` & `commands.py` | Textual 终端 TUI 与斜杠命令 | 保留用于 CLI 备用及回归测试 |

---

## 3. 三条核心数据流

### 3.1 多 Bot 并发对话与中途插话（Steer）

```mermaid
sequenceDiagram
    participant UI as Desktop ChatWorkspace
    participant API as POST /api/chat/send
    participant Pool as BotPool (per-Bot BotSlot)
    participant RT as AgentRuntime (slot.runtime)
    participant SSE as GET /api/events (GlobalEventHub)

    UI->>API: { bot_id, message }
    API->>Pool: ensure_slot(bot) + acquire slot.send_lock
    alt Bot 当前空闲
        API->>RT: resume_session(bot.session_id) + sync_slot_config
        API-->>UI: 202 { status: "started", turn_id }
        Note over RT,SSE: 后台 Task 运行 rt.prompt()，通过 TurnEventTracker 持续推送
        RT-->>SSE: bot_turn_start / bot_thinking_delta / bot_text_delta / bot_tool_*
        RT-->>SSE: bot_telemetry (含 ttft_ms / cache_hit_rate，同步落盘 SQLite) + bot_turn_end
    else Bot 正在回复中
        API->>RT: rt.steer(message) (未进入循环则暂存 pending_steers)
        API-->>SSE: bot_steered
        API-->>UI: 202 { status: "steered", turn_id }
    end
```

### 3.2 多 Bot 共享 MCP 连接池与逐 Bot 权限隔离

- 主 `AgentRuntime` 持有唯一一份 `MCPManagerExtension`（单一 `_owner_task` 负责 `AsyncExitStack` 建连、原子 `reload` 与关闭，满足 `anyio` cancel-scope 约束）。
- `BotPool` 为其他 Bot 创建子 `AgentRuntime` 时传入 `shared_mcp_ext=runtime.mcp_ext`，子槽位不接管其生命周期（关闭/删除子 Bot 不会误关底层连接）。
- 组装工具时每个 Bot 调用 `mcp_ext.tools_for_gate(self.permissions)`：底层复用同一条 MCP 通道，但每次工具调用前都经过该 Bot 自己的 `PermissionGate`，审批卡片按 `bot_id` 精确路由到对应聊天窗口。

### 3.3 后台事件无状态分诊 → 主 Bot（「总管家」）推送

- 内嵌守护进程（`server/app.py:_lifespan`）拉取邮件 / Cron / Webhook 事件进入 `DaemonStore.event_queue`。
- `StatelessTriageRouterHandler` 每次创建一次性零工具 `Agent(tools=[])`，把不可信外部字段包裹在随机密码学边界 `<untrusted_event_data_<hex>>` 中完成分类与摘要，用完即销毁（不污染 SQLite 会话列表，也不关闭共享 `provider`）。
- 需要提醒用户的事件由 `ServerEventHubNotifier` 写入置顶主 Bot `bot_chief` 的会话，并通过 `/api/events` 实时广播 `notification` 到桌面端。

---

## 4. 本地数据目录速查（`~/.personal-agent/`）

| 文件 / 目录 | 用途 |
| --- | --- |
| `config.json` | 模型 Profile（`deepseek`、`magpie` 等）、当前激活 Profile、全局权限模式、浏览器配置 |
| `bots.json` | Schema v2：用户资料 + Bot 列表（每个 Bot 绑定独立 `session_id`、人设、偏好模型） |
| `sessions.db` | SQLite WAL 账本：`sessions`、`ledger_messages`、`ledger_fts`（FTS5 trigram）、`turn_telemetry`、`file_bindings`、`semantic_facts`、`task_checkpoints`、`tool_audit_log` |
| `daemon.db` | 后台事件队列 `event_queue`、通知 `notifications`、待审批项与 Cron 计划 |
| `orchestrator.db` | 后台编码任务状态与 Worktree 尝试记录 |
| `mail.db` & `mail.json` | 本地邮件缓存与邮箱账号配置 |
| `blobs/` | 内容寻址二进制存储（`screenshots/` 截图、`avatars/` 头像、上传文件附件），通过 `art_<16hex>` 访问 |
| `MEMORY.md` & `topics/` | 用户显式偏好与后台提炼出的语义主题摘要 |
| `mcp.json` | 用户级 MCP Server 配置 |

---

## 5. 推荐阅读顺序（快速上手代码库）

1. **看数据与状态**：`storage/models.py` → `storage/schema.py` → `bots.py`
2. **看单次 Agent 回合如何跑起来**：`runtime.py`（`__init__` / `_prompt` / `steer`）→ `runtime_prompt.py` → `runtime_tools.py`
3. **看多 Bot 并发与 HTTP/SSE 协议**：`server/bot_pool.py` → `server/serializers.py`（`TurnEventTracker`）→ `server/app.py`
4. **看桌面端怎么渲染与消费事件**：`apps/desktop/src/lib/chatHistory.ts` → `apps/desktop/src/components/ChatWorkspace.tsx` → `BotSidebar.tsx` / `ChatComposer.tsx`
5. **看后台自动化**：`daemon/runner.py`（`StatelessTriageRouterHandler`）→ `extensions/mcp.py`
