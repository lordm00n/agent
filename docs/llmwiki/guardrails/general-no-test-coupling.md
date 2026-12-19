---
title: 禁止在生产业务代码中耦合测试环境或测试替身的兼容分支
area: general
severity: must
last_updated: 2026-12-19
---

## Rule

1. 生产业务代码必须只面向真实运行环境编写；**禁止**为了迁就测试套件或测试替身（如 SQLite、`FakeRedis`、本地 mock）在业务代码中加入兼容补丁——例如 `import sqlite3`、`if dialect == "sqlite"`、解析测试驱动专属错误码、或加测试专用 `if` 分支。
2. 测试环境与真实环境的差异（如 SQLite 忽略 `SELECT ... FOR UPDATE`、缺少 MySQL 命名锁语义）必须在测试层隔离消化：放到 `tests/conftest.py`、测试 fixture、事件钩子或测试辅助函数里，不得泄漏到生产代码。
3. 需要验证某段逻辑而现有入口难测时，优先通过**依赖注入**、**拆分纯函数**或**提供职责清晰的可测试辅助方法**解决，绝不在真实业务路径里“同时兼容测试与生产两种实现”。

## Context

- 本仓库生产依赖 MySQL 与 Redis，而单元测试为了快和零外部依赖，普遍使用 SQLite 与 `FakeRedis` 等替身。
- 把测试替身的兼容逻辑塞进业务代码有三个直接危害：
  - **污染主路径**：生产代码混入永远不该在生产执行的分支和导入（如在 MySQL 项目里 `import sqlite3`），提高阅读与维护成本。
  - **假绿灯风险**：测试跑的是 SQLite 补丁分支，真正上线跑的却是 MySQL 分支，测试通过不代表生产 SQL/锁逻辑正确。
  - **补丁蔓延**：一个地方开了口子，后续每个 store 都会顺手写方言特判，最终业务层与测试基础设施深度耦合。
- 把测试适配留在 `tests/`、业务代码只写面向真实生产的标准实现（必要时用独立纯函数或接口注入解耦），既能保留单测的速度，也能保证业务代码干净单一。

## Examples

好的写法（业务代码保持标准 SQL，SQLite 写锁差异留在 `tests/conftest.py`）：

```python
# server/db/session_lock.py —— 生产代码只写标准行锁,零 SQLite 分支
async def lock_session(session: AsyncSession, session_id: str) -> str | None:
    return await session.scalar(
        select(ChatSession.user_id).where(ChatSession.id == session_id).with_for_update()
    )
```

```python
# server/tests/conftest.py —— 测试层处理 SQLite 忽略 FOR UPDATE 的差异
def _sqlite_for_update_lock(state):
    if (
        state.session.get_bind() is engine.sync_engine
        and getattr(state.statement, "_for_update_arg", None) is not None
    ):
        conn = state.session.connection()
        if not conn.connection.driver_connection.in_transaction:
            conn.exec_driver_sql("BEGIN IMMEDIATE")
```

坏的写法（在生产代码中直接 `import sqlite3` 并加方言兼容分支）：

```python
# server/db/session_lock.py —— 禁止:为了过 SQLite 单测在业务代码里打补丁
import sqlite3

async def lock_session(session: AsyncSession, session_id: str) -> str | None:
    if session.get_bind().dialect.name == "sqlite":
        return await session.scalar(
            update(ChatSession).where(ChatSession.id == session_id)
            .values(updated_at=ChatSession.updated_at).returning(ChatSession.user_id)
        )
    return await session.scalar(
        select(ChatSession.user_id).where(ChatSession.id == session_id).with_for_update()
    )
```
