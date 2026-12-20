# Agent Orchestrate（A2A 多 Agent 编排）技术设计

日期：2026-12-20 | 状态：已对齐（含 Pencil 设计稿 `frontend/designs/agent-website.pen`：`w7SfV`、`gW1kj`、`aew4n`、`Kth1e`、`MGDah`、`bgk97`、`gEpzE`）

## 1. 目标与非目标

### 目标

- **Agent Orchestrator 配置（仅 Sandbox 区块）**：在 Agent 创建/编辑页的 `Sandbox 配置` 区块内管理可编排的站内目标 Agent 列表（自动排除自身，保存走 `expected_revision` CAS）。
- **标准 A2A 服务端点**：使用官方 `a2a-sdk` 类型 + FastAPI 自挂路由为每个站内 Agent 暴露标准接口：
  - `GET /a2a/agents/{agent_id}/.well-known/agent-card.json`（由 `agents` + 绑定的 `skills` 组装 `AgentCard`）
  - `POST /a2a/agents/{agent_id}`（JSON-RPC：`message/send`、`message/stream` SSE、`tasks/get`、`tasks/cancel`，内部转调 `RunManager`）
- **`a2a_call_agent` 工具（仅 `sandbox` 模式注入）**：使用 `a2a-sdk` Client 统一走 `message/stream` SSE 调用已配置的目标 Agent；`local` 模式不注入。
- **后台执行与自动唤醒**：复用 `BackgroundTaskManager`（`backgroundable=True`），首帧 SSE 拿到 `contextId`（子 `session_id`）后立刻透传前端；跑完自动唤醒主 Agent。
- **聊天双向联动 UI**：主会话渲染专属 `A2A 编排任务卡片`（支持运行中/终局一键跳转子会话）；子会话作为真实 `ChatSession` 归入左侧对应 Agent 分组，并带可点击 `Session 来源标签` 跳回主会话。

### 非目标

- v1 不支持在 UI 配置外部 A2A URL / 外部鉴权凭据（协议层已按标准 A2A 实现，后续仅扩展目标源表与配置表单）。
- `local` 模式不提供 `a2a_call_agent`（留给后续进程内 AgentTeam / SubAgent 工具）。
- 不在主对话 A2A 卡片内平铺子 Agent 完整 token 流（运行中展示状态与摘要，完整过程点击卡片跳转子会话查看）。
- 不在 `init_db` 中执行运行时 `ALTER TABLE`（存量库变更走发布前手工 DDL）。

## 2. 架构

```mermaid
graph LR
    subgraph fe["前端 frontend/src"]
        af["AgentFormPage - Sandbox/Orchestrator"]
        chat["ChatPage - A2A卡片 & 来源标签"]
        side["ConversationSidebar - A2A徽标"]
    end
    subgraph api["协议层 server/api"]
        r_ag["routes/agents.py - 编排配置CRUD"]
        r_a2a["routes/a2a.py - Card & JSON-RPC SSE"]
        r_ses["routes/sessions.py - 会话来源字段"]
    end
    subgraph a2a["领域包 server/a2a"]
        card["card.py - AgentCard组装"]
        proto["protocol.py - RunManager桥接"]
        cli["client.py - a2a-sdk SSE客户端"]
        tool["tool.py - a2a_call_agent"]
    end
    subgraph rt["对话运行时 & 存储"]
        rm["agent/runner.py - RunManager"]
        btm["agent/tasks.py - BackgroundTaskManager"]
        disp["tools/dispatcher.py - 后台接管"]
        db["db/agents.py & sessions.py & tasks.py"]
    end
    af --> r_ag --> db
    chat --> r_ses --> rm
    side --> r_ses
    rm --> disp --> tool --> cli
    cli -->|"HTTP + Bearer JWT (SSE)"| r_a2a
    r_a2a --> card --> db
    r_a2a --> proto --> rm
    disp -->|"超5s adopt + meta"| btm --> rm
```

### 包落点与多实例约束

- 遵循 `backend-logic-placement`：不设 `services/`，A2A 领域逻辑集中于 `server/a2a/`；SQL 仅在 `server/db/`。
- 遵循 `backend-multi-instance-concurrency`：
  - `agent_orchestrations` 写入先 `lock_agent` 锁父行，并纳入 `AgentOut.revision` 哈希防并发覆写。
  - `message/stream` 鉴权与建 run 完成后**立刻释放 DB 连接**再进入 SSE 推流，响应头带 `Cache-Control: no-cache, no-store, no-transform` 与 `X-Accel-Buffering: no`。
  - `tasks/get` 读 DB 真源；`tasks/cancel` 走 `RunManager.cancel_and_wait` 跨实例取消，禁止本地查不到就直接翻 DB。
  - 站内 A2A 客户端通过 `settings.a2a_base_url` 走标准 HTTP 调用，鉴权使用短时效 `typ="a2a"` Bearer JWT（由 `jwt_secret` 签发，含 `sub=user_id`，兼顾 `task_wakeup` 无原始请求头场景与标准 `Authorization: Bearer` 契约）。

## 3. 核心时序（A2A SSE + 首帧 `contextId` + 后台唤醒）

```mermaid
sequenceDiagram
    participant U as 主会话前端
    participant RM as 主 RunManager & Dispatcher
    participant Tool as a2a_call_agent (a2a-sdk)
    participant A2A as POST /a2a/agents/:id
    participant CRM as 子 RunManager
    participant BTM as BackgroundTaskManager
    U->>RM: 发消息(Sandbox模式)
    RM->>Tool: dispatch a2a_call_agent(target_agent_id, prompt, context_id?)
    Tool->>A2A: JSON-RPC message/stream (Bearer JWT + metadata.call_depth)
    A2A->>CRM: start_run(trigger=a2a, parent_session_id, parent_agent_id, mode=sandbox)
    CRM-->>A2A: 返回 child_session_id & child_run_id
    A2A-->>Tool: SSE 第1帧 Task(id=run_id, contextId=child_session_id, state=working)
    Tool-->>RM: 写入 tool_meta(child_session_id, a2a_task_id, target_agent_name) 并发 tool_meta SSE
    RM-->>U: A2A 卡片立刻激活「查看对话 ↗」可跳子会话
    loop 子 Agent 执行
        CRM-->>A2A: AgentEvent(text_delta / done / error / cancelled)
        A2A-->>Tool: SSE TaskArtifactUpdateEvent / TaskStatusUpdateEvent
    end
    Note over RM,BTM: 若超5s未完，Dispatcher adopt 移交 BTM(带 meta 落库并推 task_started)，主对话释放
    A2A-->>Tool: SSE 终局帧 status-update(state=completed, final=true)
    Tool-->>BTM: 返回结构化结果(含 context_id/task_id/summary)
    BTM->>RM: task_finished 推送 + start_wakeup_run 唤醒主 Agent
    RM-->>U: 主 Agent 汇总子 Agent 结果并回复
```

## 4. 数据模型与协议契约

### 4.1 MySQL 变更（发布前手工 DDL，禁止运行时 `ALTER TABLE`）

```sql
CREATE TABLE agent_orchestrations (
    agent_id        VARCHAR(36) NOT NULL COMMENT '主 Agent ID（无 FK，删除 Agent 时同事务清理）',
    target_agent_id VARCHAR(36) NOT NULL COMMENT '被编排的站内目标 Agent ID（禁止等于 agent_id，删目标 Agent 时同步清理）',
    position        INT         NOT NULL DEFAULT 0 COMMENT '目标 Agent 在配置页的展示顺序（从 0 递增）',
    created_at      DATETIME    NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '绑定创建时间（DB 时钟）',
    PRIMARY KEY (agent_id, target_agent_id),
    KEY idx_agent_orch_agent_pos (agent_id, position),
    KEY idx_agent_orch_target (target_agent_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='Agent Sandbox 编排目标绑定';

ALTER TABLE sessions
    ADD COLUMN `trigger`         VARCHAR(16) NOT NULL DEFAULT 'user' COMMENT '会话创建触发源：user（用户直接发起）| a2a（主 Agent 经 A2A 编排发起）' AFTER workspace_dir,
    ADD COLUMN parent_session_id VARCHAR(36) NULL COMMENT '发起本次 A2A 调用的主会话 ID（仅 trigger=a2a 时有值，无 FK）' AFTER `trigger`,
    ADD COLUMN parent_agent_id   VARCHAR(36) NULL COMMENT '发起本次 A2A 调用的主 Agent ID（仅 trigger=a2a 时有值，无 FK）' AFTER parent_session_id,
    ADD KEY idx_sessions_parent (parent_session_id);

ALTER TABLE background_tasks
    ADD COLUMN meta JSON NULL COMMENT '后台任务运行期结构化元数据（JSON 对象）；a2a_call_agent 存目标 Agent 与子会话跳转信息，结构见下方 Schema' AFTER args;
```

`background_tasks.meta` JSON Schema（`tool_name = 'a2a_call_agent'` 时写入，非 A2A 工具为 `NULL`）：

```json
{
  "type": "object",
  "required": ["target_agent_id", "target_agent_name", "context_id", "task_id"],
  "properties": {
    "target_agent_id":   { "type": "string", "description": "被调用的站内目标 Agent ID" },
    "target_agent_name": { "type": "string", "description": "目标 Agent 名称快照（防目标改名或删除后卡片空白）" },
    "context_id":        { "type": "string", "description": "A2A 首帧 SSE 返回的 contextId，对应子 Agent 的 session_id（卡片跳转主键）" },
    "task_id":           { "type": "string", "description": "A2A 首帧 SSE 返回的 taskId，对应子 Agent 的 run_id（用于 tasks/get 与 tasks/cancel）" }
  },
  "additionalProperties": false
}
```

### 4.2 A2A 字段与站内映射

| A2A 概念 / 字段 | 站内映射 | 说明 |
|---|---|---|
| `AgentCard.skills[]` | `agent_skills` 绑定的已发布 Skills | 含 `id`/`name`/`description` |
| `params.message.parts` | 子 Agent prompt 文本 | 提取 `TextPart` 拼接 |
| `params.message.contextId` | 子 `ChatSession.id` | 缺省新建 `trigger='a2a'` 会话；传入则校验归属后复用 |
| `params.message.metadata` | `call_depth` / `parent_session_id` / `parent_agent_id` | 超 `a2a_max_depth`(默认 3) 直接拒绝防死循环 |
| `Task.id` / `Task.contextId` | 子 `Run.id` / 子 `ChatSession.id` | 第 1 帧 SSE 即返回，供前端卡片跳转与 `tasks/get`、`tasks/cancel` |
| `Task.status.state` | `Run.status` | `running→working`、`completed→completed`、`failed→failed`、`cancelled/interrupted→canceled` |

### 4.3 `a2a_call_agent` 工具与前端契约

- **注册条件**：仅 `session.mode == "sandbox"` 且当前 Agent 配置了非空 `orchestration_targets` 时，在 `build_registry` 注入 `a2a_call_agent`（`execution_mode="parallel"`，`backgroundable=True`），并在系统提示词中附带可编排目标清单（ID、名称、简介/技能概览）。
- **工具参数**：`{ target_agent_id: string, task: string, context_id?: string }`；仅允许调用当前 Agent 配置白名单内的 `target_agent_id`。
- **工具结果 JSON**：`{ status, target_agent_id, target_agent_name, context_id, task_id, summary, output }`；运行中首帧通过 `ToolMetaEvent` + `background_tasks.meta` 同步 `{ target_agent_id, target_agent_name, context_id, task_id }`。
- **取消联动**：用户在后台任务栏点终止 `a2a_call_agent` 时，工具捕获 `CancelledError` 并向目标 A2A 端点发送 `tasks/cancel`，同步停止子 run。
- **会话 API 扩展**：`GET /api/v1/sessions` 与详情返回 `trigger`、`parent_session_id`、`parent_agent_id`、`parent_agent_name`、`parent_session_title`、`parent_session_exists`（供前端渲染 `Session 来源标签` 及删除兜底态）。

## 5. 建议文件树

```text
backend/
├── pyproject.toml                         # 新增依赖 a2a-sdk
└── server/
    ├── settings.py                        # 新增 a2a_base_url / a2a_max_depth
    ├── auth/jwt.py                        # 支持短时效 typ="a2a" Bearer token 签发/校验
    ├── db/
    │   ├── models.py                      # 新增 AgentOrchestration；扩 ChatSession / BackgroundTask
    │   ├── agents.py                      # orchestrations 读写 + delete_agent 双向清理
    │   ├── sessions.py                    # 创建/查询带 trigger & parent_* 字段与来源解析
    │   └── tasks.py                       # create_task / update_task_meta 支持 meta
    ├── a2a/                               # [新增] A2A 领域包
    │   ├── __init__.py
    │   ├── card.py                        # Agent + Skills → a2a-sdk AgentCard
    │   ├── protocol.py                    # JSON-RPC(send/stream/get/cancel) ↔ RunManager
    │   ├── client.py                      # a2a-sdk SSE Client 封装（首帧回调 + 取消）
    │   └── tool.py                        # make_a2a_call_agent_tool + prompt 清单渲染
    ├── agent/
    │   ├── events.py                      # 新增 ToolMetaEvent 实时推首帧 contextId
    │   ├── runner.py & run_start.py       # start_run 支持 trigger/parent_* 与 call_depth 透传
    │   └── tasks.py                       # adopt / update_meta 持久化并推 task_updated
    ├── tools/
    │   ├── dispatcher.py                  # ExecutionContext 传 on_tool_meta / call_depth / auth
    │   └── builtin.py                     # Sandbox 且有编排目标时注册 a2a_call_agent
    ├── api/
    │   ├── app.py & deps.py               # 挂载 a2a router + get_a2a_user 鉴权
    │   ├── schemas/agents.py & sessions.py # AgentOut.orchestration_targets / Session 来源字段
    │   └── routes/
    │       ├── agents.py                  # 保存/校验 orchestration_targets（禁自选、查存在）
    │       └── a2a.py                     # [新增] /.well-known/agent-card.json & POST /a2a/agents/{id}
    └── tests/
        ├── test_a2a_endpoints.py          # [新增] Card / send / stream / get / cancel / 鉴权 / 深度限制
        └── test_a2a_orchestrate.py        # [新增] a2a_call_agent 仅Sandbox注入 / 首帧meta / 后台唤醒 / 取消联动
frontend/
├── designs/agent-website.pen              # [已更新] Sandbox配置、A2A卡片、来源标签、双向会话与状态规范
└── src/
    ├── lib/types.ts & api.ts & chat-state.ts # Agent/Session/Task 新字段与工具 meta 合并
    └── features/
        ├── agents/AgentFormPage.tsx       # Sandbox 区块新增 Agent Orchestrator 配置
        └── chat/
            ├── A2ATaskCard.tsx            # [新增] 专属 A2A 编排卡片（五态 + 查看对话跳转）
            ├── SessionOriginTag.tsx       # [新增] 顶栏可点击来源标签（含原会话已删除兜底）
            ├── ToolCallCard.tsx           # a2a_call_agent 分流渲染 A2ATaskCard
            ├── BackgroundTasksBar.tsx     # a2a_call_agent 行增加「查看对话 ↗」入口
            ├── ConversationListItem.tsx   # A2A 子会话轻徽标
            └── ChatPage.tsx & useSessionManager.ts # 顶栏挂载来源标签、处理 tool_meta/task_updated 与双向跳转
```

## 6. 验收标准与风险点

### 验收标准

1. **配置**：Agent 创建/编辑页 `Sandbox 配置` 区块可增删站内目标 Agent（自动排除自身，保存带 `expected_revision` CAS），删除目标 Agent 时自动清理引用。
2. **A2A 端点**：`GET /a2a/agents/{id}/.well-known/agent-card.json` 返回合法 `AgentCard`（含绑定 skills）；`POST /a2a/agents/{id}` 完整通过 `message/send`、`message/stream`（首帧含 `contextId`）、`tasks/get`、`tasks/cancel`。
3. **模式隔离**：`sandbox` 会话且已配目标时注入 `a2a_call_agent`；`local` 会话或未配目标时不注入。
4. **后台与取消**：长耗时 `a2a_call_agent` 自动转 `BackgroundTask`，首帧到达即激活卡片跳转，完成后自动唤醒主 Agent；手动终止同步取消子 run。
5. **双向跳转与归属**：主会话点 A2A 卡片跳子会话；子会话出现在左侧对应 Agent 分组且带 `A2A` 徽标；子会话顶栏来源标签点击跳回主会话，主会话已删除时置灰提示不报错。
6. **测试**：后端核心路径均附带带意图注释的 pytest 用例，生产代码无 SQLite/测试替身耦合。

### 风险点与应对

| 风险 | 应对 |
|---|---|
| 循环编排（A→B→A 无限嵌套） | 配置禁自选 + `metadata.call_depth` 透传，超 `a2a_max_depth`(默认 3) 直接返回明确错误 |
| 单机环回自调死锁（同 worker 连接池耗尽） | `a2a_call_agent` 为纯 `async` I/O，A2A SSE 路由进流前释放 DB 连接，不占 worker 线程与连接池 |
| 多实例下 `a2a_base_url` 路由与跨实例取消 | `a2a_base_url` 指向集群内网 LB/本服务地址；`tasks/cancel` 经 `RunManager` Redis 属主路由，不依赖打到同一实例 |
| 子会话正在运行中被用户手动续聊冲突 | 复用既有 `RunManager` 会话锁与 409 冲突保护，前端按 `runStatus` 禁用或提示等待 |
| `a2a-sdk` 版本与 Python 3.14 兼容性 | 实现前先 `uv add a2a-sdk` 验证安装与 Pydantic v2 类型导入，必要时锁定兼容版本 |
