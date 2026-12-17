# 多实例部署：沙箱与 Local 边界

所有后端实例使用一致的配置。实例数不会自动探测；部署第二个实例前显式设置：

```dotenv
MULTI_INSTANCE=true
OPEN_SANDBOX_DOMAIN=opensandbox.example.internal:8080
SANDBOX_HOST_ROOT=/data/opensandbox
ENABLE_LOCAL_MODE=false
```

按 OpenSandbox 服务端要求另外配置 `OPEN_SANDBOX_API_KEY`、`SANDBOX_IMAGE` 和挂载路径白名单。开关接受 `true/false`、`1/0`、`yes/no`、`on/off`；拼写错误会阻止启动。

## 共享工作区是部署前提

1. 部署者在**所有后端实例和所有实际执行挂载的 OpenSandbox 工作节点**上，把同一份可读写 NFS 或 RWX PVC 挂到相同的绝对路径 `SANDBOX_HOST_ROOT`。不要使用各节点独立的 `hostPath`、容器可写层或 `emptyDir`。为后端和沙箱运行用户配置相容的 UID/GID 和目录权限。只有受信任的部署者和后端可管理根目录及 `sessions/`。
2. 上线前从一个节点写入临时标记，在其余后端和 OpenSandbox 节点核对内容、验证可写并清理。**本机目录可写不能证明跨节点同卷**，同名本地目录也会通过本机探测。用部署平台保证挂载就绪后才启动。
3. 多实例缺域名、缺共享根、路径相对或不可用会启动失败。后端会试建并删除临时目录，不代建共享根。运行时检测到根消失或被替换会拒绝准备工作区；恢复原卷、确认数据一致后重启。后端只在根下建 `sessions/<session_id>`，禁止两级子目录使用符号链接。每个沙箱只挂该会话目录到 `SANDBOX_WORKSPACE_ROOT`（默认 `/workspace`），不挂共享根或 `sessions/`。

迁移时先停止接收请求，排空运行和后台任务，停止旧后端和旧沙箱，再同步原 `sessions/` 数据、验证新卷并切流量。挂载源或沙箱内目标路径变更时，续聊和唤醒会新建挂载，不重连旧实例。**原路径换卷时必须先停止并回收旧沙箱**：仅凭数据库中的路径无法区分新旧卷，旧沙箱可能仍挂着旧卷。

## Local 开关

- 默认 `MULTI_INSTANCE=false`：保留单机开发行为。未配置 OpenSandbox 时在 `WORKSPACE_ROOT/.sandbox-sessions` 模拟，命令直接在宿主机执行，不具备隔离能力。显式 `ENABLE_LOCAL_MODE=false` 也关闭该模拟；缺域名时沙箱请求返回 503。
- `MULTI_INSTANCE=true`：默认禁用 Local，始终要求 OpenSandbox，不会在连接失败时切回本机。仅在受信环境且所有节点项目目录、用户目录、工具和权限一致时，才可显式打开 `ENABLE_LOCAL_MODE=true`。Local 可以访问项目目录以外的宿主机文件，不能当沙箱用。
- 禁用后，登录用户浏览 `/api/v1/local/*`、新增或修改非空本地目录配置返回 403。允许原样保存其他 Agent 字段或清空目录列表。新建或续聊 Local 会话返回 400，需新建沙箱会话或联系管理员；旧历史仍可查看、删除。后台唤醒同样被拒，记录错误日志，任务结果仍未投递。

## 进程内客户端缓存

`SANDBOX_HANDLE_CACHE_SIZE`（默认 128）和 `SANDBOX_HANDLE_IDLE_SECONDS`（默认 300 秒）均为正整数，按后端进程生效。每次申请工作区清理过期空闲项，超限优先淘汰最久未用的空闲项。全忙时仅移出缓存，实际连接数可能因在途请求、活跃 run 或后台工具暂时高于缓存上限。取消、异常及正常结束均归还借用，最后一位使用者负责关闭已淘汰客户端。

DB 中新的 `provider_sandbox_id` 优先于旧缓存。重连不健康时关闭旧客户端，按同一会话子目录重建。淘汰和停机只 `close()` 本机客户端，不 `kill()` 远端，不删工作区。远端生命周期仍由 OpenSandbox 的 `SANDBOX_IDLE_TIMEOUT_SECONDS` 管理，与本机缓存无关。本项不替代跨实例的会话锁、取消和事件转发，不引入表结构变更。
