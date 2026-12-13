# 通用后台工具与唤醒引擎设计

日期:2026-12-12 | 状态:已对齐(harness-brainstorm 产出,含 Pencil 设计稿 `frontend/designs/agent-website.pen`,待实现;Agent Orchestrate 的前置底座)

## 1. 目标与非目标

### 目标

- 白名单耗时工具(`backgroundable=True`,本期开启 `bash`、`codemode`,后续直接接入 `a2a_call_agent`)默认在前台等待 5 秒;超时未完则**原地无缝转后台**(不终止重跑),原 `tool_call` 立即返回标准句柄闭合当前轮次,释放对话让用户继续交互。
- 后台任务状态与结果落库(`background_tasks` 表),完成/失败时按 `session_id` 串行唤醒 Agent(复用 `RunManager` 启动内部 `task_wakeup` run);若会话正忙,排队至当前 run 结束后合并唤醒一次。
- 用户可在对话页看到当前会话正在跑的后台任务并随时手动终止;前端免刷新接收后台任务变更与唤醒回复。
- 用户手动终止或服务重启中断的任务**不主动唤醒** Agent,而是在用户下次发消息时同事务前置静默回执(`subtype="task_result"`),保证上下文准确且恰好投递一次。

### 非目标

- 不含 Agent Orchestrate / A2A 协议与 `a2a_call_agent`(属子项目 2,完成后直接复用本引擎)。
- 不做多 worker / Redis 分布式队列:延续 `RunManager` 单进程假设,服务重启后残余 `running` 任务统一翻为 `interrupted`。
- 不对 `read`/`edit`/`write`/`skill` 等瞬时或文件写入工具开启转后台(防并发改坏同一文件)。
- 不对 `codemode` 内部嵌套调用二次转后台:仅顶层 `source == "llm"` 生效,`codemode` 作为整体转后台。
- 不做后台任务运行期实时输出日志流(仅展示状态/参数摘要/耗时/终局结果;子项目 2 的 A2A 实时进度卡片另行扩展)。

## 2. 核心决策

| 主题 | 决策 |
|---|---|
| 触发机制 | `asyncio.create_task` + `asyncio.wait(timeout=5.0)`(严禁用 `wait_for`,超时绝不取消原任务);5 秒内完成走原路径且不写 `background_tasks` 表 |
| 拦截边界 | `ToolDispatcher.dispatch()` 仅对 `tool.backgroundable and context.source == "llm"` 拦截;超 5 秒移交 `BackgroundTaskManager` 后立刻退出 `sequential` 锁 |
| 落库真源 | `background_tasks` 存任务全生命周期与最终 `result`/`error`;`messages` 在转后台瞬间落标准 `role="tool"` 占位闭合协议,唤醒时写 `role="user", subtype="task_result"` |
| 唤醒方式 | 进程内直调 `RunManager.start_wakeup_run(session_id)`(不走 HTTP 调 chat),复用既有会话锁、历史修补、压缩与 SSE |
| 静默回执 | 手动终止(`cancelled`)与重启中断(`interrupted`)不唤醒;`notice_delivered=False` 由下次用户 run 同事务前置带入历史并置 `True` |
| 合并策略 | 会话忙时完成的多条后台任务在空闲后合并进同一条 `task_result` 消息,只唤醒一次 LLM |
| 实时推送 | 新增轻量会话级 SSE `GET /api/v1/sessions/{session_id}/events` 推任务变更与 `wakeup_run_started`,前端收到后复用既有 run SSE 订阅 |
| 包落点 | 守 `backend-logic-placement`(不设 `services/`):`db/tasks.py` 存 SQL、`agent/tasks.py` 管运行态与唤醒、`api/routes/tasks.py` 做协议层 |

## 3. 架构

```mermaid
graph LR
    subgraph api["API 层 server/api"]
        s_route["routes/sessions.py - 详情与会话级 SSE"]
        t_route["routes/tasks.py - POST /tasks/:id/cancel"]
    end
    subgraph runtime["对话运行时 server/agent"]
        agent_loop["agent/loop.py - 透传 tool_call_id"]
        runner["agent/runner.py - RunManager 与 start_wakeup_run"]
        btm["agent/tasks.py - BackgroundTaskManager"]
    end
    subgraph tools["工具与模型"]
        disp["tools/dispatcher.py - 5s asyncio.wait 拦截"]
        llm["llm/openai_client.py - 出口剥 subtype 加前缀"]
    end
    subgraph db["存储层 server/db"]
        t_store["db/tasks.py - background_tasks CRUD"]
        m_store["db/messages.py 与 sessions.py"]
    end
    s_route --> runner
    s_route --> btm
    t_route --> btm
    runner --> agent_loop --> disp
    disp -->|"超 5s 移交 adopt"| btm
    btm -->|"空闲唤醒 / 忙时等回调"| runner
    runner -->|"终局回调 on_session_idle"| btm
    btm --> t_store
    runner --> m_store
    runner --> llm
```

## 4. 时序

```mermaid
sequenceDiagram
    participant U as 前端 ChatPage
    participant A as API 与会话 SSE
    participant R as RunManager 与 loop
    participant D as ToolDispatcher
    participant T as BackgroundTaskManager
    participant DB as DB tasks 与 messages
    U->>A: POST /agents/id/runs 并建立会话 SSE
    A->>R: start_run 启动 agent_loop
    R->>D: dispatch bash args tool_call_id
    D->>D: create_task 后 wait 5s 超时
    D->>T: adopt coro_task
    T->>DB: INSERT background_tasks status=running
    T-->>A: 推送 task_started
    D-->>R: 返回 status=backgrounded 与 task_id
    R->>DB: 写标准 role=tool 占位消息，LLM 回复后 run completed
    Note over U,T: 对话已释放，用户可继续发消息，coro_task 在后台继续执行
    T->>DB: coro_task 完成，UPDATE status=completed 与 result
    T-->>A: 推送 task_finished
    alt 会话当前空闲
        T->>R: start_wakeup_run session_id
    else 会话正忙
        R->>T: 当前 run 终局后回调 on_session_idle
        T->>R: start_wakeup_run session_id
    end
    R->>DB: 同事务捞未投递任务，建 task_wakeup run，写 subtype=task_result 并标 notice_delivered=True
    T-->>A: 推送 wakeup_run_started run_id
    A-->>U: 前端自动订阅 /runs/run_id/events 流式展示汇总回复
```

## 5. 数据模型与协议契约

### 5.1 新增表 `background_tasks`(无外键,删 session 时同事务清理)

| 字段 | 类型 | 说明 |
|---|---|---|
| `id` | `String(36)` PK | UUID,对外即 `task_id` |
| `session_id` / `user_id` / `agent_id` | `String(36)` NOT NULL | 归属会话、用户(鉴权)与 Agent |
| `origin_run_id` / `tool_call_id` | `String(36)` / `String(255)` | 发起 run 与关联的 `tool_call_id` |
| `tool_name` / `args` | `String(64)` / `JSON` | 工具名与调用入参快照 |
| `status` | `String(16)` NOT NULL | `running` / `completed` / `failed` / `cancelled` / `interrupted` |
| `result` / `error` | `Text` NULL | 终局结果 JSON 串或失败/取消原因 |
| `wakeup_run_id` | `String(36)` NULL | 消费该任务的 run_id(唤醒 run 或静默带入的用户 run) |
| `notice_delivered` | `Boolean` DEFAULT `False` | 是否已写入对话历史(防重复、保恰好一次) |
| `created_at` / `finished_at` | `DateTime` | 转入后台时间 / 终局时间 |

索引:`idx_bg_tasks_session_status(session_id, status, created_at)`、`idx_bg_tasks_user_status(user_id, status)`。

### 5.2 DDL（MySQL，与 ORM 保持一致）

> 注：`trigger` 为 MySQL 保留字，原始 SQL 中必须使用反引号 `` `trigger` `` 转义。

存量库迁移（MySQL）：

```sql
ALTER TABLE runs
    ADD COLUMN `trigger` VARCHAR(16) NOT NULL DEFAULT 'user' AFTER seq;

CREATE TABLE background_tasks (
    id               VARCHAR(36)  NOT NULL COMMENT 'UUID，对外即 task_id',
    session_id       VARCHAR(36)  NOT NULL COMMENT '归属会话 ID（无 FK，删 session 同事务清理）',
    user_id          VARCHAR(36)  NOT NULL COMMENT '归属用户 ID（鉴权用）',
    agent_id         VARCHAR(36)  NOT NULL COMMENT '归属 Agent ID',
    origin_run_id    VARCHAR(36)  NOT NULL COMMENT '发起该工具调用的 run ID',
    tool_call_id     VARCHAR(255) NOT NULL COMMENT '关联的 LLM tool_call_id',
    tool_name        VARCHAR(64)  NOT NULL COMMENT '工具名（如 bash / codemode）',
    args             JSON         NOT NULL COMMENT '工具调用入参快照',
    status           VARCHAR(16)  NOT NULL DEFAULT 'running' COMMENT 'running / completed / failed / cancelled / interrupted',
    result           TEXT         NULL COMMENT '终局结果 JSON 串',
    error            TEXT         NULL COMMENT '失败/取消/中断原因',
    wakeup_run_id    VARCHAR(36)  NULL COMMENT '消费该回执的 run ID（唤醒 run 或静默前置用户 run）',
    notice_delivered TINYINT(1)   NOT NULL DEFAULT 0 COMMENT '是否已写入对话历史（保恰好投递一次）',
    created_at       DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '转入后台时间',
    finished_at      DATETIME     NULL COMMENT '终局时间',
    PRIMARY KEY (id),
    KEY idx_bg_tasks_session_status (session_id, status, created_at),
    KEY idx_bg_tasks_user_status (user_id, status)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='通用后台工具任务表';
```

新建库完整 `runs` 表（与改后 ORM 一致）：

```sql
CREATE TABLE runs (
    id          VARCHAR(36) NOT NULL,
    session_id  VARCHAR(36) NOT NULL,
    seq         INT         NOT NULL,
    `trigger`   VARCHAR(16) NOT NULL DEFAULT 'user' COMMENT 'user / task_wakeup',
    prompt      TEXT        NOT NULL,
    status      VARCHAR(32) NOT NULL DEFAULT 'running',
    error       TEXT        NULL,
    created_at  DATETIME    NOT NULL DEFAULT CURRENT_TIMESTAMP,
    finished_at DATETIME    NULL,
    PRIMARY KEY (id),
    UNIQUE KEY uq_runs_session_seq (session_id, seq)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='会话执行轮次表';
```

索引说明：
- `background_tasks.PRIMARY KEY (id)`：按 `task_id` 点查、鉴权、终局更新与批量回写 `notice_delivered`。
- `idx_bg_tasks_session_status (session_id, status, created_at)`：覆盖会话列表运行中计数（`WHERE session_id IN (...) AND status = 'running' GROUP BY session_id`），并服务未投递终局任务查询（按 `created_at` 排序）、会话任务列表（左前缀 `session_id`）及删会话批量清理。
- `idx_bg_tasks_user_status (user_id, status)`：服务按用户维度的运行态任务检索。
- 主键延续仓库现有风格（`VARCHAR(36)` UUID，无物理外键），删除 session 时在应用层同事务清理 `background_tasks`。

### 5.3 既有表与消息契约

- `runs` 表新增 `trigger: String(16) NOT NULL DEFAULT 'user'`(`user` | `task_wakeup`)。
- `messages` 表不改 DDL;`db/messages.py` 允许 `role="user"` 携带 `subtype="task_result"`。
- **转后台占位**(`role="tool"`,标准 OpenAI 格式,闭合 `tool_call_id`):
  `{"status":"backgrounded","task_id":"...","tool":"bash","message":"Tool is still running in the background. Do not poll; you will be woken when it finishes."}`
- **唤醒/静默回执**(`role="user", subtype="task_result"`,合并多条未投递终局任务):
  `{"tasks":[{"task_id":"...","tool":"bash","tool_call_id":"call_01","status":"completed","result":"..."}]}`
- **发往 OpenAI 出口**(`openai_client.py`):拷贝剥离 `subtype`,为 `task_result` 加前缀 `[后台任务结果回传，非用户本轮发言]\n`,不改 DB 原文;压缩逻辑(`compaction.py`)将其视作普通对话内容正常参与摘要。

### 5.4 状态机与取消/重启边界

- 内存注册表 `BackgroundTaskManager._live: dict[str, BackgroundTaskHandle]` 仅存 `running` 任务(防 GC 回收 `asyncio.Task`、供取消与关停定位),终局落库后立刻移除。
- **前 5 秒取消主 run**:未转后台,`dispatch()` 捕获 `CancelledError` 同步取消工具协程并重抛。
- **转后台后取消主 run**:后台任务生命周期独立,不受影响。
- **手动终止(`POST /api/v1/tasks/{id}/cancel`)**:验归属(非本人 404)→ 置 `cancel_requested=True` → `asyncio_task.cancel()` → 等终局落库(`status="cancelled", notice_delivered=False`)→ 推 `task_cancelled`,**不唤醒**。`LocalWorkspace` / `LocalWorkspaceBackend` 的 `run()` 在 `CancelledError` 中先 `proc.kill()` 再重抛,防僵尸进程。
- **删 Session**:先取消并等待该 session 所有 `running` 后台任务与活跃 run,再删 `background_tasks` 与 `sessions`。
- **服务重启**:App 启动 lifespan 将残余 `status="running"` 批量置 `status="interrupted", error="server restarted", notice_delivered=False`。

## 6. HTTP / SSE 与前端交互

### 6.1 后端接口(均走 `get_current_user` 鉴权)

- `GET /api/v1/sessions`:`SessionSummaryOut` 增 `running_task_count: int`。
- `GET /api/v1/sessions/{session_id}`:`SessionDetailOut` 增 `background_tasks: list[BackgroundTaskOut]`;`RunOut` 增 `trigger`。
- `POST /api/v1/tasks/{task_id}/cancel`:幂等终止后台任务,返回 `BackgroundTaskOut`。
- `GET /api/v1/sessions/{session_id}/events`:会话级 SSE(15s `: ping\n\n` 心跳),事件类型:`task_started`、`task_finished`、`task_cancelled`、`wakeup_run_started`。

### 6.2 前端交互要点

- **设计稿基线**(`frontend/designs/agent-website.pen`):
  - 新增画板:「对话页 · 后台任务运行中」(`nQzub`)、「对话页 · 后台完成与唤醒」(`QTUhl`)、「后台任务交互状态规范」(`PFSwB`)。
  - 复用组件:新增「运行中后台任务栏」(`D3ZNrv`)、「运行中后台任务栏 · 折叠态」(`CBCIH`)、「后台任务回执分隔条」(`jfezy`);扩展「对话列表项」(`J8yVvO` 增可选后台计数徽标 `zb2W0`)、「Tool Call 卡片」(`INNBz` 增可选后台徽标 `O948vD`)。
- **运行中任务栏(`BackgroundTasksBar`)**:贴靠在对话输入框(`Composer`)正上方、与输入框等宽(`768px`),有 `running` 任务时展示,0 运行任务时自动隐藏;支持**展开/折叠为单行**切换:
  - 展开态:顶行展示运行计数、提示文案与「收起」按钮;逐行列出工具名 + 参数摘要 + 实时计时 +「终止」按钮;点击「终止」后按钮置禁用态「终止中…」(防连点),失败行内展示后端报错并恢复按钮(无静默失败)。
  - 折叠态:单行紧凑展示 `后台运行中 · N 个任务 | 首项摘要 + 耗时` 与右侧「展开」按钮,点击可向上展开任务列表。
- **输入区边框调整**:去掉对话页 `消息滚动区` 与 `输入区` 之间的横向顶边框分割线(同步覆盖所有对话页画板),使消息区与输入框上方的后台任务栏自然衔接。
- **侧边栏、卡片与分隔条**:
  - 侧边栏会话列表项在 `running_task_count > 0` 时展示 `后台 N` 计数徽标。
  - `ToolCallCard` 识别 `status === "backgrounded"` 显示 `后台` 徽标并随终局状态原地刷新(运行中 / 成功 / 已终止 / 失败 / 已中断)。
  - `subtype === "task_result"` 不渲染用户气泡,改为轻量系统分隔条(覆盖单任务完成唤醒、多任务合并唤醒、手动终止静默回执、服务重启中断回执);自动唤醒的 Agent 流式回复可带轻量「后台唤醒」标识。
- **免刷新唤醒**:`useSessionManager` 为当前打开的非草稿会话保持会话级 SSE,收到 `wakeup_run_started` 自动调用现有 `subscribe(sessionId, run_id)` 接上流式输出;后台任务运行期间输入框始终可发送。

## 7. 文件树(新增/修改)

```
backend/server/db/models.py                     # 改:新增 BackgroundTask ORM;Run 加 trigger 列
backend/server/db/tasks.py                      # 新增:background_tasks CRUD、未投递查询、重启中断清理
backend/server/db/messages.py                   # 改:允许 role=user 携带 subtype=task_result
backend/server/db/sessions.py                   # 改:create_run 支持 trigger;list_sessions 计 running_task_count;删 session 同步清表
backend/server/agent/context.py                 # 改:新增 task_result_message() 构造与格式化
backend/server/llm/openai_client.py             # 改:出口剥离 subtype=task_result 并加非用户发言前缀
backend/server/agent/tasks.py                   # 新增:BackgroundTaskManager(_live、adopt、cancel、会话SSE、唤醒调度)
backend/server/agent/runner.py                  # 改:start_run 静默前置未投递回执;新增 start_wakeup_run;终局回调 on_session_idle
backend/server/agent/loop.py                    # 改:registry.execute() 透传 tool_call_id
backend/server/tools/registry.py                # 改:execute() 接收可选 tool_call_id 透传 dispatcher
backend/server/tools/dispatcher.py              # 改:Tool 加 backgroundable/background_timeout;5s wait 拦截转后台
backend/server/tools/{bash,codemode/tool}.py    # 改:开启 backgroundable=True
backend/server/sandbox/workspace.py             # 改:LocalWorkspaceBackend.run() 在 CancelledError 时 kill 子进程
backend/server/local/workspace.py               # 改:LocalWorkspace.run() 在 CancelledError 时 kill 子进程
backend/server/api/schemas/{sessions,tasks}.py  # 改/新增:BackgroundTaskOut、running_task_count、trigger
backend/server/api/routes/{sessions,tasks}.py   # 改/新增:会话级 SSE、detail/summary 扩展、POST /tasks/{id}/cancel
backend/server/api/app.py                       # 改:挂载 task_manager、注册 tasks 路由、lifespan 重启中断清理与关停取消
backend/server/tests/test_background_tasks.py   # 新增:完整 pytest 覆盖(每用例带意图注释)
frontend/src/lib/{types,api,chat-state}.ts      # 改:BackgroundTask 类型、cancel/sessionEvents API、task_result 与任务状态纯函数
frontend/src/features/chat/{useSessionManager,ChatPage,Composer,ToolCallCard,MessageList,ConversationSidebar}.*  # 改:输入框上方可折叠任务栏挂载/去输入区顶边框/终止/自动唤醒/徽标
frontend/src/features/chat/BackgroundTasksBar.tsx # 新增:贴靠输入框上方的可折叠后台任务栏与终止交互
frontend/src/lib/chat-state.test.ts             # 改:新增后台任务与唤醒状态转换单测
```

## 8. 验收标准

- [ ] **5 秒边界**:`bash`/`codemode` 5 秒内完成走原同步路径,不写 `background_tasks`;超 5 秒原地转后台写 `running`,原 `role="tool"` 立即闭合,当前 run 正常结束且用户可继续发消息。
- [ ] **白名单隔离**:`read`/`write`/`edit`/`skill` 与 `codemode` 内部嵌套调用永不触发转后台。
- [ ] **完成唤醒与合并**:后台 `completed`/`failed` 写 `result`/`error` 后,空闲立即启动 `task_wakeup` run;会话忙时排队,当前 run 结束自动合并为 1 次唤醒;LLM 出口消息不含 `subtype` 键。
- [ ] **手动终止与静默回执**:`POST /api/v1/tasks/{id}/cancel` 验权(非本人 404)、杀子进程、标 `cancelled` 且不唤醒;下次用户发消息时同事务前置 `task_result` 回执且仅投递一次。
- [ ] **生命周期健壮性**:删 session 先停后台任务再清表;服务重启残余 `running → interrupted`;前 5 秒取消主 run 同步停工具,转后台后取消主 run 不影响后台任务。
- [ ] **前端完整交互**:输入框正上方展示运行中任务栏(支持单行折叠与展开切换)且去掉消息区与输入区顶边框分割线;侧边栏展示运行中任务计数;手动终止含防连点与行内失败提示;免刷新自动流式渲染唤醒回复;`ToolCallCard` 显示后台徽标并随终局刷新;`task_result` 渲染为分隔条而非用户气泡。
- [ ] **测试纪律**:后端 pytest 每用例带意图注释(守 `general-test-required`),前端 vitest 与全量既有测试通过。

## 9. 风险点

| 风险 | 缓解 |
|---|---|
| `background_tasks` 并发竞争(后台刚完成同时用户发消息,导致重复投递或漏唤醒) | 所有「捞未投递 + 置 `notice_delivered=True`」均在 `RunManager._retain_start_lock(session_id)` 内同事务执行;无未投递行则 `start_wakeup_run` 直接空返 |
| 超时释放 `sequential` 锁后,模型紧接着再发 `bash` 并发改同一目录 | 符合 shell 后台作业语义(与 DSH 5s 后台一致);占位文案提示模型不要盲目重跑同一命令 |
| `bash` 取消后残留孤儿子进程 | `LocalWorkspace` / `LocalWorkspaceBackend` 在 `CancelledError` 中显式终止进程组(`kill` + `wait`);OpenSandbox 走 `interrupt` |
| 后台结果极大撑爆上下文 | 工具自身已有 64KB 截断上限;`task_result` 回执落库后正常参与现有 `compaction` 压缩 |
| 存量 MySQL/SQLite 已有 `runs` 表缺 `trigger` 列 | 按仓库现有建表/迁移方式补列并给默认值 `'user'`,老数据零破坏 |
