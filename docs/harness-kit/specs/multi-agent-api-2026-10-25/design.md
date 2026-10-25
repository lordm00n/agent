# 多 Agent 服务接口设计

- 日期:2026-10-25
- 状态:已批准(对齐于 brainstorm 会话)
- 关联 guardrail:`docs/llmwiki/guardrails/backend-logic-placement.md`(逻辑按包分工,不设 services)、`general-test-required.md`(测试必须带意图注释)

## 1. 目标 / 非目标

### 目标

1. Agent 数据模型:MySQL 中的 `agents` 表,本阶段 agent = name + system_prompt + is_default 标记;结构为后续扩展(skills、per-agent model)预留加列空间。
2. Endpoint 区分 agent:`POST /api/v1/agents/{agent_id}/chat`(UUID)替换现有单一 `POST /api/v1/chat`(旧路径移除,前端未接入,无兼容负担)。
3. Agent 管理接口:完整 CRUD(`POST/GET/PATCH/DELETE /api/v1/agents`)。
4. 默认 agent:应用启动时若无 `is_default=1` 记录则 seed 一条;它只是普通记录,无特殊代码路径;删除被允许,重启后会 seed 回来。
5. 数据库:MySQL + SQLAlchemy 2.x async(asyncmy 驱动);连接配置走现有 `Settings`/`.env` 模式。
6. `api/` 目录重组:入口挪出、routes/schemas 按资源拆分、新增 `db/` 包。

### 非目标

- 用户体系 / 鉴权(暂无用户概念,所有 agent 全局可见)。
- 服务端会话持久化(会话历史仍由客户端持有,`done` 事件回传,服务端无状态)。
- per-agent 的 model / 工具集 / skills 配置(后续加列演进)。
- Alembic 迁移(启动时 `create_all` 建表)。
- 前端改动(仍是 Vite 模板,未接入)。

## 2. 架构

```mermaid
flowchart LR
    subgraph api["server/api (协议层)"]
        routes["routes/agents.py, routes/chat.py"]
        schemas["schemas/agents.py, schemas/chat.py"]
        deps["deps.py (session 注入)"]
        app["app.py (create_app 工厂)"]
    end
    subgraph db["server/db (存取层,唯一碰 SQL)"]
        store["agents.py (store: 模块级 async 函数)"]
        models["models.py (Agent ORM)"]
        base["base.py (engine/session factory/Base)"]
    end
    runtime["server/agent (对话运行时,不动)"]
    infra["server/llm, server/tools (不动)"]
    mysql[("MySQL")]

    app --> routes
    routes --> store
    routes --> runtime
    runtime --> infra
    store --> models
    base --> mysql
```

要点:

- **store 是模块,不是类**:`db/agents.py` 提供模块级 async 函数(`create_agent(session, ...)`,session 逐调用传入)。调用方 `from server.db import agents as store`。
- **单向依赖**:`api → db`(store);`api → agent`(loop)。协议层不写 SQL,不写领域规则。
- 领域规则(services)出现之前的演进路径:未来 `server/agents/service.py` 调用既有 store,routes 调用点从 store 换成 service(加法,非重构)。

## 3. 关键流程

### Chat(带 agent 查询的 SSE 流)

```mermaid
sequenceDiagram
    participant C as Client
    participant A as api/routes/chat.py
    participant S as db/agents.py (store)
    participant L as agent/loop.py

    C->>A: POST /api/v1/agents/{id}/chat {messages}
    A->>S: get_agent(session, id)
    alt agent 不存在
        A--xC: 404 {"detail": "agent not found"}
    else 存在
        A->>L: agent_loop([system_msg + messages], llm, registry)
        loop 每个事件
            L-->>A: TextDelta / ToolStart / ToolEnd / ...
            A-->>C: SSE data: {...}
        end
        L-->>A: DoneEvent(messages)
        A-->>C: SSE data: {"type":"done","messages":[...]}
    end
```

- system_prompt 从库中读出后作为 system 消息插在历史头部;客户端回传的 messages 不含该 system 消息时由服务端每次注入(会话状态仍归客户端)。
- 流内错误仍走现有 `error` SSE 事件,断流兜底语义不变。

### 启动 seed

```mermaid
sequenceDiagram
    participant M as main.py (startup)
    participant S as db/agents.py (store)
    participant DB as MySQL
    M->>DB: create_all(表不存在则建)
    M->>S: seed_default(session)
    alt 无 is_default=1 记录
        S->>DB: INSERT 默认 agent(固定 UUID, name="Default", prompt="")
    else 已存在
        S-->>M: no-op(幂等)
    end
```

## 4. 文件树(c = 新建, m = 修改, d = 删除/挪动)

```
backend/
  pyproject.toml                       m  +sqlalchemy>=2.0, +asyncmy
  .env.example                         m  +DATABASE_URL
  server/
    main.py                            c  uvicorn 入口(自 api/app.py 挪出)
    settings.py                        m  +database_url 字段
    api/
      app.py                           m  纯 create_app 工厂 + 路由注册(移除 main)
      deps.py                          c  db session FastAPI 依赖
      routes/
        agents.py                      c  Agent CRUD 路由
        chat.py                        c  SSE chat 路由(自 routes.py 拆出)
      schemas/
        agents.py                      c  AgentCreate / AgentUpdate / AgentOut
        chat.py                        c  ChatRequest(原样迁入)
    db/
      __init__.py                      c
      base.py                          c  engine / async session factory / Base
      models.py                        c  Agent ORM 模型
      agents.py                        c  store:create/get/list/update/delete/seed_default
    api/routes.py                      d  拆分至 routes/ 后删除
    api/schemas.py                      d  拆分至 schemas/ 后删除
    tests/
      test_api.py                      m  chat 路径改 /agents/{id}/chat, +404 用例
      test_api_agents.py               c  CRUD 路由测试(ASGITransport)
      test_db_agents.py                c  store CRUD + seed 测试
```

## 5. 数据模型

`agents` 表:

| 列 | 类型 | 约束/默认 |
|---|---|---|
| id | CHAR(36) | PK, UUID |
| name | VARCHAR(255) | NOT NULL,允许重名 |
| system_prompt | TEXT | NOT NULL, default '' |
| is_default | BOOLEAN | NOT NULL, default 0 |
| created_at / updated_at | DATETIME | server default / on update |

## 6. API 面

| 方法路径 | 行为 |
|---|---|
| POST /api/v1/agents | 创建 `{name, system_prompt?}` → 201 AgentOut |
| GET /api/v1/agents | 列表 → [AgentOut] |
| GET /api/v1/agents/{id} | 单查,缺失 404 |
| PATCH /api/v1/agents/{id} | 可选字段更新 `{name?, system_prompt?}`,缺失 404 |
| DELETE /api/v1/agents/{id} | 删除,缺失 404;默认 agent 可删(重启 seed 回补) |
| POST /api/v1/agents/{id}/chat | SSE 流,缺失 404 |

错误约定:agent 缺失 → 404 `{"detail": "agent not found"}`;校验失败 → 422(pydantic);chat 流内错误 → SSE `error` 事件(不变)。

## 7. 验收标准

1. 启动空库后 `GET /api/v1/agents` 恰返回 1 条 `is_default=1` 记录;再次启动不产生重复(幂等)。
2. CRUD 全通:创建 → 列表可见 → 单查一致 → PATCH 改 name/prompt 生效 → DELETE 后 404。
3. `POST /api/v1/agents/{id}/chat` 对存在 agent 返回 SSE,事件流与现有 chat 语义一致(text_delta/done 顺序、done 携带完整 messages);system_prompt 注入在历史头部。
4. chat 对不存在 id 返回 404 且不触碰 LLM。
5. 旧 `POST /api/v1/chat` 不再存在(404)。
6. `create_app` 保持 llm/registry/settings 可注入;测试用 SQLite async 内存库驱动 store 与路由测试,不起真实 MySQL/端口。
7. 所有新增测试带意图注释;`backend/server/tests/` 现有测试全部保持绿。

## 8. 风险点

| 风险 | 缓解 |
|---|---|
| 单测用 SQLite 内存库,与 MySQL 方言有差异(BOOLEAN/DATETIME 细节) | store 只用最基础 CRUD,方言差异风险低;用 SQLAlchemy 通用类型映射;若暴露差异,回退为"测试真连本地 MySQL"(已备选) |
| 本地开发必须有 MySQL 实例 | `.env.example` 给出 DATABASE_URL 样例;README 记录本地启动步骤 |
| 默认 agent 可被用户删除 → "默认服务永远可用"仅由启动 seed 保证 | 已对齐为接受该语义(删了重启即回);不做请求路径上的特殊保护 |
| `agent/` 包与未来的 `server/agents/`(领域包)名字相近 | 当前不建 agents 包;真出现时再评估将 `agent/` 更名(如 `chat/`),属命名调整 |
