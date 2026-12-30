# OpenTelemetry 兼容接入 Opik：Agent 观测与评测

日期：2026-12-30 ｜ 状态：已实现

以标准 OpenTelemetry（OTel）OTLP/HTTP 协议接入 [Opik](https://github.com/comet-ml/opik)，为多实例 Agent 运行时提供端到端 Trace 观测、多轮 Thread 聚合与评测打分能力。**不引入生产 Opik SDK，也不使用 `opentelemetry-instrumentation-*` 自动插桩**；参考 `pi` 的边缘收口做法，将全部 OTel API、命名空间与属性映射隔离在单一模块 `server/telemetry.py` 中，业务代码保持 1–3 行语义化调用。

## 1. 目标与非目标

**目标：**
- **纯 OTel 兼容导出**：通过 `opentelemetry-sdk` + `OTLPSpanExporter`（HTTP）向 Opik `/v1/private/otel/v1/traces` 上报，也可经 OTel Collector 无缝分流至其他 OTel 后端。
- **全链路 Agent 观测**：覆盖主 Run（含 `task_wakeup`）、LLM 流式调用（含 token 细分与 TTFT）、上下文压缩、`ToolDispatcher` 全量工具（含 `codemode` 嵌套调用与 5s 原地转后台）、`SubAgent` 及 `A2A` 跨 Agent 编排。
- **四层命名空间规范**：明确定义 Resource、InstrumentationScope、Span Attribute 前缀与 Opik Project/Environment/Thread/Tags 的映射边界，避免 Trace 断链或未知属性污染 `Input`。
- **运行时评测衔接**：通过标准 `gen_ai.evaluation.result` Span Event 上报确定性运行时指标为 Opik Feedback Score，并为 Opik Online Evaluation Rules 提供完整的 Trace / Thread / Span 结构。
- **业务低侵入 & 故障隔离**：业务文件零 `opentelemetry` import、零 `gen_ai.*`/`opik.*` 字符串、默认关闭即 zero-overhead no-op；遥测异常严格 fail-open，绝不阻塞或影响 Run 执行、DB 提交与优雅停机。

**非目标：**
- 不在生产后端依赖 `opik` Python SDK；离线 Dataset / Experiment 回归评测后续独立置于 `backend/evals/`（dev/eval 依赖组）。
- 不启用 `FastAPIInstrumentor`、`OpenAIInstrumentor`、SQLAlchemy / Redis 自动插桩（普通管理 API、SQL 和 Redis `XADD` 不进入 Opik）。
- 不新增 MySQL 表或 Redis 键，不持久化 OTel `Span`/`Context` 对象，不改既有 REST / SSE / A2A 外部协议契约，不涵盖前端 RUM。

## 2. 架构与边界

```mermaid
flowchart LR
    subgraph biz["后端业务单入口（零 OTel 细节）"]
        RM["agent/runner.py<br/>trace_run"]
        RC["agent/run_context.py<br/>trace_compaction"]
        SA["agent/subagent.py<br/>trace_subagent"]
        LLM["llm/openai_client.py<br/>trace_llm_stream"]
        TD["tools/dispatcher.py<br/>trace_tool"]
        A2A["a2a/client.py & routes/a2a.py<br/>inject / extract"]
    end

    subgraph tel["server/telemetry.py（唯一碰 OTel SDK 的模块）"]
        API["语义化包装器 & No-op 降级<br/>截断保护 · gen_ai/opik 属性翻译"]
        SDK["TracerProvider + BatchSpanProcessor<br/>OTLPSpanExporter (HTTP/Protobuf)"]
        API --> SDK
    end

    APP["api/app.py lifespan<br/>启动装配 · 逆序停机 flush"] -.-> SDK
    RM & RC & SA & LLM & TD & A2A --> API

    SDK -->|"OTLP/HTTP<br/>/v1/private/otel/v1/traces"| OPIK["Opik (Cloud / Self-hosted)<br/>Traces · Threads · Online Eval"]
    SDK -.->|"可选：经 OTel Collector"| OTHER["其他 OTel 后端 / 脱敏"]
```

- **单向依赖**：`api/app.py` 负责从 `Settings` 装配与关闭 `TracerProvider`；业务包仅依赖 `server/telemetry.py` 导出的轻量上下文管理器与辅助函数，遵循 [包分工规范](../../../llmwiki/guardrails/backend-logic-placement.md)，不设 `services/`。
- **多实例契约**：`service.instance.id` 直接复用 `app.state.instance_id`；`provider.shutdown()` 挂在 `app.py` 的 `AsyncExitStack` 中，执行顺序在 `run_manager` / `task_manager` 收尾之后、外部连接池关闭前，受 `bounded(..., 2)` 限时，不持 DB 连接等待导出。
- **可测性**：`create_app(..., tracer_provider=...)` 与 `telemetry.py` 支持注入 `TracerProvider`（单测使用官方 `InMemorySpanExporter`），业务代码不含测试分支（遵循 [无测试耦合约束](../../../llmwiki/guardrails/general-no-test-coupling.md)）。

## 3. 四层命名空间与属性契约

### 3.1 第 1 层：Resource（进程/服务级）

| Resource 属性 | 值来源 | 说明 |
|---|---|---|
| `service.namespace` | `telemetry.service_namespace`（默认 `"agent"`） | 区分集群内不同系统域 |
| `service.name` | `telemetry.service_name`（默认 `"agent-backend"`） | 固定服务名，**禁止填 `agent_id`** |
| `service.version` | `telemetry.service_version`（可选，如 git sha） | 便于对比发版前后评测分数 |
| `service.instance.id` | `app.state.instance_id` | 对齐多实例心跳与日志定位 |
| `deployment.environment.name` | `telemetry.environment`（默认 `"dev"`） | Opik 原生映射到 Environment 选择器 |
| `opik.project_name` | `telemetry.project_name`（默认 `"agent"`） | **必须在 Resource 设置**，防止长 Run 分批导出时先到达的子 Span 落入默认项目 |

### 3.2 第 2 层：InstrumentationScope（代码模块级 → `otel.scope.name`）

按本仓领域包边界固定为 **4 个 Scope**（不为单个工具文件或路由拆 Scope）：

| Scope 名 | 覆盖代码 | 产出 Span 名 | `gen_ai.operation.name` | Opik Span Type |
|---|---|---|---|---|
| `agent.runtime` | `agent/runner.py`, `run_context.py`, `subagent.py` | `invoke_agent`, `agent.compaction`, `invoke_agent.subagent` | `invoke_agent` / *(无)* | `general` |
| `agent.llm` | `llm/openai_client.py` | `chat <model>` | `chat` | `llm` |
| `agent.tools` | `tools/dispatcher.py`（自动覆盖 `codemode` 嵌套回调） | `execute_tool <tool_name>` | `execute_tool` | `tool` |
| `agent.a2a` | `a2a/client.py`, `api/routes/a2a.py` | 透传 W3C 上下文并在 `a2a_call_agent` / 子 Run 补 `a2a.*` | `execute_tool` / `invoke_agent` | `tool` / `general` |

**明确排除**：`api/routes/{health,auth,models,agents,skills,local}.py`、`db/*` SQL、`run_stream.py` Redis `XADD`、`liveness.py` 心跳/Reaper 不建 Opik Span。

### 3.3 第 3 层：Span Attribute 前缀优先级

1. **`gen_ai.*`（主力，OTel GenAI 语义约定）**：
   - 根/子 Agent：`gen_ai.operation.name="invoke_agent"`、`gen_ai.conversation.id`（= `session_id`）、`gen_ai.agent.id`、`gen_ai.conversation.compacted`（压缩触发时置 `True`）。
   - LLM：`gen_ai.operation.name="chat"`、`gen_ai.provider.name`、`gen_ai.request.model`、`gen_ai.response.model`、`gen_ai.usage.input_tokens`、`gen_ai.usage.output_tokens`、`gen_ai.usage.cache_read.input_tokens`、`gen_ai.usage.reasoning.output_tokens`、`gen_ai.response.finish_reasons`、`gen_ai.response.time_to_first_chunk`（秒）。
   - 工具：`gen_ai.operation.name="execute_tool"`、`gen_ai.tool.name`、`gen_ai.tool.call.id`、`gen_ai.tool.call.arguments`、`gen_ai.tool.call.result`。
   - 输入输出（受 `capture_content` 开关门控）：Root / LLM Span 写入 JSON 对象字符串 `input` / `output`（形如 `{"messages": [...]}`），确保 Opik Messages 视图与在线评测可直接解析。
2. **`a2a.*`（Opik 原生收入 Metadata）**：`a2a.method.name`、`a2a.task.id`、`a2a.task.state`、`a2a.message.id`。
3. **`opik.*`（最小化控制面）**：`thread_id`（Root Span 设为 `session_id`，与 `gen_ai.conversation.id` 并写确保确定性分组）、`opik.tags`（Root Span 写 `["agent:<id>", "trigger:<trigger>", "mode:<mode>"]`）、`opik.thread_tags`（Root Span 写 `["agent:<id>", "mode:<mode>"]`）。
4. **业务自定义属性（防污染 `Input`）**：Opik 会把所有不认识的属性名塞进 Span 的 `Input`。因此 `app.run_id`、`app.trigger`、`app.workspace.mode`、`app.tool.source`（`llm`/`codemode`）、`app.tool.backgrounded`、`app.task.id`、`app.subagent.id`、`app.subagent.turn`、`app.a2a.call_depth`、`app.compaction.boundary_seq` 统一由 `telemetry.py` 按配置前缀输出：直连 Opik 默认写 `opik.metadata.app.<key>`（存入 Metadata）；若配置 `attribute_mode = "otel"`（经 Collector `transform` 改写），则写原生 `app.<key>`。

### 3.4 第 4 层：Opik 组织层级映射

- **Project** = 整个 Agent 后端系统（**严禁按 `agent_id` 拆 Project**，否则 A2A 跨 Agent 调用的同一 Trace 会因 Project 不一致而断链）。
- **Environment** = `deployment.environment.name`；**Thread** = 主 `ChatSession.id`；**Trace（Root Span）** = 单次 `Run`；**Tags** = 按 `agent:<id>` / `trigger:<trigger>` / `mode:<mode>` 筛选与配置抽样评测。

## 4. 异步与跨进程时序

```mermaid
sequenceDiagram
    participant HTTP as POST /agents/{id}/runs
    participant RM as RunManager._execute
    participant AG as agent_loop & OpenAIClient
    participant TD as ToolDispatcher
    participant SA as run_subagent
    participant A2A as A2A 目标 Agent
    participant OPIK as Opik OTLP/HTTP

    HTTP->>RM: create_task(_execute)（脱离 HTTP Span）
    activate RM
    Note over RM: context=Context() 显式建 Root Span<br/>invoke_agent (thread_id=session_id)
    RM->>AG: before_request → 可选 agent.compaction + chat
    AG->>AG: trace_llm_stream → chat {model} (TTFT + usage)
    par 并行工具（asyncio.create_task 自动继承 contextvars）
        AG->>TD: execute_tool read (source=llm)
    and 嵌套脚本
        AG->>TD: execute_tool codemode
        TD->>TD: execute_tool edit (source=codemode, 自动挂子 Span)
    and 5s 原地转后台
        AG->>TD: execute_tool bash（Span 开在 _run 协程内）
        Note over TD: 超 5s adopt → 标 backgrounded=true + task_id<br/>后台继续跑完才闭合 Span，记录真实耗时
    and SubAgent
        AG->>TD: execute_tool sub_agent
        TD->>SA: create_task(run_subagent)（自动嵌套）
        SA->>SA: invoke_agent.subagent → chat / execute_tool
    and A2A 跨 HTTP
        AG->>TD: execute_tool a2a_call_agent (inject traceparent)
        TD->>A2A: POST /a2a/agents/{target}
        Note over A2A: extract traceparent → 续接为子 Span<br/>(非信任外部调用方则新建 Root + Link)
    end
    RM->>RM: 终局记录 status + gen_ai.evaluation.result 事件
    deactivate RM
    Note over RM: 后台任务完成后触发 start_wakeup_run<br/>新起独立 Root Span（同 thread_id=session_id）
    RM-->>OPIK: BatchSpanProcessor 异步 OTLP/HTTP 批量导出
```

**关键实现约定：**
- **Root Span 保证**：`_execute` 入口固定用空 `Context()`（`a2a` 且信任入站 `traceparent` 时例外，使用提取的父上下文），确保 Opik 每条 Trace 必有且仅有一个 Root Span。
- **LLM Usage 补全**：扩展 [openai_client.py:24](/Users/lordmoon/projects/agent/backend/server/llm/openai_client.py:24) 的 `Finish` 数据类，在保留 `total_tokens` 兼容前提下新增 `input_tokens`、`output_tokens`、`cache_read_tokens`、`reasoning_tokens`、`response_model`；`_stream_with` 用 `trace_llm_stream` 单行包裹，自动同时覆盖 `agent_loop` 与 `RunContext._generate_summary`。
- **转后台工具生命周期**：`ToolDispatcher._invoke` 将 `trace_tool` 置于 `coro_task` 内的 `_run()` 中，避免 5s `adopt` 时 Span 提前关闭；被接管后调用 `tool_trace.mark_backgrounded(task_id)` 补记属性。
- **运行时评测打分**：在 `RunManager._do_finish_and_publish` 终局落库确认后，向 Root Span 写入标准 `gen_ai.evaluation.result` 事件：`within_max_turns`（0/1）、`run_succeeded`（0/1）、`tool_success_rate`（0.0–1.0，仅有工具调用时写入），供 Opik 自动转成 Trace 级 Feedback Score。

## 5. 配置与封装契约

在 `backend/config.toml`（及 `config.example.toml`、`settings.py`）新增可选段 `[telemetry]`：

```toml
[telemetry]
enabled = false
otlp_endpoint = "${OPIK_OTLP_ENDPOINT:-}"   # 例: https://www.comet.com/opik/api/v1/private/otel/v1/traces
api_key = "${OPIK_API_KEY:-}"               # 直放 Authorization header，无 "Bearer " 前缀
workspace = "${OPIK_WORKSPACE:-}"           # Comet Cloud 必填，自托管可留空
project_name = "agent"
environment = "dev"
service_name = "agent-backend"
service_namespace = "agent"
attribute_mode = "opik"                     # "opik" -> opik.metadata.app.* | "otel" -> app.*
capture_content = true                      # false 时不记录消息正文与工具入参/结果
max_attr_chars = 32768                      # 单属性截断上限，防 OTLP 413
export_batch_size = 128                     # BatchSpanProcessor max_export_batch_size
a2a_trust_incoming_trace = true             # true: A2A 续接父 Trace；false: 新建 Root + Span Link
```

`server/telemetry.py` 暴露给业务层的全部公开接口仅 8 个：`configure_telemetry`、`shutdown_telemetry`、`trace_run`、`trace_compaction`、`trace_llm_stream`、`trace_tool`、`trace_subagent`、`inject_trace_headers` / `extract_trace_context`。当 `enabled = false` 或未配 `otlp_endpoint` 时，全部退化为轻量 no-op 上下文管理器。

## 6. 建议文件树

```text
backend/
├── pyproject.toml                       # 改：新增 opentelemetry-api / sdk / exporter-otlp-proto-http
├── config.example.toml                  # 改：补充 [telemetry] 配置段与说明
└── server/
    ├── telemetry.py                     # 新：OTel 初始化/关闭、4 个 Scope、属性翻译/截断、语义化封装
    ├── settings.py                      # 改：解析 [telemetry] 到 Settings
    ├── api/
    │   ├── app.py                       # 改：_lifespan 装配/逆序关闭 telemetry，支持注入 tracer_provider
    │   └── routes/a2a.py                # 改：提取入站 W3C traceparent 透传给 protocol
    ├── agent/
    │   ├── run_state.py                 # 改：RunState 增加轻量 parent_trace_ctx（不落库）
    │   ├── runner.py                    # 改：_execute 1 行 trace_run + 终局 eval 事件
    │   ├── run_context.py               # 改：before_request 压缩块 1 行 trace_compaction
    │   └── subagent.py                  # 改：run_subagent 1 行 trace_subagent
    ├── llm/openai_client.py             # 改：Finish 补细分 usage；_stream_with 1 行 trace_llm_stream
    ├── tools/dispatcher.py              # 改：_invoke 内 1 行 trace_tool + adopt 标 backgrounded
    ├── a2a/{client.py,protocol.py}      # 改：ClientCallContext 注入 headers；_start_a2a_run 透传上下文
    └── tests/test_telemetry.py          # 新：基于 InMemorySpanExporter 的全链路单测
docs/arch/
├── README.md                            # 改：§2.1/§2.3 补充 telemetry 组件与配置
└── runtime.md                           # 改：补充观测链路与异步 Span 边界说明
```

## 7. 验收标准与风险点

**验收标准：**
- [ ] 默认关闭零影响：`enabled = false` 时全量既有 pytest 套件通过，不发起任何网络请求。
- [ ] 单入口解耦：除 `server/telemetry.py` 与 `api/app.py` 外，业务代码无 `opentelemetry` import 及 `gen_ai.*`/`opik.*` 字面量。
- [ ] Span 树与命名空间正确（用 `InMemorySpanExporter` 断言）：
  - 主 Run 产生无 `parent_id` 的 Root Span（`otel.scope.name="agent.runtime"`、`thread_id=session_id`、`opik.project_name` 在 Resource、`opik.tags` 在 Root）。
  - LLM Span 含 `gen_ai.operation.name="chat"`、`gen_ai.request.model`、细分 `gen_ai.usage.*` 与 TTFT；`compaction` 摘要 Span 嵌套在 `agent.compaction` 下。
  - 并行工具、`codemode` 嵌套工具（`source="codemode"`）、5s `adopt` 后台工具（`backgrounded=True` + `task_id`）、`SubAgent` 子循环均正确挂在对应父 Span 下。
  - A2A 跨调用通过 W3C `traceparent` 串联到同一 `trace_id`；`a2a_trust_incoming_trace=false` 时生成新 Root Span 并携带 `Link`。
  - `task_wakeup` 产生独立 Root Span 且与原会话共享 `thread_id`。
- [ ] 评测与隐私开关：终局发出 `gen_ai.evaluation.result` 事件；`capture_content=false` 时 Span 不含消息正文与工具参数/结果；超长 payload 按 `max_attr_chars` 截断。
- [ ] 故障与停机：OTLP 端点不可达或返回 401/413/500 时 Run 正常完成不抛异常；优雅停机在 2s 预算内完成 flush。
- [ ] 按 [测试必带约束](../../../llmwiki/guardrails/general-test-required.md)，`test_telemetry.py` 每条用例写明场景意图注释；实现后同步更新 `docs/arch/README.md` 与 `docs/arch/runtime.md`。

**主要风险与缓解：**
1. **Opik 413 Content Too Large（OTLP exporter 不重试 413）**：单次工具输出或上下文可能很大。缓解：强制按 `max_attr_chars`（32KB）截断，并将 `export_batch_size` 压低至 128（默认 512 偏大）+ 保持 HTTP gzip 压缩。
2. **`Authorization` Header 误加 `Bearer ` 导致 401/403**：Opik OTLP 要求直接传裸 API Key，单元测试需显式断言构造出的 header 不含 `Bearer `。
3. **长对话分批导出丢 Trace 归属**：必须把 `opik.project_name` 写入 `Resource`，且所有参与 A2A 的实例指向同一 Project。
4. **敏感内容外泄**：工具输出可能含用户代码或文件内容；提供 `capture_content = false` 配置开关，生产如需细粒度 PII 脱敏，前挂 OTel Collector `redaction` processor 即可，无需改业务代码。
