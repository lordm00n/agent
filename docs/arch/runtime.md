# 运行时、工具、异步编排与多实例协同

> 现状说明（as-is）。全景与数据模型见 [README.md](README.md)，工作区与 Skills/`AGENTS.md` 见 [workspace-and-assets.md](workspace-and-assets.md)。

## 1. 核心运行态组件分工

全仓运行态核心由后端三个协作组件 + 前端一个主状态 Hook 构成：

| 组件 | 位置 | 管什么 | 索引键 | 状态寿命 |
|---|---|---|---|---|
| `RunManager` | `backend/server/agent/runner.py` | 活着的 Run：租约启动、后台 `agent_loop`、压缩/落库、跨实例订阅与取消、终局 CAS | `run_id`（兼 `session_id → run_id`） | 本机执行句柄，终局即摘除 |
| `BackgroundTaskManager` | `backend/server/agent/tasks.py` | 通用后台工具与 SubAgent：原地接管、立即派生、属主取消、会话级 SSE、空闲唤醒 | `task_id` | 本机 `_live` 句柄，终局即摘除 |
| `InstanceLiveness` | `backend/server/liveness.py` | 集群存活性：实例心跳、NX 锁 Reaper 僵尸回收、SubAgent 漏唤醒补偿 | `instance_id` | 随进程生命周期运行 |
| `useSessionManager` | `frontend/src/features/chat/useSessionManager.ts` | 对话页唯一状态入口：列表/草稿/详情缓存、模型解析、双通道 SSE 订阅与动作收口 | 前端 `sessionId` / `runId` | React 常驻组件树内 |

术语消歧（避免混淆三种 “session”）：

- **聊天会话（`ChatSession`）**：用户与 Agent 的持久化对话，分 `user` / `a2a` / `subagent` 三种 `trigger`。
- **登录会话**：JWT + Redis `jwt:session:{jti}` 登录白名单（`RedisSessionStore`）。
- **前端草稿会话**：尚未落库的本地占位，首发成功拿到 `X-Session-Id` / `X-Run-Id` 后原地绑定为真实 `ChatSession`。

## 2. 主 Run 全生命周期与上下文管理

### 2.1 启动、执行、压缩与终局时序

```mermaid
sequenceDiagram
    participant FE as 前端 (useSessionManager)
    participant RT as api/routes/sessions.py
    participant RM as RunManager
    participant REDIS as Redis (Lease / Stream)
    participant DB as MySQL
    participant WS as Workspace (Sandbox / Local)
    participant LLM as OpenAIClient

    FE->>RT: POST /agents/{id}/runs (同步监听 http.disconnect)
    RT->>RM: start_run(model, mode, workspace_dir)
    RM->>REDIS: 获取 session_lease(lock:session:{sid}, 30s 自动续期)
    RM->>DB: user_setup 校验归属/串行/读取历史与绑定快照(即刻释放连接)
    RM->>WS: prepare_workspace (ensure沙箱 / sync_skills / 扫catalog / sync_agents_md_down)
    Note over RM: 准备期任一步失败 → 503 RunSetupFailed<br/>不建 session/run/消息；客户端早断 → 499 / discard_start
    RM->>RM: 展开 /skill: 命令 · 拼 system_prefix · 新会话触发 before_session_start hook
    RM->>DB: locked_session(父行锁) + 验租 → 建 session/run/初始消息(含未投递任务回执)
    RM->>RM: 同步登记 _runs/_active_by_session 并拉起 _execute Task (commit后无await)
    RM-->>RT: 返回 (session_id, run_id)
    RT-->>FE: SSE 响应头 (X-Session-Id, X-Run-Id) + 订阅 run:events:{run_id}

    loop agent_loop (最多 30 turns)
        RM->>DB: before_request ① 忙时安全点领取已完成/失败 sub_agent 回执并推 task_result
        RM->>RM: before_request ② 估算 token；超 context_window - reserve_tokens 时生成摘要并写 compactions
        RM->>LLM: client.stream(wire_messages, registry.schemas())
        LLM-->>RM: TextDelta / ToolCallDelta / Finish(usage)
        RM->>REDIS: XADD run:events:{run_id} (写前共享行锁校验属主)
        RM->>DB: persist_message 逐条独立事务落库并回填 seq
        alt 有 tool_calls
            RM->>WS: ToolRegistry.execute → ToolDispatcher.dispatch (parallel / 整批降级 sequential)
            RM->>DB: 按批内原始顺序逐条落库 tool 消息
        end
    end

    RM->>WS: _do_finish_and_publish: max_turns 停后台任务 → 回写 AGENTS.md (Sandbox)
    RM->>DB: finish_run 条件 CAS (WHERE id=? AND status='running') 第一终局者胜
    RM->>RM: 触发 run_done hook → 广播终局事件 → 摘注册表并释放 workspace_lease
    RM->>RM: 非 cancelled / 非 max_turns 时异步触发 task_manager.on_session_idle(sid)
```

### 2.2 关键机制要点

- **多模型解析与多模态投影**（`runner.py:_resolve_model`、`llm/openai_client.py`）：请求显式 `model` > 会话 `meta["model"]` > `settings.default_model`；显式传未知模型在抢租约前直接 400。历史模型已下线时续聊自动回退默认模型。`messages.attachments` 仅保存轻量 S3 引用（绝不落 base64 至 MySQL/Redis/OTel）；视觉模型在 wire 投影期并发拉取最新 8 张附件转 `image_url`（工具批附件于整批 `role="tool"` 后追加合成 `role="user"`，GIF 自动拆静帧），纯文本模型稳定投影为含 `attachment_id` 的确定性占位文本。
- **逐条落库与断线修补**（`run_context.py`、`agent/context.py`）：`assistant` 消息在执行工具前先落库，`tool` 消息整批结束后按原始顺序落库；重加载历史时 `history_view` 按最新 `compactions` 截断并对异常中断的 run 补齐未闭合 `tool_calls` 占位。
- **上下文压缩**（`agent/compaction.py`）：仅当模型配置了 `context_window` 时启用。估算以保留段内最新带 `usage_tokens` 且晚于最新检查点的 assistant 为锚点，后续用本地估算（ASCII 4 字/token，非 ASCII 1 字/token）；切点按完整片段回累 `keep_recent_tokens`，**绝不拆分 `tool_calls` 与其 `tool` 结果**；摘要请求直调 `llm.stream` 不经过 `agent_loop`。
- **进程内 Hook**（`agent/hooks.py`）：支持 `before_session_start`（新会话首次运行，可按 `BEFORE_USER` / `AFTER_USER` 注入 `subtype="context"` 消息）和 `run_done`（终局落库后、终局事件发出前）；串行分发、单 handler 默认 5s 超时、fail-open（不吞 `CancelledError`）。
- **失控与截断保护**（`agent/loop.py`）：`finish_reason == "length"` 时绝不执行可能截断的工具参数，统一回填 `TRUNCATED_ERROR` 让模型重发；超过 `max_turns=30` 触发失败终局，同时取消本会话运行中的后台任务并抑制空闲唤醒。
- **OTel 观测与运行时评测**（`server/telemetry.py`）：默认关闭（no-op）；开启后按 4 个 `InstrumentationScope`（`agent.runtime` / `agent.llm` / `agent.tools` / `agent.a2a`）经 OTLP/HTTP 上报至 Opik 或 Collector。`RunManager._execute` 显式用空 `Context()` 建 Root Span 并按 `thread_id=session_id` 聚合多轮与 `task_wakeup`；`OpenAIClient._stream_with`、`ToolDispatcher._invoke`（含 `codemode` 嵌套与 5s `adopt` 转后台真实耗时）、`run_subagent` 与 A2A W3C `traceparent` 自动串联同一 Trace，终局上报 `gen_ai.evaluation.result` 事件。

## 3. 工具分发、CodeMode 与共享文件写保护

```mermaid
flowchart LR
    LOOP["agent_loop<br/>整批 parallel 或降级 sequential"] --> REG["ToolRegistry.execute<br/>批边界 begin/end_tool_batch<br/>结果序列化为 JSON"]
    REG --> DISP["ToolDispatcher.dispatch<br/>查工具 · 参数校验 · sequential 锁 · 异常收敛"]

    DISP --> FS["read / write / edit"]
    DISP --> SH["bash (5s 原地转后台)"]
    DISP --> SK["skill (读 catalog 快照)"]
    DISP --> WEB["web_fetch (SSRF 校验 · HTML→Markdown)<br/>web_search / web_extract (Tavily Key 留后端)"]
    DISP --> SA["sub_agent (立即后台派生)"]
    DISP --> A2A["a2a_call_agent (5s 原地转后台)"]
    DISP --> CM["codemode (5s 原地转后台)"]

    FS --> FG["FileGuard<br/>私有 FileVersionTracker<br/>+ Redis lock:file:{sha256}"]
    FG --> WS["Workspace"]
    SH --> WS
    SK --> WS

    CM -->|"写入 runner.py / script.py / tools.json<br/>fork 独立 FileVersionTracker"| BG["工作区后台进程<br/>python3 runner.py --port --token"]
    BG <-->|"WebSocket (workspace.endpoint)<br/>call / result / output / done"| CM
    CM -->|"source='codemode'<br/>不含 codemode / sub_agent"| DISP
```

### 3.1 内置工具矩阵（per-run 由 `tools/builtin.py:build_registry` 组装）

| 工具 | 并发模式 | 后台化 | 注入条件与说明 |
|---|---|---|---|
| `read` | `parallel` | 否 | 行式读取（上限 2000 行），经 `FileGuard` 记录版本基线与已读行区间 |
| `write` / `edit` | `sequential` | 否 | 经 `FileGuard` 持 Redis 写锁校验全量 SHA-256 与覆盖区间后写入 |
| `bash` | `sequential` | 15s `adopt` | 在工作区执行命令，默认超时 30s，输出截断 64KB |
| `skill` | `parallel` | 否 | 读本 Run `SkillCatalog` 快照或该 skill 目录内资源文件 |
| `web_fetch` | `parallel` | 否 | 宿主侧直抓公开网页并将 HTML 转为 Markdown（常规浏览器头，DNS 拦截非公网 IP，原始响应限 1MB，遇 `image/*` 引导切换 `view_image`） |
| `view_image` | `parallel` | 否 | 主模型含 `"image"` 模态或配置了 `llm.vision_model` 时注册；支持互斥三参 `path` / `url` / `attachment_id`，静态图缩放至 ≤1280px，GIF 合成去重抽 1–8 帧带时间戳静态 PNG 落 S3 并挂 `role="tool"` 的 `attachments`（视觉主模型 wire 层紧跟合成 `user` `image_url`，纯文本主模型单轮调 `vision_model` 返文字） |
| `web_search` | `parallel` | 否 | 仅当 `tools.tavily.api_key` 非空时注册，宿主侧调 Tavily Search API |
| `web_extract` | `parallel` | 否 | 仅当 `tools.tavily.api_key` 非空时注册，宿主侧调 Tavily Extract API（默认 `advanced`），由模型在遇反爬或 JS 空壳时主动调用 |
| `a2a_call_agent` | `parallel` | 15s `adopt` | 仅 Sandbox 模式 + 非 SubAgent + 配置了非空编排目标时注入 |
| `sub_agent` | `parallel` | 立即登记 | 仅主 Run / `task_wakeup`（Local 与 Sandbox 均可用）；子实例与 A2A 禁止 |
| `codemode` | `parallel` | 15s `adopt` | 沙箱/本机跑 Python 异步脚本，经 WebSocket 回调同一 `ToolDispatcher`；per-run 单锁串行 |

批并发规则（`agent_loop`）：单轮调用中只要包含任意 `sequential` 工具，**整批降级为串行**；全为 `parallel` 时并发执行，但 `tool` 消息仍严格按批内原始顺序落库。

### 3.2 `FileGuard` 并发写保护（`tools/file_versions.py`）

用于保护主 Agent 与多个并行 SubAgent 共享同一工作区时不被静默覆盖：

- 每个主 Run、每个 SubAgent 各持独立 `FileVersionTracker`；单轮工具批内读写先写入 `_staged`，整批结束才提交到 `_committed`（同批并发工具看不到彼此刚改的文件，必须下轮重读）。
- `codemode` 启动脚本前 `fork()` 独立 tracker，脚本内读写互可见但不污染父模型基线。
- 写前按规范路径键（`local:{realpath}` 或 `sandbox:{scope}:{normpath}`）获取可续期 Redis 分布式锁 `lock:file:{sha256}`（TTL 15s，Redis 异常 **fail-closed** 拒写），核验文件存在性、无损 UTF-8、全量字节 SHA-256 及已读行范围，冲突返回稳定错误码（`READ_REQUIRED` / `FILE_CHANGED` / `FILE_DELETED` / `PARTIAL_READ` / `UNSAFE_DECODE` / `FILE_LOCK_UNAVAILABLE`）交模型自行合并重试。

## 4. 异步编排：后台任务、SubAgent 与 A2A

系统存在三种异步执行形态，共享 `background_tasks` 表与会话级 SSE，但生命周期和隔离边界不同：

```mermaid
flowchart TB
    MAIN["主会话 Run (trigger=user / task_wakeup)"]

    MAIN -->|"超 15s 未完 (asyncio.wait)<br/>bash / codemode / a2a_call_agent"| ADOPT["BackgroundTaskManager.adopt()<br/>原地移交原协程，返回 backgrounded 占位"]
    MAIN -->|"立即登记<br/>sub_agent"| LAUNCH["BackgroundTaskManager.launch_subagent()<br/>父→子行锁同事务建隐藏子会话/子Run/任务"]

    ADOPT -->|"a2a_call_agent 经 HTTP SSE"| A2ASRV["/a2a/agents/{target_id}<br/>目标 Agent 独立 Sandbox 会话 (trigger=a2a)"]
    LAUNCH --> SUB["run_subagent()<br/>隐藏子会话 (trigger=subagent) · 共享父工作区"]

    ADOPT --> WATCH["watcher 落库 CAS + 广播 session:events:{sid}"]
    SUB --> WATCH

    WATCH -->|"父 Run 忙时安全点 (completed/failed)"| SAFE["before_request 领取回执<br/>写 subtype=task_result + 推 TaskResultEvent"]
    WATCH -->|"会话空闲时 (completed/failed)"| WAKE["start_wakeup_run (trigger=task_wakeup)<br/>合并所有未投递终局任务唤醒主 Agent"]
```

| 维度 | 通用后台工具（`bash` / `codemode`） | SubAgent（`sub_agent`） | A2A 编排（`a2a_call_agent`） |
|---|---|---|---|
| 触发方式 | 前台等 15s，超时原地 `adopt`（绝不用 `wait_for` 取消原协程） | 专用立即后台登记，直接返回句柄 | 前台等 15s，超时原地 `adopt`；首帧即回调 `context_id` / `task_id` |
| 运行环境 | 与主会话一致 | Local 与 Sandbox 均可用，**与父会话共享工作区** | **仅 Sandbox**，目标 Agent 拥有独立沙箱与独立会话 |
| 会话与历史 | 无独立会话 | 隐藏子会话 `trigger="subagent"`（复用 `sessions`/`runs`/`messages`/`compactions`/`RunStream`） | 正常可见子会话 `trigger="a2a"`，记录 `parent_session_id`/`parent_agent_id` |
| 追问与额度 | 无 | 按 `subagent_id` 追问最多 5 次；并发上限 4、单轮上限 8、单轮最多 20 turns、输出截断 32K | 传 `context_id` 续聊；`call_depth` 受 `a2a.max_depth`（默认 3）防环限制 |
| 权限与递归 | 沿用主 Run | 支持 `tools` / `skills` 子集白名单；禁用 `sub_agent`/`a2a_call_agent` 及内部转后台 | 仅白名单 `agent_orchestrations` 目标；站内 `typ="a2a"` JWT |
| 结果回传 | **双路径**：父 Run 忙时在每轮 `before_request` 安全点领取注入；空闲触发 `task_wakeup`；静默终局下次用户消息前置合并 | **双路径**：同通用后台工具（另由 Reaper 兜底漏唤醒） | **双路径**：同通用后台工具 |
| 取消联动 | 停父 Run 级联取消本轮所有存活后台任务；可单独 `/tasks/{id}/cancel` | 同左；取消子任务同步终局子 Run 并广播 `RunStream` | 同左；取消时客户端向目标端点发 `tasks/cancel` 联动取消子 Run |

## 5. 多实例协同、事件流与容错

```mermaid
flowchart LR
    subgraph instA["后端实例 A (请求接入 / 观察者)"]
        REQ["SSE 订阅 / Cancel / Delete"]
        CTRL_A["RunControl / TaskManager"]
    end

    subgraph redis["共享 Redis"]
        STREAM[("Stream: run:events:{run_id}<br/>TTL 3600s · ID={seq}-0")]
        PS_RUN["Pub/Sub: run:cancel:{owner}"]
        PS_TASK["Pub/Sub: task:cancel:{owner}"]
        PS_SESS["Pub/Sub: session:events:{sid}"]
        ALIVE["心跳: instance:alive:{id}<br/>+ 锁: reaper:lock"]
    end

    subgraph instB["后端实例 B (Run / Task 属主)"]
        EXEC["Run._execute / Task._watch"]
        LST["Cancel Listener"]
        REAPER["InstanceLiveness<br/>心跳 + Reaper"]
    end

    DB[("MySQL<br/>runs / background_tasks<br/>owner_instance_id")]

    EXEC -->|"写前共享行锁验属主 → XADD"| STREAM
    EXEC -->|"PUBLISH"| PS_SESS
    REQ -->|"XREAD BLOCK 1s + 查库补终局帧"| STREAM
    REQ -->|"SUBSCRIBE"| PS_SESS
    CTRL_A -->|"查 owner_instance_id → PUBLISH 重试<br/>轮询 DB 直到真终局 (超时 fail-closed 503)"| PS_RUN
    CTRL_A --> PS_TASK
    PS_RUN --> LST --> EXEC
    PS_TASK --> LST
    REAPER <--> ALIVE
    REAPER -->|"仅回收心跳已过期属主的 running 行<br/>+ 补发漏唤醒"| DB
```

多实例关键契约（硬性规则见 [backend-multi-instance-concurrency.md](../llmwiki/guardrails/backend-multi-instance-concurrency.md)）：

- **Run 事件重放与补帧**（`agent/run_stream.py`）：每次 `XADD` 前对 `runs` 行加共享锁校验 `status == 'running'` 且 `owner_instance_id == self._instance_id`；若已被 Reaper 收回，抛 `_RunRevoked` 立即停写。读端 `XREAD BLOCK 1000`，超时后查 DB：若 DB 已非 `running` 且 Stream 尾部未包含终局帧，则按 DB 真实状态合成终局帧，绝不丢失终局。
- **跨实例取消与删会话**（`agent/run_control.py`、`agent/tasks.py`）：禁止因本机查不到句柄直接翻库。调用方读取 `owner_instance_id`，循环向属主频道发 Pub/Sub 指令并轮询 DB 直到真实终局（最多 5s，超时或 Redis 异常 fail-closed 返回 503）。删会话前持 `session_lease` 先停活跃 Run 与所有后台任务（含已被 Reaper 标 `interrupted` 但属主恢复在线的任务，需等 `task:stopped:{owner}:{tid}` 确认），再在父行锁下复核无新 running run 后删库。
- **存活性与僵尸回收**（`liveness.py`）：每实例启动生成带随机后缀的唯一 `instance_id`（防同 Pod 重启撞旧心跳），每 10s 续期 30s TTL；每 30s 全集群抢 `reaper:lock`（25s TTL），批量 `MGET` 校验 `running` 记录的属主心跳——仅回收心跳已失联或无属主记录为 `interrupted`（Redis 故障时 fail-safe 跳过本轮，绝不误杀存活实例），随后对存在未投递 `completed`/`failed` SubAgent 结果的会话补发 `start_wakeup_run`。
- **优雅停机**：`lifespan` 逆序执行——先置 `stopping=True`（`/readyz` 返回 503）→ 停 Reaper → 取消准备中启动并停止本机所有 Run（记 `interrupted`，兜底仅清本 `instance_id` 残余）→ 停止本机后台任务（记 `interrupted`，不唤醒）→ 关闭 `SandboxManager` 本机客户端（不 `kill` 远端）→ 删本实例心跳键 → 关闭外部连接与连接池。

## 6. 前端架构与双通道 SSE

前端（`frontend/src/`）采用 React + TypeScript + Vite，**原生 History API 路由**（`lib/routes.ts`：`/login`、`/chat`、`/chat/:id`、`/agents`、`/agents/new`、`/agents/:id/edit`、`/skills`、`/skills/:id`）。

- **常驻三 Tab 壳**（`App.tsx`）：登录态经 `/api/v1/auth/me` 验真后进入应用壳；`ChatPage`、`AgentsPage`、`SkillsPage` 同时挂载，非活动页 CSS `hidden` 隐藏，切换 Tab 不丢失进行中的流式状态。
- **状态收口与纯函数分层**：`useSessionManager.ts` 负责所有网络与订阅 ref（`subs`、`runBySession`、`startControllers`、`inFlightDetail` 请求去重）；`lib/chat-state.ts` 以纯函数实现两种视图构建：
  - 进行中：`applyEvent`（Run SSE，按 `seq > lastSeq` 去重）+ `applySessionEvent`（Session SSE，原地更新 `backgroundTasks` 与对应 `ToolCallCard` 五态）；
  - 权威重建：`entriesFromRuns`（按后端详情 API 重建，终局或断线重连后始终以 DB 为准，不猜状态）。
- **双通道 SSE 协同**：
  - **Run SSE**（`POST /agents/{id}/runs` 或 `GET /runs/{id}/events?after_seq=0`）：推送文本增量、工具起止与 `tool_meta`（如 A2A 首帧 `context_id`、SubAgent 信息）、忙时 `task_result`、压缩提示及终局事件；本地 `abort()` 仅断订阅，停止必须走 `POST /runs/{id}/cancel`（并展示级联取消摘要）。
  - **Session SSE**（`GET /sessions/{id}/events`）：为当前打开的非草稿会话常驻维持，接收 `task_started` / `task_updated` / `task_finished` / `task_cancelled` / `wakeup_run_started`，实现后台任务栏实时更新与免刷新自动接管唤醒 Run；断线退避重连后自动回 DB 对齐。
- **SubAgent 只读悬浮面板**（`SubAgentPanel.tsx`）：覆盖在主对话右侧，按 `subagent_id` 聚合多轮委派与追问，复用 `GET /tasks/{id}/subagent` + `GET /runs/{sub_run_id}/events` 实时跟流，支持切换多个 SubAgent 与单独终止，无子输入框。
- **多模态图片粘贴与回显**（`Composer.tsx`、`MessageList.tsx`、`ToolCallCard.tsx`、`ImageAttachments.tsx`）：支持 `⌘V` 粘贴与选图直传 `POST /api/v1/attachments/images`（支持纯图发送，上传中锁发送钮，超限/格式错/503 内联报错与单张重试），历史与 `view_image` 展开画廊统一经 `api.ts:fetchAttachmentObjectUrl` 带 Bearer JWT 拉取 `/api/v1/attachments/{id}` 转 ObjectURL 缓存并支持大图灯箱浏览。
