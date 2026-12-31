# 系统架构总览

> 现状说明（as-is），以代码为准。全仓架构文档固定收口为 **3 个文件**，以控制维护成本与心智负担：
>
> - **[README.md](README.md)**（本文）：系统全景、包分层与装配、数据模型（MySQL / Redis / S3）、认证与配置、**变更维护映射**。
> - **[runtime.md](runtime.md)**：对话运行时（`RunManager` / `agent_loop` / 上下文压缩 / Hook）、工具分发与 `codemode` / `FileGuard`、异步编排（后台任务 / SubAgent / A2A）、多实例协同与前端双通道 SSE。
> - **[workspace-and-assets.md](workspace-and-assets.md)**：双工作区模式（Sandbox / Local）、`SandboxManager` 生命周期与挂载部署、Skills 中央库与运行前同步、`AGENTS.md` 双向同步。
>
> 硬性并发/工程约束见 [docs/llmwiki/README.md](../llmwiki/README.md)；部署与运维命令见 [backend/DEPLOYMENT.md](../../backend/DEPLOYMENT.md)。

## 1. 系统全景架构

```mermaid
flowchart TB
    subgraph fe["前端 SPA (frontend/src · React + Vite)"]
        APP["App 壳 · History 路由<br/>常驻三 Tab：Chat / Agents / Skills"]
        USM["useSessionManager + chat-state<br/>草稿绑定 · 双通道 SSE · 状态纯函数"]
        PAGES["AgentsPage / SkillsPage / SubAgentPanel"]
        APP --> USM
        APP --> PAGES
    end

    subgraph be["后端服务集群 (backend/server · FastAPI + Uvicorn · 可水平多实例)"]
        API["api/routes/* 协议层<br/>REST / SSE / A2A JSON-RPC / 探针"]
        AUTH["auth/*<br/>JWT (HS256) + Redis 白名单 + typ=a2a"]
        RM["RunManager (agent/runner.py)<br/>启动租约 · loop · 压缩 · Stream · 取消"]
        BTM["BackgroundTaskManager (agent/tasks.py)<br/>原地转后台 · SubAgent · 会话事件 · 唤醒"]
        LIVE["InstanceLiveness (liveness.py)<br/>心跳 · NX 锁 Reaper · 漏唤醒补偿"]
        TOOLS["tools/* + a2a/*<br/>ToolDispatcher · FileGuard · codemode · A2A"]
        WS["Workspace 抽象<br/>SandboxManager + SandboxWorkspace | LocalWorkspace"]
        ASSETS["skills/* + agent/agents_md.py<br/>库发布 · Run 前同步 · AGENTS.md 双向同步"]
        LLM["llm/openai_client.py<br/>多 Provider / 多模型连接池"]
        DB["db/* Store + session_lock<br/>唯一碰 SQL 的存取层"]

        API --> AUTH
        API --> RM
        API --> BTM
        API --> ASSETS
        API --> DB
        RM --> BTM
        RM --> TOOLS
        RM --> WS
        RM --> ASSETS
        RM --> LLM
        RM --> DB
        BTM --> RM
        BTM --> DB
        LIVE --> RM
        LIVE --> DB
        TOOLS --> WS
        TOOLS --> BTM
        ASSETS --> WS
        ASSETS --> DB
    end

    subgraph infra["共享持久层与外部服务"]
        MYSQL[("MySQL<br/>16 张业务表 · 唯一权威状态")]
        REDIS[("Redis<br/>JWT 白名单 · 租约/写锁 · Stream · Pub/Sub · 心跳")]
        S3[("S3 兼容对象存储<br/>Skills 产物/草稿 · AGENTS.md<br/>只追加、不原地覆盖")]
        OSB["OpenSandbox Server<br/>Session 隔离容器 + Volume 挂载"]
        MODELS["OpenAI 兼容 LLM 网关<br/>多 Provider / 多模型"]
        WEB["Tavily API / 公开 HTTP(S)"]
    end

    USM -->|"HTTP REST / Run SSE / Session SSE"| API
    PAGES -->|"HTTP REST"| API
    AUTH --> REDIS
    DB --> MYSQL
    RM --> REDIS
    BTM --> REDIS
    LIVE --> REDIS
    TOOLS --> REDIS
    ASSETS --> S3
    WS --> OSB
    LLM --> MODELS
    TOOLS --> WEB
```

核心设计原则：

- **按概念分包，不设 `services/` 空壳**：单向依赖 `api → 领域包(agent / tools / skills / a2a / sandbox / local / auth / llm) → db`，协议层不写业务规则与 SQL。
- **执行与连接解耦**：Run 与后台工具都在后台 `asyncio.Task` 执行；HTTP/SSE 只是可断开、可重连的观察者，推流前立即归还 DB 连接。
- **多实例无单机真相**：进程内字典只存本机句柄或有界缓存；权威状态在 MySQL，跨实例事件流、取消、租约、文件写锁与实例心跳全部经共享 Redis 协调。
- **安全与凭据边界**：LLM API Key、S3 AK/SK、OpenSandbox API Key、Tavily API Key 仅留后端，不注入沙箱也不暴露给前端。

## 2. 模块分层与装配

### 2.1 后端装配（`server/api/app.py:create_app`）

`create_app` 将以下进程内单例挂在 `app.state`，由 `lifespan` 管理启动与**逆序优雅停机**（先停 Reaper → 依次收尾 `RunManager` 和 `BackgroundTaskManager`（各限时 12s）→ 撤心跳 → 刷盘关闭 `telemetry` → 关 storage / llm / redis / engine，各限时 2s）：

| `app.state` 组件 | 位置 | 职责 |
|---|---|---|
| `settings` | `server/settings.py` | 解析 `config.toml`（支持 `${VAR}` / `${VAR:-default}` 插值与 `.env`） |
| `session_factory` | `server/db/base.py` | SQLAlchemy 异步会话工厂（MySQL 有界连接池） |
| `redis` | `redis.asyncio` | 全实例共享 Redis 客户端 |
| `sessions` | `server/auth/sessions.py` | `RedisSessionStore`，登录 JWT 白名单 |
| `llm` | `server/llm/openai_client.py` | `OpenAIClient`，按 provider 复用 `AsyncOpenAI` 连接池，`for_model()` 绑定具体模型。倒序选取内联窗口，单图直接投影、多图并发；流结束或提前关闭时释放 SDK 响应 |
| `storage` | `server/storage/s3.py` | S3 SigV4 对象存储（未配置时为 `None`，Skills/AGENTS.md/图片附件显式返回 503） |
| `attachment_store` | `server/attachments/store.py` | S3 不可变图片附件；每实例同时最多 4 个上传。原字节和模型投影各有独立 LRU（各最多 64 项、32 MiB 数据），同键投影串行复用，不缓存权限判断。未配 S3 时为 `None` |
| `hook_registry` | `server/agent/hooks.py` | 进程内串行 Hook 分发器（`before_session_start`、`run_done`） |
| `liveness` | `server/liveness.py` | `InstanceLiveness`，心跳刷新 + Reaper 僵尸回收 + SubAgent 漏唤醒补偿 |
| `task_manager` | `server/agent/tasks.py` | `BackgroundTaskManager`，后台任务与 SubAgent 生命周期及会话级 SSE |
| `run_manager` | `server/agent/runner.py` | `RunManager`，内部持有 `SandboxManager`、`RunStream`、`RunControl` |

### 2.2 路由与入口清单

| 路由模块 | 前缀 / 端点 | 职责 |
|---|---|---|
| `api/routes/health.py` | `GET /healthz`, `GET /readyz` | 无需鉴权；`/readyz` 在 1s 预算内检查 DB `SELECT 1` + Redis `PING` |
| `api/routes/auth.py` | `/api/v1/auth/{register,login,logout,me}` | 用户注册/登录/登出/验真 |
| `api/routes/models.py` | `GET /api/v1/models` | 暴露安全模型元信息（id / provider / context_window / input_modalities / is_default / vision_model） |
| `api/routes/attachments.py` | `POST /api/v1/attachments/images`, `GET /api/v1/attachments/{id}` | 图片附件上传（Pillow 规范化 + S3，未配 S3 返 503）与按属主鉴权预览 |
| `api/routes/agents.py` | `/api/v1/agents` CRUD | Agent 配置、`AGENTS.md`、Skills 版本绑定、Local 目录、A2A 编排目标（带 `expected_revision` CAS） |
| `api/routes/sessions.py` | `POST /api/v1/agents/{id}/runs`, `/api/v1/sessions/*`, `/api/v1/runs/{id}/{events,cancel}` | 发起 Run（返回 SSE + `X-Session-Id`/`X-Run-Id`）、列表/详情、Run SSE、Session SSE、取消、删会话 |
| `api/routes/tasks.py` | `POST /api/v1/tasks/{id}/cancel`, `GET /api/v1/tasks/{id}/subagent` | 单独取消后台任务、只读查询 SubAgent 多轮详情 |
| `api/routes/skills.py` | `/api/v1/skills/*` | ZIP 导入、版本/文件查看、草稿编辑（`revision` CAS）、发布 |
| `api/routes/local.py` | `GET /api/v1/local/directories` | Local 模式目录浏览（受 `server.enable_local_mode` 开关门控） |
| `api/routes/a2a.py` | `GET /a2a/agents/{id}/.well-known/agent-card.json`, `POST /a2a/agents/{id}` | A2A AgentCard 发现与 JSON-RPC 2.0（`message/stream`、`message/send`、`tasks/get`、`tasks/cancel`） |

### 2.3 配置结构（`backend/config.toml`）

所有运行配置统一由 `backend/config.toml`（或 `AGENT_CONFIG_PATH`）驱动，敏感凭据通过 `.env` / 环境变量以 `${VAR}` 注入：

- `[server]`：`host`、`port`、`enable_local_mode`（默认 `false`）、`workspace_root`
- `[database]`：`url`、MySQL 连接池参数（`pool_pre_ping` / `pool_recycle` / `pool_size` / `max_overflow`）
- `[redis]`：`url`
- `[auth]`：`jwt_secret`、`token_ttl_secs`（默认 7200）
- `[llm]`：`default_model`、`vision_model`（可选，须指向含 `"image"` 模态的模型）、`[llm.compaction_defaults]`、`[llm.providers.<id>]`、`[llm.models."<id>"]`（声明 `context_window` 即开启该模型压缩，`input_modalities` 缺省 `["text"]`，`supports_tools` 缺省 `true`——设为 `false` 时不暴露于主对话模型列表，仅可作 `vision_model` 等辅助模型）
- `[sandbox]`：`local_simulation`（默认 `false`）、`domain`、`api_key`、`image`、`host_root`、`workspace_root`、`idle_timeout_seconds`、`handle_cache_size`、`handle_idle_seconds`
- `[s3]`：`endpoint_url`、`region`、`bucket`、`prefix`、`access_key`、`secret_key`
- `[a2a]`：`base_url`、`max_depth`（默认 3）
- `[tools.tavily]`：`api_key`（非空自动注册 `web_search` 与 `web_extract`）
- `[telemetry]`（可选，默认关闭）：`enabled`、`otlp_endpoint`、`api_key`、`workspace`、`project_name`、`environment`、`service_name`、`service_namespace`、`service_version`、`attribute_mode`（`"opik"` / `"otel"`）、`capture_content`、`max_attr_chars`、`export_batch_size`、`a2a_trust_incoming_trace`；由 `server/telemetry.py` 单点收口 OTel OTLP/HTTP 导出（兼容 Opik）

### 2.4 离线评测（独立 pytest 进程）

[backend/evals](../../backend/evals/README.md) 在 pytest 收集题目前加载 `backend/evals/.env`（[模板](../../backend/evals/.env.example)），已有环境变量优先，不读取后端 `.env` 或 `config.toml`。评测显式注入独立 Settings、临时 SQLite、FakeRedis 和内存 Span 收集器，复用 `create_app` 与 `RunManager`。业务 YAML 和 GAIA 使用临时 OpenSandbox；τ³ 只注册领域工具，经 stdio 与 Python 3.13 官方环境交互。题库与评分留在本地，只有 `--report-opik` 才同步轻量索引、导出脱敏 Span，并按 `app.run_id` 将实验项关联到已有 Trace。生产 `server` 不依赖评测 SDK。

## 3. 数据模型与存储分工

### 3.1 MySQL 16 张表（`server/db/models.py`）

```mermaid
erDiagram
    users ||--o{ sessions : "owns (user_id)"
    users ||--o{ attachments : "uploads (user_id)"
    agents ||--o{ sessions : "runs as (agent_id)"
    agents ||--o{ agent_skills : "pins version"
    agents ||--o{ agent_local_dirs : "allows dirs"
    agents ||--o{ agent_orchestrations : "delegates to"
    skills ||--o{ skill_versions : "immutable releases"
    skills ||--o| skill_drafts : "at most 1 draft (revision CAS)"
    skill_versions ||--o{ agent_skills : "FK (skill_id, version_id)"
    sessions ||--o{ runs : "serial seq"
    sessions ||--o{ messages : "global seq + attachments JSON"
    sessions ||--o{ attachments : "binds session_id (CAS)"
    sessions ||--o{ compactions : "boundary_seq"
    sessions ||--o{ background_tasks : "async tools / sub_agent"
    sessions ||--o| sandbox_bindings : "1:1 handle"
    sessions ||--o| session_skill_states : "1:1 manifest mirror"
    sessions ||--o{ sessions : "parent_session_id (a2a / subagent)"
```

关键存储约定：

- **父行锁写顺序**（`db/session_lock.py`）：写 `runs` / `messages` / `background_tasks` / 删会话前一律先 `SELECT ... FOR UPDATE` 锁 `sessions` 主键行；改 Agent / Skill 及其侧表前先锁 `agents` / `skills` 主键行；SubAgent 追问与删会话固定按 **父会话 → 子会话** 顺序加锁防死锁。
- **终局原子 CAS**：`finish_run`、`finish_task` 均用 `UPDATE ... WHERE id = ? AND status = 'running'` 检查 `rowcount == 1`（第一终局者胜）；业务时间统一使用 DB `func.now()`。
- **会话三种 `trigger`**：`user`（用户主对话）、`a2a`（A2A 被编排子会话，列表可见且与父会话双向跳转）、`subagent`（隐藏子会话，列表与 `/sessions/{id}` 均不可直接访问，仅通过 `/tasks/{id}/subagent` 只读查看）。
- **模型选择持久化**：会话当前模型存在 `sessions.meta["model"]`；SubAgent 的工具/Skill 白名单存在子会话 `sessions.meta["tools" / "skills"]`。
- **会话摘要**：`list_sessions` 利用 `(session_id, seq)` 取各会话最后一个 Run，另批量统计运行中任务数；详情仍返回完整历史。`sandbox_bindings` 与 `session_skill_states` 在工作区准备成功、复核租约后随建 Run 的事务提交。
- **启动建表与迁移**：`uv run server --init-only` 持 MySQL `GET_LOCK` 串行执行 `create_all` 与 `seed_default`；生产 Web 进程直接跑 `uvicorn server.api.app:create_app --factory`，代码中禁止运行时 `ALTER TABLE`。

### 3.2 Redis 键与频道空间

| Key / Channel | 类型 | TTL / 机制 | 用途与位置 |
|---|---|---|---|
| `jwt:session:{jti}` | String | `token_ttl_secs` | 登录态白名单，登出即删（`auth/sessions.py`） |
| `instance:alive:{instance_id}` | String | 30s（10s 续期） | 实例存活心跳（`liveness.py`） |
| `reaper:lock` | String | `SET NX EX 25` | 集群 Reaper 30s 单主巡检锁（`liveness.py`） |
| `lock:session:{session_id}` | Lock | 30s（10s 续期） | 覆盖启动准备/删会话长临界区，不覆盖模型运行期（`agent/run_lease.py`） |
| `lock:file:{sha256(key)}` | Lock | 15s（5s 续期） | 共享工作区文件写互斥锁，fail-closed（`tools/file_versions.py`） |
| `run:events:{run_id}` | Stream | 3600s | 跨实例 Run 事件缓冲与 `after_seq` 重放，ID 为 `{seq}-0`；`seq` 对应发布的事件，不对应模型分片数（`agent/run_stream.py`） |
| `run:cancel:{instance_id}` | Pub/Sub | 实时指令 | 跨实例通知 Run 属主执行取消（`agent/run_control.py`） |
| `session:events:{session_id}` | Pub/Sub | 实时通知 | 会话级后台任务状态变更与 `wakeup_run_started`（`agent/tasks.py`） |
| `task:cancel:{instance_id}` | Pub/Sub | 实时指令 | 跨实例通知后台任务属主停止（`agent/tasks.py`） |
| `task:stopped:{instance_id}:{task_id}` | String | 15s | 已被 Reaper 标 `interrupted` 但属主恢复在线时的停机确认回执（`agent/tasks.py`） |

### 3.3 对象存储键空间（S3，前缀默认 `agent/`）

| 路径模板 | 写策略 | 用途 |
|---|---|---|
| `skills/{skill_id}/versions/{version_id}/artifact.tar.gz` | 规范化不可变 tar.gz，`put_verified` | 已发布 Skill 版本产物（`skills/library.py`） |
| `skills/{skill_id}/drafts/{snapshot_uuid}/files/{rel_path}` | 每次保存换新前缀，DB `revision` CAS 切指针 | Skill 草稿文件快照（`skills/library.py`） |
| `agents/{agent_id}/{sha256}/AGENTS.md` | 内容哈希寻址，DB `agents_md_hash` CAS 切指针 | Agent 的 `AGENTS.md` 真源（`agent/agents_md.py`） |
| `attachments/{attachment_id}.{ext}` | 不可变对象，建 Run 时 `attachments.session_id` 原子 CAS 绑定 | 用户粘图与 `view_image` 提取的静态图/GIF 关键帧（`attachments/store.py`） |

所有共享对象**只追加、不原地覆盖、不在线物理删除旧对象**，防止并发读者 404；旧对象按离线延迟 GC 回收。

## 4. 认证与安全边界

- **常规 API 鉴权**（`api/deps.py:get_current_user`）：`Bearer JWT` 验签与过期校验 → 查 Redis `jwt:session:{jti}`（Redis 不可用 fail-closed 返回 503）→ 查库载入用户并立即归还 DB 连接。
- **A2A 端点鉴权**（`api/deps.py:get_a2a_user`）：除兼容登录 JWT 外，接受站内编排签发的短时效 `typ="a2a"` JWT（`auth/jwt.py:issue_a2a_token`，600s 有效期，免查 Redis 登录白名单，但仍验签、验 `exp` 与 `sub` 用户存在）。
- **网络与文件安全**：`web_extract` 与 `view_image` 在连接前解析 DNS 拦截私网/环回/多播 IP 并对每次重定向及屏蔽规则复验（HTML 媒体探测限 1MB）；`SandboxWorkspace` 严格路径围栏 `/workspace`；`LocalWorkspace` 受 `server.enable_local_mode` 与 Agent 白名单目录双门控。

## 5. 架构文档维护约定

**每次代码改动若改变了系统边界、状态流转、数据结构、Redis/S3 契约或关键配置，必须在同一变更内同步更新对应文档**（纯内部重构或细节修 bug 无需改动文档）：

| 变更涉及的代码目录 / 主题 | 同步更新的文档与章节 |
|---|---|
| `api/app.py`, `settings.py`, `config.example.toml`, `telemetry.py`, `db/models.py`, `auth/`, `llm/`, 新增路由或 Redis/S3 键 | **[README.md](README.md)** §1–§4 |
| `agent/runner.py`, `run_start.py`, `run_context.py`, `loop.py`, `compaction.py`, `hooks.py`, `events.py` | **[runtime.md](runtime.md)** §1–§2 |
| `tools/*`, `tools/codemode/*`, `tools/file_versions.py` | **[runtime.md](runtime.md)** §3 |
| `agent/tasks.py`, `agent/subagent.py`, `tools/sub_agent.py`, `a2a/*`, `api/routes/{tasks,a2a}.py` | **[runtime.md](runtime.md)** §4 |
| `agent/run_{lease,stream,control}.py`, `liveness.py`, `db/session_lock.py` | **[runtime.md](runtime.md)** §5 |
| `frontend/src/App.tsx`, `lib/{routes,chat-state,api}.ts`, `features/chat/*` | **[runtime.md](runtime.md)** §6 |
| `sandbox/*`, `local/*`, `api/routes/local.py`, `db/sandboxes.py` | **[workspace-and-assets.md](workspace-and-assets.md)** §1–§2 |
| `skills/*`, `storage/*`, `api/routes/skills.py`, `db/skills.py` | **[workspace-and-assets.md](workspace-and-assets.md)** §3 |
| `agent/agents_md.py`, `api/routes/agents.py` | **[workspace-and-assets.md](workspace-and-assets.md)** §4 |
