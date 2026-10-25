---
title: 不设 services 目录:逻辑按包分工存放,领域规则住进所属概念的包
area: backend
severity: should
last_updated: 2026-10-25
---

## Rule

1. 本仓库**不设统一的 `services/` 目录**;同时禁止提前创建"空壳分层"——即没有任何实际规则、只把调用原样转发一遍的模块。"将来可能有业务逻辑"不是现在建层的理由。
2. 逻辑跟着它所属的概念,放进对应的包。各包分工:
   - `server/api/` —— 协议层:HTTP 进出、请求/响应 schema、状态码。不写领域规则,不写 SQL。
   - `server/agent/` —— 对话运行时:一次对话怎么跑(工具调用循环、事件流)。
   - `server/llm/` —— 模型访问:OpenAI 兼容客户端、流式协议翻译。
   - `server/tools/` —— 工具定义与执行。
   - `server/db/` —— 存取层:ORM 模型与 store(唯一碰 SQL 的地方),不包含领域规则。
3. 当某个概念的**真实领域规则**出现时(如 agent 生命周期规则、配额校验、跨表事务编排),规则住进那个概念自己的包——例如未来的 `server/agents/service.py` 调用 `db/agents.py` 的 store。依赖必须保持单向:`api → 领域包 → db`,箭头不回头。

## Context

- 本仓库的分工哲学自第一行代码就确立了:`api` 层的 docstring 写着 "Protocol concerns only, no loop logic"。对话编排("业务逻辑")从来不在 `api` 里,而是住在 `agent/loop.py`;模型协议翻译住 `llm/`。这是**按概念分包**,不是按 MVC 三层分包。
- 为什么不要 `services/`:services 层的价值在于"承载业务规则"。在 CRUD 等规则尚少的阶段,service 只是把 `store.create_agent(...)` 原样转发一遍——每新增一个字段要穿透 router → service → store 三层,却没换来任何规则。这是典型的空壳分层。
- 演进路径(增量加法,不是重构):规则出现的那一刻,给那个概念建 `service.py`(如 `server/agents/service.py`),内部调用既有 store,routes 的调用点从 store 换成 service 即可。**让逻辑跟着所属概念住,而不是发明空层提前占位。**
- 可测试性收益:领域规则在自己的包里可以直接单测(不起 HTTP);存取规则在 `db/` 里也可以脱离路由测试。

## Examples

好的写法(既有代码即是范例):对话编排逻辑住 `agent/loop.py`,协议层 `api/routes.py` 只做 parse → 调用 → 组装:

```python
# server/api/routes.py —— 协议层,不含 loop 逻辑
async for event in agent_loop(list(req.messages), llm, registry):
    yield to_sse(event)
```

将来出现真实规则时的落点(增量新增,不改动既有分层):

```python
# server/agents/service.py —— 领域规则住 agent 概念自己的包
# store 不是类,就是 server/db/agents.py 模块的别名
from server.db import agents as store

async def create_agent(session, name, prompt):
    if await store.count_agents(session) >= MAX_AGENTS:  # 规则在这里
        raise QuotaExceeded()
    return await store.create_agent(session, name, prompt)
```

坏的写法一(空壳转发层):

```python
# server/services/agent_service.py —— 没有任何规则,纯转发
async def create_agent(session, name, prompt):
    return await store.create_agent(session, name, prompt)  # 这层存在的意义是?
```

坏的写法二(协议层越权写存储细节):

```python
# server/api/routes/agents.py —— HTTP 层里直接写 SQL
result = await session.execute(select(Agent).where(Agent.id == agent_id))
```
