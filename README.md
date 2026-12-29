# agent

多 Agent 对话与编排平台：支持流式工具调用、上下文压缩、后台任务与 SubAgent、站内 A2A 编排、OpenSandbox 隔离沙箱 / 本机目录（Local）双工作区、Skills 中央库与水平多实例部署。

架构设计见 [docs/arch/README.md](docs/arch/README.md)，后端工程约束见 [docs/llmwiki/README.md](docs/llmwiki/README.md)。

## 1. 组件构成

### 仓库内模块

| 目录 | 技术栈 | 职责 |
|---|---|---|
| `backend/` | Python >= 3.14, FastAPI, Uvicorn, SQLAlchemy async (`asyncmy`), `uv` | REST / SSE / A2A JSON-RPC 服务、`RunManager`、`BackgroundTaskManager`、`InstanceLiveness`、工具与 `codemode`、沙箱与 Skills 管理 |
| `frontend/` | Node >= 20, `pnpm >= 12`, React 19, TypeScript, Vite, Tailwind | 单页应用（对话、Agent 配置、Skills 管理、SubAgent 悬浮面板），双通道 SSE 实时渲染 |
| `docs/` | Markdown + Mermaid | `docs/arch/` 系统架构与维护映射、`docs/llmwiki/` 开发 Guardrails |

### 外部依赖组件

| 组件 | 必需 | 用途 |
|---|---|---|
| **MySQL** | 是 | 唯一权威持久化存储（用户、Agent、会话、Run、消息、压缩检查点、后台任务、沙箱绑定、Skills 元数据） |
| **Redis** | 是 | 登录 JWT 白名单、会话/文件分布式锁、跨实例 Run 事件 Stream、会话/取消 Pub/Sub、实例心跳与 Reaper 锁 |
| **OpenAI 兼容 LLM 网关** | 是 | 对话推理与上下文摘要（支持在 `config.toml` 配置多个 Provider 与模型） |
| **OpenSandbox Server** | 生产必需 | 为每个 Sandbox 会话提供容器隔离工作区（本地可信开发可显式开启 `sandbox.local_simulation = true` 跳过） |
| **S3 兼容对象存储** | 可选 | Skills 中央库产物/草稿与 `AGENTS.md` 存储（未配置时相关接口返回 503） |
| **Tavily API** | 可选 | 配置 `[tools.tavily].api_key` 后自动注册 `web_search` 联网搜索工具 |

---

## 2. 本地启动

### 2.1 前置环境

- Python `>= 3.14` 与 [`uv`](https://docs.astral.sh/uv/)
- Node.js `>= 20` 与 `pnpm >= 12`（前端强制使用 `pnpm`）
- 本机或可连通的 **MySQL** 与 **Redis**

### 2.2 准备数据库

MySQL 需提前创建空库（表与默认 Agent 在首次启动时自动创建）：

```sql
CREATE DATABASE agent CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;
```

### 2.3 配置后端

在 `backend/` 下复制模板并填写配置：

```bash
cd backend
cp config.example.toml config.toml
cp .env.example .env
```

1. **填写 `backend/.env`**（凭据通过 `${VAR}` 注入 `config.toml`）：

```dotenv
DATABASE_URL=mysql+asyncmy://user:password@127.0.0.1:3306/agent
REDIS_URL=redis://127.0.0.1:6379/0
JWT_SECRET=<运行 openssl rand -hex 32 生成>
OPENAI_API_KEY=sk-...
```

2. **选择沙箱方式（编辑 `backend/config.toml` 的 `[sandbox]`）**：
   - **连接真实 OpenSandbox（默认）**：启动 OpenSandbox Server，在 OpenSandbox 端 `~/.sandbox.toml` 配置 `[storage] allowed_host_paths = ["/绝对路径"]`，并在 `backend/config.toml` 中设置匹配的 `domain`、`api_key`、`host_root`（macOS 勿用 `~`，并确保 Docker Desktop 已共享该目录）。
   - **无 OpenSandbox 的本地快速开发**：仅限可信开发环境，将 `backend/config.toml` 中 `[sandbox]` 下的 `local_simulation` 改为 `true`（命令将在本机 `{workspace_root}/.sandbox-sessions/<session_id>` 直接执行，无容器隔离）。
3. **可选能力**：
   - 启用本机项目目录（Local 模式）：`[server]` 下设 `enable_local_mode = true`。
   - 启用 Skills 库与 `AGENTS.md`：在 `[s3]` 配置对象存储端点与桶，在 `.env` 填 `S3_ACCESS_KEY` / `S3_SECRET_KEY`。
   - 启用联网搜索：在 `.env` 填 `TAVILY_API_KEY`。

### 2.4 启动后端与前端

```bash
# 终端 1：启动后端（自动建表 + seed 默认 Agent，默认监听 127.0.0.1:8000）
cd backend
uv sync
uv run server
```

```bash
# 终端 2：启动前端（默认监听 http://localhost:5173，自动代理 /api → 127.0.0.1:8000）
cd frontend
pnpm install
pnpm dev
```

打开浏览器访问 `http://localhost:5173`，注册首个账号即可使用。

### 2.5 运行测试

```bash
# 后端单测（使用内存 SQLite 与 fakeredis，无需本地 MySQL/Redis）
cd backend && uv run pytest

# 前端单测与静态检查
cd frontend && pnpm test && pnpm lint
```

---

## 3. 服务器部署与启动

以下适用于 Linux 服务器、Docker 或 Kubernetes 生产部署；更细的数据库权限、连接预算与排空参数见 [backend/DEPLOYMENT.md](backend/DEPLOYMENT.md)，多节点沙箱存储与迁移细节见 [docs/arch/workspace-and-assets.md](docs/arch/workspace-and-assets.md)。

### 3.1 准备基础设施

1. **MySQL（统一固定时区）**：所有业务时间由数据库 `NOW()` 生成，**所有后端副本的连接必须使用同一固定时区**（新库推荐 UTC `+00:00`），可在 MySQL 服务端统一配置 `time_zone`，或在 `DATABASE_URL` 中显式指定：
   ```text
   mysql+asyncmy://user:password@mysql-host:3306/agent?init_command=SET%20time_zone%3D%27%2B00%3A00%27
   ```
2. **Redis**：所有后端副本共享同一 Redis 实例/集群，作为登录白名单、租约、文件锁、跨实例 SSE Stream 与取消指令总线。
3. **OpenSandbox Server**：
   - 在 OpenSandbox 服务端配置 API Key 与 `[storage] allowed_host_paths = ["/data/opensandbox"]`。
   - Agent 侧配置相同的 `sandbox.host_root`，**Agent 容器无需挂载沙箱磁盘**。
   - 多台 OpenSandbox 执行节点之间需共享工作区时，在 OpenSandbox / Docker 节点将同一共享存储（如 NFS）挂到相同绝对路径。
   - 生产环境保持 `sandbox.local_simulation = false` 与 `server.enable_local_mode = false`。
4. **S3 对象存储（如需 Skills 库 / `AGENTS.md`）**：准备私有桶，凭据仅通过后端环境变量注入。

### 3.2 配置与数据库初始化

1. 准备结构化配置文件 `config.toml`（容器部署可挂载 ConfigMap 并通过 `AGENT_CONFIG_PATH=/etc/agent/config.toml` 指定）。
2. 通过系统环境变量 / Secret 注入凭据（**不要将凭据打进镜像或 ConfigMap**）：`DATABASE_URL`、`REDIS_URL`、`JWT_SECRET`、`OPENAI_API_KEY`（及按需注入 `OPEN_SANDBOX_API_KEY`、`S3_ACCESS_KEY`、`S3_SECRET_KEY`、`TAVILY_API_KEY`）。多副本部署时为每个实例注入不同的 `INSTANCE_ID`（未设时自动按主机名 + 随机后缀生成）。
3. 安装锁定依赖并执行**独立初始化任务**（每次发布先跑一次，成功后才启动 Web 副本；存量表结构升级由 DBA 发布前执行 DDL，应用不在运行时 `ALTER TABLE`）：

```bash
cd backend
uv sync --frozen
uv run server --init-only
```

### 3.3 启动后端服务

生产 Web 进程直接以 Uvicorn `--factory` 启动（不会重复建表或 seed）：

```bash
cd backend
uv run uvicorn server.api.app:create_app --factory \
  --host 0.0.0.0 --port 8000 \
  --workers 1 --lifespan on \
  --timeout-graceful-shutdown 10
```

关键运维要求：
- **单进程单 worker，多实例水平扩容**：每 Pod/容器跑 `--workers 1`，通过增加副本数水平扩展；多实例下活跃 Run 订阅、取消、后台任务事件与僵尸回收均由 Redis + `InstanceLiveness` 自动协同。
- **MySQL 连接池预算**：在 `config.toml` 的 `[database]` 调整 `pool_size`（默认 5）与 `max_overflow`（默认 10），按 `峰值副本数 × (pool_size + max_overflow)` 预留数据库最大连接数。
- **健康探针（无需登录，建议仅内网可达）**：
  - 存活探针：`GET /healthz`
  - 就绪探针：`GET /readyz`（1 秒预算内校验 DB `SELECT 1` + Redis `PING`，停机中立即返回 503）
- **优雅停机**：先从 LB 摘流再发 `SIGTERM`，留足停机宽限（如 K8s `terminationGracePeriodSeconds: 60`），让 Uvicorn 排空连接并由应用按逆序安全收尾本机 Run 与后台任务。

### 3.4 构建前端与配置反向代理（Nginx）

1. 构建前端静态资源（产物在 `frontend/dist/`）：

```bash
cd frontend
pnpm install --frozen-lockfile
pnpm build
```

2. 使用 Nginx 托管 `frontend/dist/`，并将 `/api/`、`/a2a/` 反向代理到后端集群。**必须关闭 SSE 代理缓冲与缓存**，且代理读超时应大于后端 15 秒心跳间隔：

```nginx
server {
    listen 80;
    root /var/www/agent/dist;
    index index.html;

    # SPA History 路由回退
    location / {
        try_files $uri $uri/ /index.html;
    }

    # 后端 REST 与 SSE（Run 事件流 / 会话后台任务流）
    location /api/ {
        proxy_pass http://127.0.0.1:8000;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header Connection "";
        proxy_buffering off;
        proxy_cache off;
        proxy_read_timeout 60s;
    }

    # 如需外部访问站内 A2A 端点（可选）
    location /a2a/ {
        proxy_pass http://127.0.0.1:8000;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header Connection "";
        proxy_buffering off;
        proxy_cache off;
        proxy_read_timeout 60s;
    }
}
```

多副本部署后端时，将 `proxy_pass` 指向后端 `upstream` 或 Service；若开启了站内 A2A 编排，在 `backend/config.toml` 的 `[a2a]` 中将 `base_url` 配置为后端副本间可达的内网入口地址（如 `http://agent-backend.internal:8000`）。
