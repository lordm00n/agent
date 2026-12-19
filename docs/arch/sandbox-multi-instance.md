# OpenSandbox：工作区持久化与本地模拟

Agent 默认通过 SDK 连接真实 OpenSandbox。本机启动两个服务、分开部署、扩容 Agent 使用相同的配置方式。**不再使用 `MULTI_INSTANCE`，Agent 无需挂载沙箱磁盘。**

## 真实沙箱（Docker 运行时）

1. 在 OpenSandbox 服务端的 `~/.sandbox.toml`（或 `SANDBOX_CONFIG_PATH` 指定的文件）配置允许挂载的根目录。以下为已有 Docker 配置的存储部分：

```toml
[storage]
allowed_host_paths = ["/data/opensandbox"]
```

2. 在 Agent 的 `backend/.env` 配置服务地址、与服务端匹配的密钥和同一个根路径。假设两个服务在同一台机器：

```dotenv
OPEN_SANDBOX_DOMAIN=localhost:8080
OPEN_SANDBOX_API_KEY=<与服务端一致>
SANDBOX_HOST_ROOT=/data/opensandbox
```

`SANDBOX_HOST_ROOT` 默认 `/data/opensandbox`，是 **OpenSandbox 主机上的路径**，不在 Agent 侧检查或创建。macOS 可将两处路径都改成 `/Users/yourname/.opensandbox-data`，确保 Docker Desktop 允许共享该目录。使用绝对路径，不用 `~`。分机部署时改用 Agent 能访问的服务地址和沙箱端点。

3. 启动 OpenSandbox，再启动 Agent。未配置 `OPEN_SANDBOX_DOMAIN` 或挂载路径格式不合法时 Agent 启动失败。连接、目录权限或白名单错误会在准备工作区时返回 503，不回退到本机执行。检查 OpenSandbox 服务日志、`storage.allowed_host_paths` 以及 Docker 对目录的访问权限后重试。

## 数据落在哪里

Agent 在创建请求中传 `host.path=SANDBOX_HOST_ROOT`、`subPath=sessions/<session_id>`、`mountPath=/workspace`（可用 `SANDBOX_WORKSPACE_ROOT` 覆盖）。OpenSandbox 创建并绑定的只有会话子目录。不要用 `docker.sandbox_binds` 把整个根挂给每个沙箱。仅允许受信任的服务管理根及 `sessions/`，不要让不同会话目录通过软链接指向同一位置。

- 使用支持 Host + `subPath` 的 OpenSandbox Server（Docker 运行时 1.3.0 已验证挂载逻辑）。服务进程与 Docker Daemon 必须看到同一路径下的同一份数据；若服务本身运行在容器里，需将存储根按相同绝对路径挂入服务容器。
- 单台 OpenSandbox 主机可直接用本地磁盘。沙箱销毁不会删除目录；新容器按同一会话路径重挂，其他会话看不到该子目录。原有真实沙箱绑定仍记录完整路径 `<root>/sessions/<session_id>`，根和挂载点不变时无需迁移或改表。
- 多台执行节点间需要复用工作区时，在 **OpenSandbox / Docker 节点**将同一存储（如 NFS）挂到同一路径。无需在 Agent 安装存储 SDK。部署平台应确保挂载就绪并在丢失时停止调度，避免自动建目录误写入本地磁盘。

迁移时先停止接收请求，排空运行和后台任务，停止旧后端和旧沙箱，再同步原 `sessions/` 数据、验证新卷并切流量。挂载源或沙箱内目标路径变更时，续聊和唤醒会新建挂载，不重连旧实例。**原路径换卷时必须先停止并回收旧沙箱**：仅凭数据库中的路径无法区分新旧卷，旧沙箱可能仍挂着旧卷。

## 两个独立的开发开关（默认均为 false）

- `SANDBOX_LOCAL_SIMULATION=true`：即使配置了域名也不连接 OpenSandbox。模拟工作区仍在 Agent 的 `WORKSPACE_ROOT/.sandbox-sessions/<session_id>`，命令直接在宿主机执行，无容器隔离。仅限可信开发环境；原来依赖缺省域名自动模拟的开发者需显式打开。真实和模拟工作区不自动迁移文件。
- `ENABLE_LOCAL_MODE=true`：允许用户浏览和选择 Agent 主机上的项目目录，访问范围可能超出项目本身。它不会启用模拟或免除真实沙箱的域名要求。
- 禁用后，登录用户浏览 `/api/v1/local/*`、新增或修改非空本地目录配置返回 403。允许原样保存其他 Agent 字段或清空目录列表。新建或续聊 Local 会话返回 400，需新建沙箱会话或联系管理员；旧历史仍可查看、删除。后台唤醒同样被拒，记录错误日志，任务结果仍未投递。

## 进程内客户端缓存

`SANDBOX_HANDLE_CACHE_SIZE`（默认 128）和 `SANDBOX_HANDLE_IDLE_SECONDS`（默认 300 秒）均为正整数，按后端进程生效。每次申请工作区清理过期空闲项，超限优先淘汰最久未用的空闲项。全忙时仅移出缓存，实际连接数可能因在途请求、活跃 run 或后台工具暂时高于缓存上限。取消、异常及正常结束均归还借用，最后一位使用者负责关闭已淘汰客户端。

DB 中新的 `provider_sandbox_id` 优先于旧缓存。重连不健康时关闭旧客户端，按同一会话子目录重建。淘汰和停机只 `close()` 本机客户端，不 `kill()` 远端，不删工作区。远端生命周期仍由 OpenSandbox 的 `SANDBOX_IDLE_TIMEOUT_SECONDS` 管理，与本机缓存无关。本项不替代跨实例的会话锁、取消和事件转发，不引入表结构变更。
