# agent backend

FastAPI + SSE streaming agent service, one chat endpoint per agent.

## 本地启动

1. 准备 MySQL(库需自建,表启动时自动创建):

    ```sql
    CREATE DATABASE agent;
    ```

2. 配置环境变量(复制 `.env.example` 为 `.env` 并填写):

    ```
    OPENAI_API_KEY=...
    DATABASE_URL=mysql+asyncmy://user:password@localhost:3306/agent
    ```

    默认使用真实 OpenSandbox（包括 `localhost:8080`）。填写 `OPEN_SANDBOX_DOMAIN`、`OPEN_SANDBOX_API_KEY`，并将 `SANDBOX_HOST_ROOT` 设为 **OpenSandbox 主机**的存储根目录。没有 OpenSandbox 时，仅在可信开发环境显式设置 `SANDBOX_LOCAL_SIMULATION=true`，命令会在本机执行。详见[沙箱配置与迁移](../docs/arch/sandbox-multi-instance.md)。

3. 安装依赖并启动:

    ```bash
    uv sync
    uv run server
    ```

## 多实例数据库时间

业务时间由数据库 `NOW()` 生成。MySQL `DATETIME` 和现有 API 时间都不带时区，**所有写入连接必须使用同一固定时区**。新库建议 `+00:00`；已有库沿用原数据库时区，不自动转换历史记录。主备节点需校时并保持相同配置。

统一设置 MySQL 默认 `time_zone`，或在所有实例的 `DATABASE_URL` 指定相同的连接初始化命令，例如 UTC：

```text
mysql+asyncmy://user:password@localhost:3306/agent?init_command=SET%20time_zone%3D%27%2B00%3A00%27
```

变更后重建连接池，在各实例连接上用 `SELECT @@session.time_zone, NOW(), UTC_TIMESTAMP();` 核对。现有时间精度为秒；会话同秒按 ID 排序，任务同秒完成的耗时可为 0，压缩检查点同秒的消息不作为用量锚点。

## 测试

```bash
uv run pytest
```

单测用 SQLite 内存库,不需要本地 MySQL。
