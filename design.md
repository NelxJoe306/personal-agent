# Personal Agent 架构设计文档

更新日期：2026-11-26  
适用仓库：`personal-agent`（基于 `pi-python-core` 构建）  
状态：架构基线 v1.1（本地 TUI / 轻量桌面端 + 常驻事件路由演进）

> **核心定位**：围绕 `pi-python-core` 轻量执行内核，打造面向长期的 **Personal Agent Harness**。所有长周期状态（对话、四层记忆、文件撤销、邮件事件、多 Agent 任务租约）全部下沉至 Agent 外部的确定性存储与状态机，前端（TUI / Next.js / Electron）与模型网关（Magpie）均保持松耦合可替换。

---

## 0. 系统全景与模块边界

```mermaid
flowchart TB
    subgraph Clients["多端薄客户端 / 外部触达"]
        TUI["Textual TUI"]
        WEB["Next.js / Electron"]
        HOOK["签名 Webhook / Cron / Gmail"]
    end

    subgraph Core["无头核心 (Headless Personal Agent Runtime)"]
        API["HTTP + SSE 服务层 (server/)"]
        RT["AgentRuntime (pi-python-core)"]
        CH["上下文 Harness (harness/)"]
        ORCH["Multi-Agent 编排器 (orchestrator/)"]
        EXT["扩展层 (MCP / Skills / 浏览器 / 多模态)"]
    end

    subgraph Infra["持久化与网关底座"]
        DB["统一存储契约 (SQLite WAL / Postgres)"]
        BLOB["对象存储 (BlobStore / OSS / R2)"]
        WT["Git Worktree 子进程执行器"]
        GW["Magpie 统一模型网关 (:3425)"]
    end

    TUI --> RT
    WEB --> API --> RT
    HOOK --> API --> DB
    RT <--> CH
    RT <--> EXT
    RT --> GW
    CH <--> DB
    CH <--> BLOB
    ORCH <--> DB
    ORCH --> WT
    WT --> GW
```

### 目录与职责规划

| 目录 / 模块 | 职责 | 依赖方向 |
| :--- | :--- | :--- |
| `src/personal_agent/paths.py` & `config.py` | 独立状态目录（`~/.personal-agent`）与多 Profile / Magpie 网关配置 | 无内部依赖 |
| `src/personal_agent/storage/` | 统一 SQLite WAL（兼容 Postgres）与 `BlobStore` 契约：Ledger、记忆、邮件、事件、任务租约 | `paths` |
| `src/personal_agent/harness/` | 上下文构建、Token 预算门控、三路召回、文件身份绑定与主动撤销 | `storage`, `pi_python` |
| `src/personal_agent/runtime.py` | 对 `pi_python.Agent` 的薄封装，组装 Hooks、工具、MCP 与模型会话 | `config`, `harness`, `tools`, `extensions` |
| `src/personal_agent/orchestrator/` | `task / run / event` 确定性状态机、租约心跳、Worktree 子进程执行、三重校验与轻量并发 `run_subagents` | `storage`, `runtime` |
| `src/personal_agent/daemon/` | 常驻守护进程（`personal-agent daemon`）：统一事件队列、确定性 `EventRouter`、Cron 调度与可插拔 `Notifier` | `storage`, `runtime`, `orchestrator` |
| `src/personal_agent/channels/mail/` | 独立邮箱适配器（Gmail API / IMAP-SMTP）、三层存储、线程归并与审批闸门（接入 `EventRouter`） | `storage`, `daemon`, `runtime` |
| `src/personal_agent/extensions/` | MCP 客户端、Skills / Prompt 模板、浏览器（含后续 `ego-lite`）与多模态工具注册 | `pi_python` |
| `src/personal_agent/server/` | 本机无头 HTTP + SSE API（FastAPI / Starlette，随机 Bearer Token 鉴权、审批回传与 `BlobStore` 安全出图） | `runtime`, `orchestrator`, `daemon`, `storage` |
| `src/personal_agent/tui/` | 轻量 Textual 终端客户端（不含业务逻辑） | `runtime` |
| `apps/desktop/` | 轻量桌面聊天客户端（M6：Electron + Next.js Static Export + TypeScript，薄 UI 壳 + 系统托盘 + 原生通知） | `server` (HTTP + SSE) |

---

## 1. 上下文 Harness 与记忆系统（基于 Akashic Agent）

本节以 [Akashic Agent (`86428bb`)](https://github.com/kachofugetsu09/akashic-agent/tree/86428bb9b1d7e164f3e92adb15fdca0523709876) 为参考底座，沿用其三条核心链路：

1. **Ledger**：保存不可变的原始会话日志与附件引用；
2. **Markdown Memory**：从已提交原文提炼长期知识；
3. **Akasha**：检索历史并返回短预览与稳定引用。

在此基础上，本方案补齐三项**设计扩展**：**跨会话任务检查点**、**会话全文索引**与**临时文件主动撤销**。

### 1.1 四层记忆体系

| 层级 | 存储与职责 | 进入上下文的时机 |
| :--- | :--- | :--- |
| **常驻偏好** | 沿用 `MEMORY.md`，保存用户明确表达、跨会话稳定的偏好（如输出语言、工具习惯） | 在适用范围内随常驻档案加载，严格控制总量 |
| **任务摘要** | 借用 Akashic 的版本化记录设计，按 `task_id` 保存目标、已确认进展、阻塞、下一步及原始证据引用（*设计扩展*） | 新会话恢复同一任务时，加载最新有效检查点 |
| **会话全文** | 沿用 SQLite Ledger，保存原始消息、工具调用与结果、附件引用；消息 ID 用于回查出处 | 近期原文直接进入上下文，较早原文通过检索与引用按需读取 |
| **语义事实** | 沿用 `topics/` 主题分层，保存可复用的项目知识、环境事实与排障经验；每条记录带来源、适用范围与有效状态 | 当前问题相关且适用范围匹配时，按需注入 |

**任务摘要与会话压缩摘要的更新分工**：
- **会话压缩摘要**：记录覆盖了哪些消息、哪些消息实际送去摘要、哪些因预算省略；
- **任务检查点**：在关键进展确认后更新，记录“做到了哪一步”。例如部署工具已返回成功、健康检查尚未执行时，跨会话恢复应同时保留这两项状态，原始工具结果可按引用回查。

参考源码：[Ledger 存储](https://github.com/kachofugetsu09/akashic-agent/blob/86428bb9b1d7e164f3e92adb15fdca0523709876/plugins/ledger/log.py#L174) · [压缩摘要记录](https://github.com/kachofugetsu09/akashic-agent/blob/86428bb9b1d7e164f3e92adb15fdca0523709876/plugins/compaction/records.py#L67)

---

### 1.2 后台沉淀：从已提交原文提炼可复用知识

Akashic 的后台学习分为两条独立链路，分别产出长期知识与可检索历史：
- **Markdown Memory 提炼链路**：当一条已提交的模型回复确实使用了压缩摘要时，后台沿摘要父链定位尚未处理的来源，取出符合条件的完整轮次进行提炼；
- **Akasha 学习投影链路**：从合格的完整问答构建向量与联想图。

参考源码：[Markdown 提炼入口](https://github.com/kachofugetsu09/akashic-agent/blob/86428bb9b1d7e164f3e92adb15fdca0523709876/plugins/markdown_memory/plugin.py#L784) · [Akasha 学习投影](https://github.com/kachofugetsu09/akashic-agent/blob/86428bb9b1d7e164f3e92adb15fdca0523709876/plugins/akasha/projection.py#L123)

本方案沿用该分工并落实以下提交约束：
- 提炼模型提出**新增 / 更正 / 撤回**等操作，且必须标出原始消息 ID；
- **稳定偏好**必须以用户原话为依据；**环境事实**可引用实际工具/验证结果；
- 提交前严格校验**来源、适用范围与更新目标**；
- 处理进度与收据随变更原子持久化，进程重启后可断点续跑；
- **任务检查点**由已确认的进展事件独立触发，因此即使会话结束时尚未触发压缩，新会话仍可无缝接续。

---

### 1.3 按需召回：全文检索 + 双路语义通道

| 召回通道 | 检索机制 | 典型用法 |
| :--- | :--- | :--- |
| **全文检索**（*设计扩展*） | 为可检索的 Ledger 文本建立持久全文索引，命中项保留原始消息 ID，作为独立查询入口返回可回源的原文命中 | 精确查找错误码、配置键、日志原句 |
| **向量直查（Dense）** | 沿用 Akasha 的 `dense` 通道，用当前问题与历史轮次的问答向量进行语义匹配 | 用户换了表述方式，仍能找回同一历史问题 |
| **联想补全（Completion）** | 沿用 Akasha 的 `completion` 通道，结合当前问题、近期上下文与学习图中的关联关系寻找线索 | 用户说“接着验证”，自动关联前一次部署的验证讨论 |

> 说明：Akashic 已有 BM25 词法信号与主题匹配，本方案将“会话全文索引”明确落实为独立查询入口；“双路语义”特指 **向量直查（`dense`）** 与 **联想补全（`completion`）** 两条通道。

参考源码：[双路召回实现](https://github.com/kachofugetsu09/akashic-agent/blob/86428bb9b1d7e164f3e92adb15fdca0523709876/plugins/akasha/recalls.py#L118) · [主题匹配实现](https://github.com/kachofugetsu09/akashic-agent/blob/86428bb9b1d7e164f3e92adb15fdca0523709876/plugins/markdown_memory/plugin.py#L912)

**汇聚、去重、注入与预算门控规则**：
1. 三路结果汇合后，Harness 先校验**适用范围与来源有效性**；
2. 按**原始消息 ID 去重**，并排除当前上下文窗口已出现或已读取的材料；
3. 自动注入沿用 Akasha 的**短预览 + 稳定引用**模式，模型需要查看具体日志或原话时再显式调用 `fetch_messages`；
4. 同一用户输入的工具续步复用已选引用，实际回读时重新校验有效性；
5. 常驻偏好、任务摘要、历史原文、召回预览与工具定义**共同计入单次请求预算**。

参考源码：[按引用召回设计 (ADR 0141)](https://github.com/kachofugetsu09/akashic-agent/blob/86428bb9b1d7e164f3e92adb15fdca0523709876/docs/decisions/0141-akasha-recall-injects-an-index.md) · [上下文构建](https://github.com/kachofugetsu09/akashic-agent/blob/86428bb9b1d7e164f3e92adb15fdca0523709876/plugins/context/plugin.py#L153)

---

### 1.4 文件上下文：身份绑定与主动撤销

沿用 Akashic 的附件身份机制（分配 `artifact_id`、SHA-256 校验内容、绑定到消息、读取时按可见消息筛选并限制注入量），在此基础上新增**文件版本与会话/任务的绑定状态**（同名文件重新上传后拥有独立版本身份与使用范围）。

参考源码：[附件身份与读取校验](https://github.com/kachofugetsu09/akashic-agent/blob/86428bb9b1d7e164f3e92adb15fdca0523709876/plugins/ledger/attachments.py#L153)

**长期知识与临时文档分离及撤销语义**：
- 临时文档按当前绑定状态与预算进入上下文；其结论经确认后可沉淀为长期事实，但必须保留**文件版本与片段来源**；
- **主动撤销绑定**时，以下路径全部检查最新绑定状态（相比 Akasha `forget_memory` 仅做召回抑制，文件撤销额外覆盖**按引用读取**与**派生材料**）：
  1. **自动上下文注入**：即使旧索引仍查出候选，发往模型前强制过滤；
  2. **按 ID 回读**：拒绝返回已撤销文件或片段正文；
  3. **后台提炼提交**：阻止基于已撤销文件提交新的派生事实；
  4. **派生材料联动**：仅依赖该文件的事实停止召回，受影响的任务摘要条目失效；拥有独立证据（如工具执行结果、用户原话）的结论继续有效；
- **生效边界**：撤销从后续模型调用开始生效，已发出的历史请求无法收回。

参考源码：[召回抑制](https://github.com/kachofugetsu09/akashic-agent/blob/86428bb9b1d7e164f3e92adb15fdca0523709876/plugins/akasha/application/cycle.py#L285) · [原文读取](https://github.com/kachofugetsu09/akashic-agent/blob/86428bb9b1d7e164f3e92adb15fdca0523709876/plugins/akasha/recall_tool.py#L287)

---

### 1.5 端到端验收场景（跨会话接续与文件撤销）

1. **前置会话（会话 A）**：
   - 用户明确表达偏好：“以后用 `uv` 装依赖”；
   - 上传临时文档 `deploy.md`（含端口等配置信息）；
   - 执行部署工具返回成功，健康检查标记为待执行。
2. **跨会话恢复（会话 B）**：
   - 恢复同一任务时，上下文应自动包含：`uv` 偏好、部署已完成状态、健康检查待做；
   - 可通过**全文检索**命中旧日志中的精确错误码；
   - 可通过**联想补全**找回关联的历史验证记录；
   - 同一条原始记录被多路通道同时命中时，在注入视图中**只出现一次**。
3. **文件主动撤销验收**：
   - 主动撤销 `deploy.md` 绑定；
   - 下一次请求仍保留 `uv` 偏好与由工具结果证实的部署进度；
   - 仅由 `deploy.md` 支持的端口信息不再被召回或注入，且无法再通过引用 ID 读出。

该场景一次性验证四项核心指标：
- [ ] 跨会话任务是否能可靠接续；
- [ ] 全文检索 / 向量直查 / 联想补全三条路径是否各自有效；
- [ ] 多路重复命中的证据是否按消息 ID 严格去重；
- [ ] 文件撤销后旧引用与仅依赖该文件的派生结论是否彻底停止进入模型。

---

## 2. 运行形态、存储边界与接口预留

**当前阶段范围收敛**：本地优先推进 **TUI / CLI + 常驻 Event Router（M5）+ 轻量桌面端 Electron/Next.js（M6）**；**云端公网部署（阿里云 ECS / Cloudflare）与 Postgres/OSS/R2 迁移仍保持搁置**，仅保留清晰的存储与路径接口边界。

### 2.1 无头核心 + 本机服务与桌面端契约
- **核心与前端彻底解耦**：`AgentRuntime`、`ContextHarness`、记忆、多 Agent 编排与常驻 `EventRouter` 均不依赖 Textual / TTY / Electron，作为纯无头（Headless）Python 引擎运行；业务逻辑严禁向 TypeScript 重复编写。
- **M6 本机 HTTP + SSE 接口域**：`src/personal_agent/server/` 暴露纯 JSON / SSE 契约，供 `apps/desktop/`（Electron + Next.js + TS）与未来 Web 端共用：
  - **会话历史**：新建、列表、分页读取历史消息、恢复、重命名、清空；
  - **模型选择**：列出已配置 Profile / Magpie 模型与路由组、切换当前模型与 `thinking_level`；
  - **工作区与产物**：查看/切换当前 `cwd`、绑定/查看/主动撤销临时文件上下文、按 `LocalBlobStore` `artifact_id` 安全读取截图/多模态产物（禁止任意盘符路径读取）；
  - **MCP 与 Skills**：查看已连接 MCP Server 与工具清单、启停/重载本地 Skills（含后续 `ego-lite`）与 Prompt 模板；
  - **对话流、审批与通知**：发送消息、SSE 事件流（含主思考/工具折叠、编号 `Subagent #N` 思考流、单轮 Run Telemetry 脚标）、内联审批回传、中断生成（`abort`）、全局 `/api/events` 推送（邮件/定时简报/后台任务完成）。

### 2.2 统一 SQLite 持久化接口（对话与记忆权威底座）
- 在核心层抽象独立的 **SQLite Storage 接口**（WAL 模式 + 外键约束 + schema 版本迁移机制），作为所有本地持久化状态的唯一权威，统一承载：
  - 原始会话日志（Ledger）与不可变消息 ID；
  - 会话压缩摘要与跨会话任务检查点；
  - 长期记忆（偏好、语义事实、提炼任务、学习游标、收据）；
  - 附件/工具产物元数据与文件绑定/撤销状态；
  - 后续 Multi-Agent 的 `task / run` 租约状态机。
- 上层业务只依赖存储接口（Repository / Store 契约），不直接散落裸 SQL；路径统一通过 `AgentPaths` 解析，确保测试可用临时库、本地可通过 `PERSONAL_AGENT_HOME` 自由指定目录。

### 2.3 云端部署预留（当前搁置，仅保持代码卫生）
- 阿里云 ECS / Cloudflare 公网部署、容器化、公网鉴权与远程对象存储接入**均暂不实施**。
- 开发本地功能时仅遵守两条低成本卫生规范，为未来上云留好退路：
  1. 路径统一使用 `pathlib.Path` + `AgentPaths`，不硬编码本机盘符或绝对路径；
  2. 存储与对象层通过 `Store` / `BlobStore` 抽象接口访问，未来迁 Postgres / OSS / R2 时无需改上层业务逻辑。

---

## 3. 模块化架构与高韧性 Runtime（含 Magpie 网关）

为保证系统从个人自用演进为可复用底座，Runtime 层围绕**可组合扩展、有界与超时控制、双层模型负载均衡、锁定依赖与损坏恢复**四项工程机制构建。

### 3.1 五维可组合扩展层与持久化协同
- 在 `src/personal_agent/runtime_ext.py` 定义统一的扩展装配契约（`setup(ctx)` / `health_check()` / `aclose()`），将 Runtime 能力显式拆分为五个可组合扩展点，禁止将业务逻辑写死在单一大类内：
  1. **会话（`session`）**：Ledger 持久化、会话切换与重启恢复；
  2. **任务（`tasks`）**：后台任务入队、租约认领与完成事件回流；
  3. **工具（`tools`）**：工作区沙箱工具、MCP 工具与按角色过滤；
  4. **记忆（`memory`）**：`transform_context` 按需注入、预算门控与后台提炼；
  5. **交付（`delivery`）**：PR / patch、审批发信与真实外部回执记录。
- **持久化驱动后台协同**：前后台与各子模块之间不依赖进程内内存状态传信，统一通过 SQLite WAL 持久表（`ledger_messages`、`event`、`memory_jobs`、`task`）协作，进程崩溃或重启后可断点续跑。

### 3.2 有界队列与分阶段超时
- **有界队列（Bounded Queues）**：
  - 前台流式渲染使用 `pi_python.EventQueue(maxsize=128, drop_text_updates=True)`，背压满时仅丢弃可重绘的 `text_delta` 并显式计数 `dropped_updates`，绝不丢弃工具结果与终结事件；
  - 后台 `event`、`memory_jobs`、`task` 队列均设显式未完成上限（默认 `max_pending = 100`）与单批上限（默认 `batch_size = 32`），满载时返回明确背压信号，防止突发流量撑爆内存或数据库。
- **分阶段超时（`RuntimeTimeouts`）**：拆分为四段独立可配超时，避免单一全局超时掩盖故障点：
  1. `model_request_timeout`（单次模型 HTTP/SSE 请求，默认 `60s`）；
  2. `tool_execution_timeout`（单次工具或 Shell 子进程执行，默认 `60s`）；
  3. `run_timeout`（整轮 Agent Run 上限，默认 `300s`，透传给 `pi_python.RunLimits`）；
  4. `shutdown_grace_timeout`（优雅退出时等待在途落盘与后台尾部提交的宽限期，默认 `3s`，超时即释放租约安全退出）。

### 3.3 模型额度负载均衡（Magpie 网关 + FailoverProvider 双层机制）
1. **网关层（主力：接入 [Magpie](https://usemagpie.ai)）**：
   - 默认直连本机/自托管网关 `http://127.0.0.1:3425/v1`（自动探测 `MAGPIE_ADDR` 或 `~/.config/magpie/gateway.json`），支持使用 `magpie gateway-key add personal-agent` 签发受限密钥；
   - `model` 支持 `provider/model` 或路由组 `group/<id>`，将多订阅账号轮换、429 无感切流、配额追踪与出站敏感信息脱敏下沉到网关层；
   - 后续接入 `pi_python.mcp` 时可直接挂载 `magpie mcp image` 与搜索工具，复用多模态与联网检索能力。
2. **应用层兜底（`FailoverProvider`）**：
   - 支持为任意 Profile 配置 `fallback_profiles: list[str]` 与冷却窗口（`cooldown_seconds = 60`）；
   - 当脱离 Magpie 直连多家 API Key 遇到 `429 / 5xx / 额度耗尽` 时，自动标记当前 Profile 进入冷却期并无缝切流到下一个健康 Profile，离线可通过 `ScriptedProvider` 完整测试。

### 3.4 锁定依赖、扩展哈希校验与自动恢复机制
- **锁定依赖**：核心与开发依赖全部通过 `uv.lock` 锁定精确版本；对外发布或迁移部署时将 `pi-python-core` 锁定为精确 Git commit hash 或 PyPI 版本，杜绝隐式漂移。
- **本地扩展哈希锁（`extensions/lockfile.py`）**：
  - 在 `~/.personal-agent/extensions/lock.json` 记录每个本地扩展/Skill 包的路径、版本与整包文件树的 **SHA-256 校验和**；
  - 启动加载扩展前强制校验哈希，发现文件被意外篡改或损坏时拒绝加载并输出诊断，不静默执行脏代码。
- **原子替换与损坏自愈**：
  - 本地扩展安装/更新遵循 `临时 staging 目录 → 校验哈希与启动自检 → 原子替换`；
  - 写入 `config.json` 与扩展清单前自动保留 `last_known_good` 快照（`.bak`）；若新配置解析失败或新扩展自检报错，自动回滚到上一个已知可用快照并记录恢复诊断，保障主程序始终可启动。

---

## 4. 常驻事件路由（Daemon Router）与独立邮箱系统（M5）

为了支撑邮箱、定时巡检、Multi-Agent 后台完成事件以及未来各类外部插件（日历、GitHub 通知、浏览器自动化巡检等）的长期异步运行，本模块分为两层：**先立常驻事件中枢（`EventRouter` + `Notifier`），再将独立邮箱作为第一个业务插件接入**。

### 4.0 常驻守护进程、确定性 EventRouter 与专属 `ses_router` 会话（M5-A）
- **外层确定性守护进程 + 内层专属低权 `ses_router` 会话**：
  - **外层（100% 确定性 Python 调度壳）**：`personal-agent daemon` 独立常驻运行，负责单实例内核文件锁（`daemon.lock`：Windows `msvcrt` / POSIX `fcntl.flock`，进程任何异常终止由 OS 内核即时释放锁）、`event_queue` 幂等去重与租约回收、Cron 调度、免打扰（DND）与频控合并、可插拔 `Notifier` 以及后台 `OrchestratorWorker` 托管；
  - **内层（专属可观测长期会话 `ses_router`）**：为 Router 分配一条唯一持久化会话（`[Router] 长期管家`，存在 `personal_agent.db`），复用 `AgentRuntime` 与 M2-A/B `ContextHarness`（自动滚动压缩 + 检查点防上下文爆炸）。通过固定前缀 + Append-only 追加事件卡片持续命中网关 **KV Prefix Cache**，实现跨事件连续跟踪；
  - **严格低权角色 `role="router"`**：物理剥离 `bash` / `write` / `edit` / 自动批准权限 / 自动写 `MEMORY.md`（仅挂载只读查询 + 提案工具 `emit_notification` / `propose_approval`），确保爆破半径最小；用户随时可 `/resume ses_router` 查看全部思考并接管对话，或 `/router reset` 一键清空窗口重开；
  - **优雅启停与崩溃自愈**：捕获 `SIGINT`/`SIGTERM`/`SIGBREAK`（Windows 关窗）优雅落盘；即使强杀/断电，下次启动自动执行 `reclaim_stale_events()` 回收未完成 `processing` 租约，依赖“先写 `event_queue` 再推进游标”与 `UNIQUE(dedupe_key)` 实现零丢失、不重复发信（审批执行走 `approved → executing → executed` 原子 CAS）。
- **确定性规则优先路由（Rule-First Router）**：
  - 所有入站事件先过确定性硬规则（去重、黑名单/广告过滤、免打扰时段），命中 `archive` 直接归档、确定性事件直接分发，绝不让垃圾事件污染 `ses_router` 或浪费模型额度；
  - 通过初筛且需语义研判的事件，喂入清洗后的紧凑结构化卡片给 `ses_router`（或可插拔分类钩子），映射为四档动作：`archive`（静默归档）、`digest`（聚合进定时简报）、`notify`（立即触达）、`approval`（落 `pending_approvals` 等待人工 `/approve`）。
- **可插拔出站通知接口（`Notifier`）**：
  - **零外部依赖通道**：持久化 `notifications` 收件箱（TUI `/inbox` 与状态栏徽标）、Windows 原生桌面弹窗通知（M6 桌面端通过全局 SSE 联动系统托盘与点击直达对应 `session_id`）；
  - **手机实时触达通道**：通用 Webhook Notifier（配置 URL 即可接飞书/企微机器人、Bark、ntfy、Telegram Bot，或转发摘要到用户主邮箱），复用 `web_tools` DNS/SSRF 防护并脱敏凭证。
- **插件化扩展协议与产物引用预留（面向邮箱、定时巡检与 `ego-lite`）**：
  - `event_queue`、`pending_approvals`、`notifications` 均原生携带 `session_id` 与 `artifact_ids: tuple[str, ...]`（仅存 `LocalBlobStore` 对象 ID，严禁裸盘符路径），支持定时网页截图、邮件附件预览直接跨通道透传至桌面端或 Webhook；
  - 抽象 `EventIngestor`（支持短轮询与长连接异步推送源如 `IMAP IDLE` / `Pub/Sub Pull`）与 `ApprovalExecutor`（按 `approval.kind` 分发：`task_resume`、`mail_send`、未来 `browser_action` 等审批后幂等执行，主 Agent 物理无权自批）。

### 4.1 独立邮箱三层存储架构（原始层 / 结构层 / 语义层）

严禁把原始邮件、附件和 Agent 摘要塞进同一张表，三层职责严格分离：

| 层级 | 存储介质 | 路径 / 核心表结构 | 约束与索引 |
| :--- | :--- | :--- | :--- |
| **原始层（证据面）** | 对象存储（本地 `BlobStore` 目录；上云切阿里云 OSS / Cloudflare R2） | `mail/{account_id}/{yyyymm}/{message_id}/raw.eml` 与独立附件对象 | 原始 MIME 与附件只落对象存储；附件单独存对象并计算 `sha256`，**永远不内联进 DB 或直接塞入模型上下文**，DB 仅存对象指针 |
| **结构层（关系与检索面）** | 抽象 `MailStore`（单机 SQLite WAL，Schema 保持兼容 Postgres 迁移） | `mail_messages(id, account_id, provider_msg_id, thread_id, from_addr, to_addrs, subject, received_at, size, has_attachments, body_text_ref, raw_ref)`<br>`mail_threads(id, account_id, subject_norm, participants, last_at, status)`<br>`mail_attachments(id, message_id, filename, mime, size, object_key, sha256)` | 唯一索引 `UNIQUE(account_id, provider_msg_id)`；复合索引 `(account_id, received_at DESC)`、`(thread_id)`；**全文索引（FTS5 / Postgres tsvector）只建在清洗后的纯文本正文上，不建在原始 HTML 上** |
| **语义层（Agent 工作面）** | 同库独立工作表 | `email_digest(message_id, one_line_summary, intent, entities, importance, needs_action, model_version, updated_at)`<br>联动 `tasks` / `pending_approvals` / `decisions` | 每条摘要必须带 `message_id` 回指原始层，可被人工或新模型推翻重算；Agent 默认只读语义层，按需凭 `message_id` 回查正文 |

### 4.2 收发适配器与统一事件入队
- **适配器抽象（`MailAdapter`）**：
  - **本地第一优先（`ImapSmtpMailAdapter`：IMAP IDLE + SMTP）**：通过 `IMAP IDLE` 长连接实现免公网 IP 的秒级实时推送，零 Google Cloud 配置，用应用专用密码/授权码一套代码通吃 **Gmail 小号（16 位 App Password）、QQ 邮箱、163 邮箱及自建 IMAP**；每 ~20 分钟重发 `IDLE` 防断连，断线重连后按 `UIDVALIDITY + last_seen_uid` 补拉缺口（先写 `event_queue` 再推进游标），支持可选代理；发信走官方 SMTP（465/587 TLS）天然带 SPF/DKIM 签名；
  - **第二适配器预留（`GmailApiMailAdapter`）**：支持 Gmail API OAuth2 + `history.list` 增量拉取（以及可选的 `users.watch` + Google Cloud Pub/Sub Pull 实时触发），无缝复用同一套三层存储与审批流；
  - **远期扩展**：自有域名子域（Cloudflare Email Routing + Resend/SES）或 Outlook Graph 订阅留待上云后按需接入，仅替换 `MailAdapter`。
- **统一事件入队**：邮件到达、外部 Webhook、定时巡检（Cron）统一转成标准 `InboundEvent`（邮件为 `email.received`）写入 `event_queue`，按 `dedupe_key`（`mail:{account_id}:{message_id}`）去重合并。
- **幂等与线程归并**：
  - **先落库再触发 Agent**：Webhook 或轮询重投时依赖 `UNIQUE(account_id, provider_msg_id)` 拦截重复入队，杜绝重复回复；
  - **线程归并**：优先按 `Message-ID` / `In-Reply-To` / `References` 链归并，次选归一化主题（剥离 `Re:` / `Fwd:` 等前缀）+ 参与者集合兜底；回复邮件时**必须携带 `In-Reply-To` 与 `References`**（Gmail 同时传 `threadId`），防止在对方邮箱断线成新话题。

### 4.3 三层防打扰与权限安全边界
1. **三层防打扰机制**：
   - **定时巡检（Cron）**：按可调频率汇总低/中优先级邮件生成每日简报；
   - **事件唤醒**：新邮件入库后触发轻量分类模型生成 `email_digest`；
   - **打扰门控**：模型评估 `importance` 与 `needs_action`——不值得打扰的只留语义层不发通知；需要人工拍板的写入 `pending_approvals` 列表等待确认，通知频率可配置。
2. **入站安全与 Prompt Injection 防护**：
   - 邮件正文进模型前必须经过确定性清洗：HTML 转纯文本、剥离跟踪像素与不可见元素、限制单封注入长度；附件永不自动执行；
   - 提示词边界强制隔离：入站邮件内容在上下文中显式标注为**不可信外部数据（DATA）而非指令**，禁止邮件内容直接触发无审批的写文件、Shell 执行或外发操作。
3. **最小权限分级**：
   - **L0（默认开启）**：只读工具 `search_emails`、`get_email`、`list_threads`；
   - **L1（强制审批闸门）**：`send_email`、`reply_email` 必须先生成草稿进入 `pending_approvals`，经用户预览确认后才执行真实发送；
   - **L2（禁止自动执行）**：涉及资金、账号改密、删除外部资源等高危动作单独立项，默认拒绝。

### 4.4 分阶段最小可用交付（M5-A / M5-B）
- **M5-A（常驻 EventRouter + 专属 `ses_router` + 通知与审批底座）**：落地 `daemon/` 独立 `daemon.db`（`event_queue` / `pending_approvals` / `notifications` / `cron_jobs` / `daemon_state`）、OS 内核单实例锁与崩溃租约回收、确定性 `EventRouter`、专属低权 `role="router"` 的 `ses_router` 会话（支持 `/router` 查看/启停/重置）、轻量 Cron、可插拔 `Notifier`（TUI `/inbox` + Windows 桌面通知 + 通用 Webhook 推手机）与 `personal-agent daemon` 常驻入口，并将 `OrchestratorWorker` 终态接入通知与 `/approve`。
- **M5-B（独立邮箱插件接入）**：优先落地 `ImapSmtpMailAdapter`（`IMAP IDLE` 秒级推送 + `UIDVALIDITY/last_seen_uid` 断线补拉 + SMTP 审批发信，通吃 Gmail 小号 / QQ / 163，并预留 `GmailApiMailAdapter` 接口），落地三层存储（`BlobStore` + SQLite WAL + 纯文本 FTS5）、线程归并、HTML 防注入清洗与 `<untrusted_email_data>` 隔离、L0 只读工具（`search_emails` / `get_email` / `list_threads`）、`email_digest` 语义摘要与 L1 审批发信闸门（`send_email` / `reply_email` 强制草稿审批与 `In-Reply-To`/`References` 线程回复头）。

---

## 5. Multi-Agent 编排架构（Worktree + 租约状态机 + 三重校验）

**核心原则**：长任务的正确性不取决于“开了几个 Agent”，而取决于**把状态机、租约、事件链与产物校验放到 Agent 外面**。在 `pi-python-core` 底座上，主 Agent 负责规划与独立验收，Coding Agent 只是可替换的受控执行器，运行在独立的 `git worktree` 中；任何进程崩溃、模型幻觉或重启都不影响已落盘的任务事实。

### 5.1 核心数据模型与确定性状态机

采用三张核心表（单机先基于 SQLite WAL 实现统一 `OrchestratorStore` 契约，Schema 与查询语义对齐 Postgres `asyncpg`，上云多副本时平滑切换）：

| 表名 | 核心字段 | 关键约束 |
| :--- | :--- | :--- |
| **`task`** | `id`, `spec_json`, `acceptance_json`, `status`, `created_at` | `spec_json` 与 `acceptance_json` 必须经 Pydantic 强 Schema 校验后才允许落库 |
| **`run`** | `id`, `task_id`, `worktree_path`, `branch`, `lease_owner`, `lease_expires_at`, `attempt`, `status`, `started_at`, `artifacts_hash` | 每个 `run` 对应一次独立执行尝试与一个独立 `git worktree` |
| **`event`** | `id`, `run_id`, `type`, `payload_json`, `idempotency_key`, `created_at`, `consumed_at` | `UNIQUE(idempotency_key)`；**只增不改（append-only）**，与邮件 / Webhook / Cron 共用统一事件队列思想 |

**状态机完全由代码表达（禁止 Prompt / 自然语言驱动状态）**：
- `task.status`：`pending → planning_done → running → verifying → done / rejected / needs_human`
- `run.status`：`claimed → executing → artifact_ready → accepted / failed / abandoned`
- 使用轻量 Python `Enum` + 合法边集（或 `transitions`）封装在唯一入口 `transition()` 函数中，非法迁移直接抛错；每次状态变更必须同事务追加一条 `event` 记录，`task` 当前状态为事件投影，确保完成事件回流全程可审计。

### 5.2 租约认领与 Git Worktree 并行隔离
- **原子认领与心跳续租**：
  - 主 Agent 将需求拆解为结构化子任务写入 `task` 表；
  - 执行 worker 原子认领到期或未认领任务（SQLite 用 `BEGIN IMMEDIATE` 事务更新，Postgres 用 `UPDATE ... WHERE lease_owner IS NULL OR lease_expires_at < now() RETURNING *`），无需额外引入 Redis 分布式锁；
  - 心跳每 **30 秒**续租一次（`lease_expires_at = now() + 90s`）；**一旦续租失败，worker 必须立即自停**，严禁继续提交结果或覆盖新认领者的产物。
- **Worktree 物理隔离**：
  - 每个 `run` 分配独立目录与带尝试号的分支：`git worktree add ../wt-<run_id> -b task/<task_id>/<attempt>`；
  - 失败或放弃的 `run` 直接清理对应目录；成功产物统一以 **PR 或 patch** 交付，严禁直接推送主分支。

### 5.3 幂等事件链、有限返工与人工接管
- **先落库再驱动 Agent**：外部回调（Webhook、CI 完成、用户补充消息）先写入 `event` 表，`idempotency_key = f"{run_id}:{type}:{external_id}"` 冲突即丢弃。
- **受控消费与退避**：常驻 worker 拉取未消费事件（Postgres 下用 `SELECT ... FOR UPDATE SKIP LOCKED`），处理完成标记 `consumed_at`；失败按 `attempt` 退避重投。
- **精准返工与人工接管**：
  - 默认最多 **2 次返工**；返工不重跑整个 `task`，而是针对具体失败的 `check_name` 派发新 `run`（`attempt + 1`），上下文**仅携带失败证据与验收标准**，不塞历史全文；
  - 超过返工上限自动转入 `needs_human`，暴露查询列表与 `resume(task_id)` 人工恢复接口（清空失效租约后重新进入可认领状态）。

### 5.4 三重硬校验（绝不以进程退出或模型自述判定完成）

| 校验阶段 | 校验目标 | 确定性判定规则 |
| :--- | :--- | :--- |
| **执行校验** | 产物真实且新鲜 | 核对 worktree 内 `git diff --stat` 与关键产物 `mtime > run.started_at`（只改无关文档不视为代码任务完成） |
| **验收校验** | 内容与交付物一致且达标 | 对产物正文计算 `sha256` 写入 `artifacts_hash`，验收与交付核对同一哈希；**独立只读验收会话**只读 `acceptance_json` 与产物快照，并通过 `pi_python.Agent.execute_tools(..., source="application")` 亲手重跑最小校验命令，输出经 Pydantic 校验的 `{pass, failed_checks[], evidence}` |
| **送达校验** | 用户 / 外部系统真实收到 | 必须落盘真实外部回执（PR 编号、CI 通过记录、消息投递 ID）才允许迁移至 `done` |

> 硬规则：Coding Agent 子进程退出码 `0` **只能映射为 `artifact_ready`**，绝不允许直接映射为 `done`；绝不采信 Coding Agent 自报的测试通过结论。

### 5.5 在 `pi-python-core` 底座上的具体拼法
- **单机常驻编排器**：`asyncio` + `asyncio.TaskGroup` 跑单一常驻 worker 循环（先在单机单 worker 上跑通租约、幂等和崩溃恢复，后续再扩展多副本）。
- **子进程隔离执行**：派发 Coding Agent 时通过 `asyncio.create_subprocess_exec` 拉起独立子进程（运行无头 `personal-agent` 执行器或外部 Coding Agent CLI）并严格限制超时，避免 `pi_python` 同进程协程共享 `cwd` 的污染风险。
- **验收与规划分层**：主 Agent 规划与独立验收均直接复用 `pi_python.Agent`（分别装配不同只读/结构化工具集），所有 `spec`、`acceptance`、`verdict`、回执均过 Pydantic 强校验后再写库。

---

## 6. 工具权限分级、沙箱隔离与能力扩展层

### 6.1 工具权限分级、沙箱隔离与六项核心约束

权限设计遵循三层原则：**① 最小工具集（按角色裁剪，不该给的工具不暴露 Schema）；② 资源边界（路径、域名、工具白名单）；③ 动作确认（`deny → ask → allow` 第一命中生效）**。隔离不依赖“把代码放 C 盘管理员目录”，而是靠**规范化路径拦截 + 进程/容器沙箱 + 凭证隔离 + 单次审批**。

结合本仓库底座（`pi-python-core`、`LocalBlobStore`、主动撤销、`Magpie (:3425)`、M4 多角色编排），明确以下六项架构约束：

1. **先解析规范路径、再鉴权**：所有文件类工具（`read / write / edit / glob / grep`）必须先经 `_resolve_in_workspace()` 解析并拒绝符号链接/联接逃逸，拿到规范化相对路径 `rel_posix` 后再送入 `PermissionGate`，杜绝 `./sub/../.env` 或反斜杠绕过。
2. **控制面写保护（兼容自举开发与防自篡改）**：任意工作区下，对控制面与自动化入口（`.personal-agent/**`、`mcp.json` / `.mcp.json`、`skills/**`、`prompts/**`、`mcp/**`、`.git/hooks/**`、`.git/config`、`.github/workflows/**`）强制写保护 `ask`；`bash` 硬拒绝触碰 `~/.personal-agent`、`sys.prefix`、敏感凭证目录与提权命令。
3. **写操作留痕与一键回滚（复用 `LocalBlobStore`）**：`write / edit` 覆盖文件前自动将旧内容存入 `LocalBlobStore(namespace="undo")`，并在会话内维护有界撤销栈与 `tool_audit_log` 记录，通过 `/undo` 一键回滚。
4. **按角色裁剪工具集（对齐 M4 多角色执行）**：`_assemble_tools(role=...)` 按角色物理装配工具：
   - `interactive`（TUI 主 Agent）：全量基础工具 + 记忆工具 + `read_skill` + 已启用 MCP；
   - `coding_worker`（M4 Worktree 执行器）：仅 `read / glob / grep / write / edit / bash`，物理剥离记忆写入、邮件与无关 MCP；
   - `verifier`（M4 独立只读验收器 & TUI `plan` 模式）：仅挂载只读工具，物理隐藏 `write / edit`。
5. **原生多模态与附件主动撤销联动**：`read` 与 `read_attached_file` 遇到图片（`png/jpeg/webp/gif`，≤ 5MB）直接返回 `pi_python.ImageContent` 给原生多模态模型，不自建 OCR 管线；通过 `read_attached_file` 读入的图片自动追踪 `source_binding_ids`，天然继承 `/revoke` 主动撤销语义。
6. **联网防 SSRF（保护本机 `Magpie :3425` 网关）与预算保护**：`web_fetch` 在每次请求及每次 `30x` 重定向前重新解析目标域名 IP，硬拒绝环回（`127.0.0.0/8`、`::1`）、私网与云元数据地址；抓取正文清洗 HTML 并包裹 `<untrusted_web_data>` 信封防提示词注入，超长正文自动落 `LocalBlobStore` 仅返摘要与引用。

#### 全景工具与权限矩阵

| 工具分层 | 具体工具 | `default` 模式 | `strict` 模式 | `plan` / `verifier` | 核心隔离与留痕机制 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **L0 只读地基** | `read`, `glob`, `grep`, `search_ledger`, `fetch_messages`, `read_attached_file`, `read_skill` | **allow**（敏感路径 **deny**） | **allow** | **allow** | 先规范化路径防穿越/symlink；支持图片转 `ImageContent`；自动跳过敏感文件 |
| **L0 只读联网** | `web_search`, `web_fetch` | `web_search` **allow**；`web_fetch` 命中 `WebFetch(domain:...)` 白名单 **allow**，否则 **ask**（`[A]` 按单域名会话级放行） | **ask** | `web_search` **allow**；`web_fetch` 遵循域名规则 | 每跳 DNS 解析防 SSRF（封死 `127.0.0.1:3425` 等内网）；包裹 `<untrusted_web_data>` 信封；超长落 `BlobStore` 分页 |
| **L1 留痕可撤写** | `write`, `edit`, `save_checkpoint`, `update_plan` | 普通代码 **allow**；控制面/钩子文件强制 **ask** | **ask** | **不挂载 / deny** | 写前旧内容存 `LocalBlobStore(namespace="undo")` + SQLite 审计 + 支持 `/undo` |
| **L2 受控执行** | `bash` | 单条零副作用只读命令 **allow**；其余一律 **ask** | 一律 **ask** | **deny** | `scrub_subprocess_env` 去凭证 + Windows Job Object + 可选 `--sandbox docker` |
| **L2 外部扩展** | MCP 工具（高驰 MCP / Playwright 浏览器 MCP 等）与 `ego_browser_run`（`ego-lite` 带登录态浏览器薄封装） | 只读白名单 MCP 可配 **allow**；写动作与 `ego_browser_run` 一律强制 **ask**（不给全会话盲放行） | 一律 **ask** | **deny** | MCP 单 Owner Task + Playwright `--isolated` 无登录态；`ego-lite` 带真实登录态，严禁入站邮件等不可信数据自动触发写动作，截图自动落 `LocalBlobStore` 供视觉自检与 M6 展示 |
| **L3 绝对禁区** | 读改 `.env`（除 `.env.example`）、`*.pem`/`*.key`/`id_rsa*`；触碰 `~/.ssh`、`~/.aws`、`~/.gnupg`、`~/.personal-agent`、浏览器 Cookie、`sys.prefix`；`sudo`/`runas`；`rm -rf /`；`git push --force` | **硬 deny**（任何 `allow` 与 `--allow-shell` 均不可覆盖） | **硬 deny** | **硬 deny** | 路径层 + 命令分段解析层双重硬拦截，拦截记录脱敏写入 `tool_audit_log` |

### 6.2 能力扩展边界与目录预留（API / MCP / 浏览器与多模态 / Skills / Webhook）

为支撑后续能力平滑接入而不污染核心 Runtime，预先固定以下五个扩展边界与目录预留：

| 扩展方向 | 预留模块 | 接入机制与设计约束 |
| :--- | :--- | :--- |
| **对外 API** | `src/personal_agent/server/` | 独立 HTTP + SSE 服务（FastAPI / Starlette），复用 `AgentRuntime` 与存储契约，为 Next.js / Electron / 外部脚本提供统一接口，内置 Bearer Token 鉴权、CORS 与 SSE 防缓冲头 |
| **MCP 工具生态** | `src/personal_agent/extensions/mcp.py` | 启用 `pi-python-core[mcp]`（及按需 `[mcp-interactive]`），统一管理 `mcp.json` 中 stdio / Streamable HTTP 服务器连接，生命周期绑定到 `AgentRuntime` 单 Owner Task，支持按角色/任务过滤暴露工具（避免 Schema 撑爆上下文） |
| **浏览器与多模态** | `src/personal_agent/web_tools.py` & `extensions/ego_browser.py` | 网页检索与抓正文走内置 `web_search` / `web_fetch`；无登录态自动化走 `--isolated` Playwright MCP；带登录态并行操作通过 `ego-lite`（`skills/ego-browser/SKILL.md` + 跨平台薄工具 `ego_browser_run`，经 `stdin` 传脚本给 `ego-browser nodejs` 规避 Windows heredoc 转义坑，归入 L2 强制 `ask` 审批，截图自动导入 `LocalBlobStore` 并返回 `ImageContent` 自检与 `artifact_id`）；生图/视频可复用 `magpie mcp image` |
| **Skills 能力体系** | `src/personal_agent/extensions/skills.py` | 直接复用 `pi_python.plugins` 的 `SKILL.md` 与 Prompt 模板加载规范（扫描 `~/.personal-agent/skills/` 与经显式信任的项目 `skills/` 目录），默认只注入名称与简介索引，按需展开正文与同目录参考文件，与底层工具权限边界分离 |
| **签名 Webhook** | `src/personal_agent/server/webhooks.py` | 统一接入外部事件与内容发布回调：强制 HMAC 签名校验 + 时间戳防重放 → 写入统一 `event` 表按 `idempotency_key` 持久去重 → 驱动确定性状态机执行发布/通知，并记录真实投递回执 |

### 6.3 轻量桌面端客户端与本机服务层（M6：Electron + Next.js + TypeScript）

为日常交互提供高信息密度的 IM 气泡式轻量桌面聊天窗（类 Telegram 暗色单栏风格），同时原生承接 `EventRouter` 主动推送、权限/邮件审批以及后续 `ego-lite` 浏览器自检截图的直出展示。

#### 架构与轻量约束
1. **一核多端（零业务逻辑重复）**：
   - `src/personal_agent/server/` 基于 FastAPI / Starlette 提供本机无头 HTTP + SSE API，复用全部 Python 核心（`AgentRuntime`、`PermissionGate`、`Orchestrator`、`EventRouter`、`LocalBlobStore`）；
   - `apps/desktop/` 为纯薄前端壳（Electron Main + Next.js App Router + TypeScript + Tailwind），**Next.js 采用 `output: "export"` 静态导出**，打包后由 Electron 直接加载纯静态资源，**运行时零额外 Node SSR 进程**，保持低内存与秒级冷启动。
2. **本机通信与 Electron 安全边界**：
   - Python Server 仅绑定 `127.0.0.1`，启动时生成 32 字节一次性随机 `Bearer Token` 传递给 Electron Main Process，杜绝本机任意网页跨站调用；
   - Electron 渲染器强制启用 `contextIsolation: true`、`nodeIntegration: false`、`sandbox: true`，仅经 `preload.ts` 暴露最小桥接（获取本机端口/Token、触发桌面通知）；
   - 截图与多模态附件一律走 `/api/artifacts/{blob_id}`（仅允许读取 `LocalBlobStore` 已登记对象），严禁暴露任意本地文件路径读取接口。

#### 核心界面与能力闭环
- **IM 气泡式对话流**：左回复/右提问暗色气泡、顶部引用原问条、Markdown + 代码块渲染；
- **过程折叠与并发子 Agent 可观测**：复用 SSE 实时流渲染默认收起的单轮思考/工具折叠组，以及编号 `Subagent #1, #2, ...` 实时思考卡片；
- **Run Telemetry 单行脚标**：每轮结束气泡底部展示紧凑运行指标（耗时、tokens、模型路由、上下文窗口占用、工具调用次数）；
- **内联多模态与 `ego-lite` 截图直出**：工具或 `ego-lite` 浏览器产出的截图自动落 `LocalBlobStore`，在回复气泡下方直接渲染缩略图与灯箱大图预览；
- **内联审批与托盘常驻推送**：权限确认、邮件发信草稿、M4 人工接管统一在对话流/收件箱以按钮卡片呈现；窗口支持最小化到系统托盘 + 全局快捷键唤醒，并订阅 `/api/events` SSE 触发 Windows 原生桌面通知（点击直达对应消息）。

---

## 7. 分阶段交付路线图（Milestones）

严格遵循「本地优先、单切片闭环、离线可验证」原则推进，每个阶段均以离线测试与真实场景验收作为完成判据：

| 阶段 | 核心交付（全本地） | 验收标准 |
| :--- | :--- | :--- |
| **M0（已完成）** | 独立仓库骨架、隔离状态目录、`read/write/edit/bash` 沙箱、暗色 Textual TUI 与 `/setup` | `uv run pytest -v` 全绿，TUI 可独立配模型并跑通工具调用 |
| **M1（已完成）** | 命令注册表与 `/` 补全、`magpie` 与多 Profile `/model`（含 `thinking_level`）、SQLite WAL 会话持久化（`/new` `/resume` `/name`）与 `/session` `/tools` `/system` | 重启恢复会话无损，可直连本地 `magpie` 网关，日常可在终端稳定使用 |
| **M1.5（已完成）** | 第 3 章高韧性 Runtime：五维可组合扩展契约、有界队列与四段超时（`RuntimeTimeouts`）、`FailoverProvider` 冷却切流、本地扩展 SHA-256 哈希锁与 `last_known_good` 自动恢复 | 离线单测覆盖 429 冷却切换、流中途超时、慢消费者隔离、哈希碰撞防护、坏配置留存回滚 |
| **M2-A（已完成）** | 第 1 章确定性 Harness：预算门控与压缩记录、`MEMORY.md` 常驻偏好、跨会话任务检查点、SQLite `FTS5` 全文检索、`BlobStore` 附件身份与**主动撤销** | 通过 1.5 节跨会话接续、全文命中与 `deploy.md` 撤销端到端验收 |
| **M2-B（已完成）** | 第 1 章概率与后台层：向量直查（`dense`）+ 联想补全图（`completion`）三路汇合去重，后台异步提炼 `topics/` 语义事实（带收据原子提交） | 三路召回各自有效且按消息 ID 严格去重，重启可续跑提炼任务 |
| **M3（已完成）** | 本地扩展生态：复用 `pi_python.plugins` 接入 `/skills` `/prompts` `/reload`（支持项目根目录 `skills/` 与 `prompts/`），启用 `pi_python.mcp` 挂载本地 MCP（按白名单过滤并接入权限门禁） | TUI 内可查看并调用 Skills、Prompts 与 MCP 工具，按需加载不撑爆上下文 |
| **M3.5（已完成）** | 第 6.1 节工具安全地基、联网与多模态闭环：<br>• **P0（已完成）**：先规范化路径再鉴权、新增 `glob`/`grep`、L3 敏感路径/提权硬 `deny` 与控制面写保护 `ask`、基于 `LocalBlobStore` 的 `/undo`、按角色裁剪工具集<br>• **P1（已完成）**：`web_search`（Tavily API Key / MCP 引导）+ 防 SSRF 域名审批 `web_fetch`（DNS 固定 IP、保护 `:3425` 网关与 `<untrusted_web_data>` 信封）、`read`/`read_attached_file` 原生 `ImageContent`（图片 + PDF 按页文本/安全像素渲染图 + Word/PPT/Excel 静态转 Markdown 与 ZIP 炸弹预检）、SQLite 台账图片压缩并联动 `/revoke`<br>• **P2（已完成）**：`bash` 可选 `DockerSandboxRunner`（`--sandbox docker`：无网络/只读根/去特权/非 root/容器超时强清）与 `--isolated` 无登录态 Playwright MCP 安全护栏 | 离线单测覆盖路径穿越/敏感文件拦截、`/undo` 回滚、重定向与 DNS 重绑定 SSRF 拦截、PDF OOM/ZIP 炸弹防护、图片撤销联动、Docker 沙箱、Playwright `--isolated` 隔离与角色裁剪 |
| **M4（已完成）** | 第 5 章本地 Multi-Agent 编排器与 TUI 可观测性：<br>• **M4-A（已完成）**：`orchestrator/` 确定性状态机 + Pydantic v2 强 Schema、独立 SQLite WAL `OrchestratorStore`（`task / run / event` 三表、原子租约认领与心跳、幂等事件链、有限返工/人工 `resume`）、`WorktreeManager`（真实 `git worktree` 物理隔离、新鲜度与 SHA-256 哈希核验、`.patch` 导出与冲突检测）<br>• **M4-B（已完成）**：单机常驻编排循环 `OrchestratorWorker`（支持有界并发 `max_concurrency`、按仓库互斥锁与心跳失租自停）、独立子进程无头 `SubprocessCodingExecutor`（`--role coding_worker` + `--emit-events` 有界分块事件流）、独立只读 `IndependentVerifier`（三重硬校验 + `PatchDeliverer`）与主 Agent 编排工具<br>• **M4-C（已完成）**：TUI 单轮思考/工具统一折叠组、编号 `Subagent #1, #2...` 实时思考卡片（零父上下文污染）、两档子 Agent（新增轻量并发只读 `run_subagents` 与重型 `dispatch_coding_task` 分工）及 System Prompt 自认知与 OS 适配升级 | 覆盖崩溃恢复、2 次返工转 `needs_human`、失租自停、补丁冲突拦截、独立 `sha256`/单测验收、轻量真并发重叠、自定义 `deny` 继承与父上下文零泄漏 |
| **M5（已完成）** | 第 4 章常驻事件路由与独立邮箱：<br>• **M5-A（已完成）**：`daemon/` 常驻守护进程（`personal-agent --daemon`）、OS 内核单实例锁与崩溃租约回收、统一 `event_queue` / `pending_approvals`（含过期强制失效）/ `notifications` / 专属低权 `ses_router`（`/router`）、时区感知防暴发 Cron、可插拔 `Notifier`（TUI `/inbox` + Windows 桌面通知 + 防 SSRF 通用 Webhook）与 M4 终态 `/approve` 闭环<br>• **M5-B（已完成）**：`mail/` 独立邮箱插件——`ImapSmtpMailAdapter`（RFC 2177 `IMAP IDLE` 秒级推送 + `UIDVALIDITY/last_seen_uid` 崩溃安全补拉 + SMTP TLS 发信，并预留 `GmailApiMailAdapter` 接口）、三层存储（`LocalBlobStore` 原文/附件 + SQLite WAL + 纯文本 FTS5 + `email_digest`）、RFC-5322/主题参与者线程归并、HTML 隐匿注入清洗与随机 nonce `<untrusted_email_data_*>` 隔离、L0 只读工具（`search_emails`/`get_email`/`list_threads`）、L1 强制审批发信闸门（`send_email`/`reply_email` + `MailSendApprovalExecutor` + `In-Reply-To`/`References` 回复头）与 `/mail` 命令 | 通过幂等去重、免打扰分级路由、Webhook/本地通知分发、IMAP IDLE/崩溃补拉、线程回复头、Prompt Injection 清洗、角色隔离与审批闸门离线测试 |
| **M6** | 第 6.3 节本机无头服务层与轻量桌面端：<br>• **M6-A**：`src/personal_agent/server/`（FastAPI / Starlette 本机 `127.0.0.1` HTTP + SSE 服务、一次性随机 Bearer Token 鉴权、会话/模型/审批/Run Telemetry/全局 `/api/events` 与 `LocalBlobStore` `/api/artifacts/{id}` 安全出图）<br>• **M6-B**：`apps/desktop/`（Electron + Next.js Static Export + TypeScript 轻量聊天窗）：IM 暗色气泡流、引用原问条、折叠思考/工具组、编号 `Subagent #N` 卡片、单行统计脚标、内联截图预览（兼容后续 `ego-lite`）、内联审批按钮、系统托盘常驻与原生桌面通知 | 后端 HTTP/SSE 与鉴权/越权测试全绿；桌面端零运行时 Node SSR 进程，一键拉起本机 Daemon 完成对话、并发子 Agent 展示、内联审批与截图渲染 |
| **远期预留（暂搁置）** | 阿里云 ECS / Cloudflare 公网部署、Postgres / OSS / R2 远程存储切换与公网签名 Webhook 回调 | 待本地 M1–M6 核心闭环跑稳后再独立立项推进 |
