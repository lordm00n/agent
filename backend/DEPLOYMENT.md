# 后端部署

以下命令在 `backend/` 下执行。安装锁定依赖 `uv sync --frozen`，准备配置文件 `config.toml`
（以 `config.example.toml` 为模板，容器部署可用 `AGENT_CONFIG_PATH` 指向挂载的 ConfigMap），
并通过环境变量（本地可用 `.env`）注入 `OPENAI_API_KEY`、`DATABASE_URL`、`JWT_SECRET` 和
`REDIS_URL` 等凭据。各副本共用 MySQL、Redis 和 JWT 密钥；凭据不要放进镜像或 ConfigMap。

## 初始化和监听

本地 `uv run server` 会先初始化再监听 `127.0.0.1:8000`。可在 `config.toml` 的 `[server]`
中设置 `host`、`port`（1–65535）；容器需要对 Pod 网络监听时显式设为 `0.0.0.0`，
只允许受信任的入口访问，尤其不要将本地工作区模式直接暴露到公网。

生产先创建数据库。升级存量库时，发布前由 DBA 按所用版本的迁移说明补齐列和索引
（包括 `runs.trigger` 和 run/task 的属主字段），不要依赖应用迁移。MySQL 初始化账号在目标库需要
`CREATE`（建缺表）、`INDEX`（独立建索引）、`REFERENCES`（外键引用）以及 `SELECT`、`INSERT`
（查询和写入默认 agent），不授予 `ALTER`。Web 账号只需业务读写权限。
**每次发布先跑一次独立 Job，成功后才启动 Web 副本**：

```sh
uv run server --init-only
```

该命令复用初始化和默认 agent 的 seed，失败返回非零。Web 进程直接用工厂，**不会建表或 seed**：

```sh
uv run uvicorn server.api.app:create_app --factory --host 0.0.0.0 --port 8000 \
  --workers 1 --lifespan on --timeout-graceful-shutdown 10
```

直接运行 Uvicorn 时由它的 `--host` / `--port` 控制监听，`config.toml` 中的 `[server]` 不替代这些参数。
每 Pod 一个 worker。若仅部署本项，活跃 run 的续订、取消和后台事件仍依赖进程内状态；
跨实例路由功能上线前维持单实例，不能仅靠探针实现跨副本订阅。

## 连接预算

MySQL 每进程一池，在 `config.toml` 的 `[database]` 中配置：默认 `pool_pre_ping = true`（布尔值），
`pool_recycle = 1800`（正整数秒，建议小于服务端空闲断开时间），`pool_size = 5`
（正整数），`max_overflow = 10`（非负，0 禁用额外连接）。非法值启动报错。SQLite 使用原生池。
滚动更新期间按 **峰值 Pod 数 × worker 数 × (size + overflow)** 估算 MySQL 连接上限，
另为初始化、运维和其他应用留余量。

## 探针、流式响应和停机

- 存活探针 `GET /healthz` 只测 HTTP 进程。LB 和就绪探针用 `GET /readyz`：
  数据库 `SELECT 1` 和 Redis `PING` 共用 1 秒预算。失败、超时或正在停机返回 503；
  不含连接串或异常详情。探针无需登录，建议仅内网可达，`timeoutSeconds: 2`、`periodSeconds: 5`。
  它不校验表结构、模型、沙箱或对象存储。失败时先检查日志 `readiness check failed`、
  连接池余量及依赖可用性，恢复后自动重新探测。
- POST 发起 run 和两种 GET 事件流均禁止缓存和反代缓冲。代理须透传流式响应，
  Nginx 对这些路径设置 `proxy_buffering off; proxy_cache off; proxy_read_timeout 60s;`，
  LB 空闲超时大于 15 秒心跳间隔。鉴权和归属检查的 DB 连接会在推流前归还。
- 先从 LB 摘流再发 SIGTERM。Uvicorn 在应用停机前等待 HTTP 请求，必须限制排空时间，
  否则无限事件流可能挡住收尾。以上命令等待 10 秒后取消剩余请求，随后停巡检、依次收尾
  run 和后台任务（各最多等待 12 秒）、撤心跳并释放自有客户端和连接池（其余各步 2 秒）。
  建议 `terminationGracePeriodSeconds: 60`，另计较长的 `preStop`。超时会请求取消并记录
  `shutdown failed`，后续清理继续；底层驱动或线程未必立即退出，最终由容器期限兜底。
  异常退出后靠心跳过期与 Reaper 回收残留运行记录，客户端需重新连接并核对会话状态。
