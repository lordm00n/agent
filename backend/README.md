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

3. 安装依赖并启动:

    ```bash
    uv sync
    uv run server
    ```

## 测试

```bash
uv run pytest
```

单测用 SQLite 内存库,不需要本地 MySQL。
