# Tool 并发执行 — 设计规格

日期:2026-10-27
状态:已实现(2026-10-27,115 tests passed)

## 背景

当前 agent loop(`backend/server/agent/loop.py`)对同一批 tool call 一律 `for` 循环逐个 `await`,串行执行;`Tool` dataclass 也没有任何并发相关元数据。参考 pi(`packages/agent`)的设计,为工具执行引入并发能力。

## 1. Goals / Non-goals

**Goals**

- `Tool` 增加并发属性声明 `execution_mode: Literal["parallel", "sequential"]`,默认 `sequential`(保守:新工具忘声明自动走安全路径,与 pi 默认 parallel 相反)。
- loop 增加执行模式配置 `tool_execution: "parallel" | "sequential"`,默认 `parallel`。
- parallel 模式下,**整批都是 parallel 工具**时用 `asyncio.gather` 并发执行。
- **整批降级策略**(抄 pi):批内含任一 sequential 工具,整批退回串行。不做"部分并发"混合调度。
- 无论串行/并发,回填历史的 tool 消息**顺序与数量不变**:按 assistant `tool_calls` 原始顺序,每个 call 恰好一条 `tool` 消息。
- 既有保护语义全部保留:truncated(finish=length)不执行、参数 JSON 解析失败回填 error、registry 层异常兜底为 error JSON。

**Non-goals**

- 不做分段流水线调度(连续 parallel 段并发 + sequential 屏障)。pi 未做,我们不做得更复杂。
- 不做真正的线程级并行优化(`asyncio.to_thread` 包同步文件 IO)。read/skill 是同步 IO,gather 下不会真并行,属执行层后续优化,本次只保证语义正确。
- 不引入 preflight/execute 两阶段拆分(pi 有 beforeToolCall hook 才需要;我们没有 hook 体系)。
- 不改消息格式:并发与否对 API 历史结构完全透明。

## 2. 工具分类

| 工具 | execution_mode | 理由 |
|---|---|---|
| `read` | `parallel` | 纯读取,无副作用 |
| `skill` | `parallel` | 只读 SKILL.md / 目录内静态文件,不写 |
| `get_current_time` | `parallel` | 无状态纯函数 |
| `write` | `sequential` | 写文件,并发写同文件会互相覆盖;与并发 read 会读到半截内容 |
| `edit` | `sequential` | 读-改-写三步非原子,并发编辑同文件必丢修改 |
| `bash` | `sequential` | 任意副作用(写文件/改环境/起进程),引擎层必须兜底 |

判断标准唯一:**与其他调用并发执行时是否可能产生副作用冲突**。拿不准的一律 sequential。

## 3. 架构与流程

无新组件,改动集中在两处:`Tool` 定义 + loop 执行分流。

```mermaid
flowchart TD
    A[模型流结束, pending 组装完成] --> B{truncated 或参数解析失败?}
    B -->|是| C[逐条回填 error, 不执行]
    B -->|否| D{tool_execution == parallel 且批内无 sequential 工具?}
    D -->|是| E[asyncio.gather 并发执行]
    D -->|否| F[现有 for 循环串行执行]
    E --> G[按 pending 原始顺序回填 tool 消息]
    F --> G
    G --> H[下一轮模型请求]
```

关键语义:

- **事件顺序**:并发模式下 `ToolStartEvent` 仍按批内顺序先全部发出(模型视角的"意图"),`ToolEndEvent` 按完成顺序发出;tool 消息入历史严格按批内原始顺序。
- **整批降级判断**:批内任一工具的 `execution_mode == "sequential"` 即整批串行。工具名查不到(unknown tool)不影响判断——registry 会兜底成 error,视同 parallel 无妨。
- **错误隔离**:gather 中单个调用失败不影响其他调用;registry.execute 已在工具层把所有异常转成 error JSON,loop 无需额外 try/except。

## 4. 文件改动

```
backend/server/tools/registry.py      # 修改: Tool 加 execution_mode 字段(默认 "sequential")
backend/server/tools/builtin.py       # 修改: get_current_time 声明 parallel
backend/server/tools/read.py          # 修改: 声明 parallel
backend/server/skills/tool.py         # 修改: 声明 parallel
backend/server/tools/write.py         # 修改: 显式声明 sequential(可读性,非必须)
backend/server/tools/edit.py          # 修改: 显式声明 sequential
backend/server/tools/bash.py          # 修改: 显式声明 sequential
backend/server/agent/loop.py          # 修改: agent_loop 加 tool_execution 参数,执行段分流
backend/server/tests/test_loop.py     # 修改: 并发批/混合批降级/结果顺序测试
backend/server/tests/test_tools.py    # 修改: execution_mode 默认值与声明测试
```

## 5. 验收标准

测试先行(遵循 general-test-required,每个测试带意图注释):

1. **默认 sequential**:`Tool(...)` 不传 `execution_mode` 时值为 `"sequential"`。
2. **并发执行**:全 parallel 批(如 2 个慢工具)并发执行,结果仍按批内顺序回填。
3. **整批降级**:批内含 write/bash 等 sequential 工具时,所有调用串行执行(用执行时间戳或计数器断言无重叠)。
4. **顺序保持**:并发批中后发的调用先完成,tool 消息在历史中的顺序仍与 `tool_calls` 一致。
5. **错误隔离**:并发批中一个工具抛异常,其余正常完成,异常调用回填 error JSON,循环不中断。
6. **truncated 短路不变**:`finish_reason == "length"` 时整批不执行、逐条回填截断错误(现有测试不回归)。
7. **全局 sequential 开关**:`tool_execution="sequential"` 时即使全 parallel 批也串行。

## 6. 风险点

- **同步 IO 假并发**:read/skill 是同步 `open()`,gather 下仍阻塞事件循环,并发收益为零。本次接受此现状(语义正确即可);真并行留待后续 `asyncio.to_thread` 优化,届时需重新评估线程安全。
- **事件流顺序变化**:ToolEndEvent 按完成顺序而非批内顺序到达,前端若假设事件有序需要适配。当前 API 层只是 SSE 透传,无顺序依赖,风险低。
- **模型批内依赖误判**:模型可能把有依赖的调用放同一批。并发不会改变这个错误——串行时它同样错(后一个调用拿不到前一个的结果,因为结果要等整批执行完才入历史)。非本改动引入的风险。
- **降级判断依赖工具名查找**:未知工具名按 parallel 处理并发执行,但实际是 registry 直接返回 error,无副作用,安全。
