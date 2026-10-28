# Agent 会话持久化设计（sessions / runs + 进程内 Runner）

- 日期：2026-10-28
- 状态：已批准（brainstorm 六项澄清 + 方案一「进程内 Runner + 内存缓冲」）
- 关联 guardrail：`general-test-required.md`（must：行为改动附带带意图注释的测试）、`backend-logic-placement.md`（should：不设 services，`api → 领域包 → db` 单向依赖）
- 关联 spec：`chat-frontend-2026-10-28`——本 spec 取代其「不做持久化、客户端持有历史」两条约定，其余 UI 规格继续有效
- 现有实现依据：`backend/server/api/routes/chat.py`、`backend/server/agent/{loop,events}.py`、`frontend/src/features/chat/ChatPage.tsx`、`frontend/src/lib/{api,chat-state,types}.ts`

## 1. 目标 / 非目标

### 目标

1. 会话持久化：session（整个对话）与 run（一次用户 prompt 触发的执行）分别落库为 `sessions` / `runs` 两表；刷新、跨天重开都能从 DB 恢复列表与完整历史（含工具卡片）。
2. 执行与 HTTP 请求解耦：run 在后端后台任务中执行，SSE 只是可重复订阅的视图；流式中刷新页面可无缝续看（先重放已产生事件，再转实时），任务不中断。
3. 多 session 并行：不同 session 的 run 可同时跑，同一 session 内串行；前端用状态 icon 展示每个 session 的最新 run 状态。
4. 首发才落库：点「新建对话」只建前端草稿，首次发送才建 session+run；响应头 `X-Session-Id` / `X-Run-Id` 让前端在流开始时即完成草稿→真实 session 的绑定。
5. 历史权威收归后端：后续轮次的 LLM 上下文由后端按 session 从 DB 拼装，前端不再回传全量 `messages`；标题由后端按首条 prompt 生成（折叠空白后按 Unicode 码点截前 10 字）。

### 非目标

- 进程重启续跑：重启时运行中的 run 标记 `interrupted`，不恢复生成（已对齐的 A1 边界）；事件不逐条落库，不引入任务队列 / Redis pub/sub，不支持多进程部署。
- session 重命名、按标题搜索、列表分页：不做（列表仅打开 / 删除）。
- 消息编辑重发、重新生成、Markdown 渲染、草稿跨刷新保留：不做。
- run 的 wall-clock 超时与工具副作用补偿：不做，时长只受 loop 的 `max_turns=20` 约束。

## 2. 术语与关键决策

| 概念 | 定义 |
|---|---|
| `session` | 一整个对话容器，对应 `sessions` 一行，归属一个用户与一个 agent |
| `run` | 用户每发一次 prompt 触发的一次 Agent 执行，对应 `runs` 一行，有完整状态机 |
| `turn` | 仅保留给 `agent/loop.py` 内部：一次模型流式响应（+ 其工具执行），`max_turns` 语义不变；一个 run 内部含多个 turn |

| 决策 | 取值 | 理由 |
|---|---|---|
| 表命名 | `sessions` / `runs`（不用 `turns`） | 与 loop 内部 `turn` 区分；run 天然匹配 running / cancel / 后台执行语义 |
| 执行模型 | 方案一：进程内 `RunManager` + 内存事件缓冲 | 不引新基础设施，与 A1 边界匹配；方案二（事件落库）买不到续跑、方案三（外部队列）过度 |
| 续看方式 | 事件带 `seq`，重订阅 `after_seq` 重放 + 转实时，前端按 seq 去重 | 重放与实时交界不重不漏 |
| 空 session | 首发才落库，草稿只在前端内存 | 列表无垃圾数据，刷新即消失，不需清理机制 |
| 未完成 run | 保留展示（prompt + 状态标记），不进后续 LLM 上下文 | 沿用现有中断语义：半截产出不可信 |
| 停止 | 显式 `POST /runs/{id}/cancel` | 断开订阅不再等于停止任务，`AbortController` 只断本地订阅 |
| 旧契约 | `POST /api/v1/agents/{id}/chat` 废弃，前端同步切换 | 无外部消费者，不留双轨 |

## 3. 数据模型与状态机

ORM 类名 `ChatSession`（避开与 SQLAlchemy `AsyncSession` 及 auth session 撞名），表名仍为 `sessions`；新表由 `init_db` 的 `create_all` 自动建，本次无存量表变更、不引迁移工具。字段风格沿用现有模型（`String(36)` uuid 主键、`func.now()` 时间戳、无 FK 约束，归属过滤在 store 查询里做）。

- `sessions`：`id`、`user_id`、`agent_id`、`title`、`created_at`、`updated_at`。agent 被删后历史仍可读，续发时 agent 不存在返回 404。
- `runs`：`id`、`session_id`、`seq`（session 内递增序号，与 `session_id` 联合唯一，排序不依赖时间戳）、`prompt`（用户输入原文，供展示）、`messages`（JSON，可空——本 run 的完整消息增量：展开后的 user + assistant/tool 链；仅 `completed` 时写入）、`status`、`error`（可空）、`created_at`、`finished_at`（可空）。注意 `runs.seq`（session 内序号）与 SSE 事件 `seq`（run 内序号）是两个作用域，同名不同义。

状态机（终局不可逆）：

```text
running ──► completed    DoneEvent，messages 增量与状态一次事务落库
        ──► failed       ErrorEvent / loop 未预期异常，error 存原因
        ──► cancelled    显式 cancel 接口终结后台 task
        ──► interrupted  仅启动清扫产生：main.py 初始化时遗留 running 全部标记
```

规则：

- 终局「第一终局者胜」：store 终局更新带 `WHERE status='running'` 条件，行数 0 即整笔丢弃（含 messages）；Runner 侧再加 per-run 锁双保险。终局落定时同事务刷新 session 的 `updated_at`。
- 标题：建 session 时（即首个 run）后端生成——prompt 折叠空白（`\s+`→单空格、trim）后按 Unicode 码点取前 10 字（Python `str` 迭代、前端 `[...text]` 同语义，emoji 不劈半）；只写一次。
- 上下文拼装：按 run `seq` 升序拼接全部 `completed` run 的 `messages`；头部注入本次重扫的 system prompt + skills 段（不落库），尾部追加本次 user 消息（`/skill:name` 在此展开）。未完成 run 不进上下文。
- 展示与上下文分离：run 的 `prompt` 存原文渲染用户气泡；`messages[0]` 可能是 skill 展开后的文本，只服务上下文拼装与工具卡片重建（重建时跳过首条 user）。

## 4. 架构

```mermaid
flowchart LR
    subgraph fe["frontend"]
        sm["useSessionManager<br/>列表/草稿/详情缓存/订阅表"]
        page["ChatPage + Sidebar<br/>只渲染, 状态 icon"]
        cs["lib/chat-state.ts<br/>entries 重建 + applyEvent"]
        sm --> page
        sm --> cs
    end
    subgraph be["backend/server"]
        routes["api/routes/sessions.py<br/>协议层: 校验/状态码/响应头/SSE 转发"]
        runner["agent/runner.py RunManager<br/>后台 task + 事件编号/缓冲/广播 + 终局编排"]
        loop["agent/loop.py<br/>不改, 不感知 DB"]
        store["db/sessions.py store<br/>唯一碰 SQL"]
        routes --> runner
        runner --> loop
        runner --> store
    end
    db[("SQLite<br/>sessions / runs")]
    sm -->|"POST runs / GET sessions / events 订阅 / cancel"| routes
    store --> db
```

要点：

- `RunManager` 挂 `app.state.run_manager`，由 `create_app` 用注入的 `session_factory / llm / registry / workspace_root` 构造（测试注入路径不变）。它属于对话运行时，与 `loop.py` 同包；`api → agent(runner) → db` 符合 guardrail 单向依赖。
- `agent_loop` 本体零改动：仍 yield 现有五类事件、仍在 `DoneEvent` 里带全量 messages；编号、剥前缀、落库、协议瘦身全在 Runner 做。
- 后台 task 的所有 DB 操作用 `session_factory()` 新开 session，不复用请求级 session（其随请求结束关闭）。

## 5. API 契约与 SSE 协议

全部新路由沿用现有鉴权（`Depends(get_current_user)`）。归属规则：session/run 不存在或不属于当前用户一律 404（run 级接口经 `run → session.user_id` 回查），不区分以防越权探测。

| 接口 | 说明 |
|---|---|
| `POST /api/v1/agents/{agent_id}/runs` | 发起 run，体 `{session_id?: string \| null, content: string}`。缺省时同事务建 session+首个 run；响应即该 run 的 SSE 流（200），头带 `X-Session-Id`、`X-Run-Id` |
| `GET /api/v1/sessions?agent_id=` | 列当前用户 session（可选 agent 过滤），`updated_at` 倒序；每项含 `latest_run_status`、`active_run_id` 供 icon 渲染；本期不分页 |
| `GET /api/v1/sessions/{id}` | session + 全部 run（`seq` 升序）；`completed` 带 `messages`，未完成带 `status/error`、`messages=null` |
| `GET /api/v1/runs/{run_id}/events?after_seq=0` | 重订阅：先重放缓冲中 `seq > after_seq`，再转实时；缓冲已释放（已终局）时合成一个终局事件后关闭，前端据此改拉详情以 DB 为准 |
| `POST /api/v1/runs/{run_id}/cancel` | 等待终局落定后返回 `{id, session_id, status}`；已终局幂等返回当前状态（竞态下可能返回 `completed`，以第一终局为准） |
| `DELETE /api/v1/sessions/{id}` | 有 running run 先 cancel 并等其落定，再一事务删 runs+session；成功 204 |

状态码：agent 不存在 / session 与路径 agent 不一致 / 越权 → 404；`content` 空白 → 422；`after_seq < 0` → 422；该 session 已有 `running` 的 run → 409。串行约束双落点：store 查 DB `running` 行 + Runner 进程内 `active_by_session` 登记（管理器锁内登记，堵同一进程的并发竞态）。

SSE 协议（相对现有五类事件的变更）：

- 每个事件新增 `seq`（run 内递增，从 1 起），前端以此去重并作重订阅游标。
- `done` 瘦身：只带 `{type, seq, status: "completed"}`，不再回传全量 `messages`；内部 `DoneEvent.messages` 仅 Runner 落库用。`error` 仍带 `message`。
- 新增终局事件 `cancelled`（后端加 `CancelledEvent`）；合成终局映射：`completed→done`、`failed/interrupted→error`（message 取库中原因）、`cancelled→cancelled`，合成 `seq = after_seq + 1` 保证不被去重误杀。
- 心跳：订阅等待事件超时 15s 发 SSE 注释行 `: ping`，防长工具执行期间连接被中间层掐断；前端解析器天然忽略注释行。

## 6. 关键流程

```mermaid
sequenceDiagram
    actor U as 用户
    participant SM as SessionManager
    participant API as routes/sessions
    participant RM as RunManager
    participant DB as db/sessions store
    participant Loop as agent_loop
    U->>SM: 在草稿中发送首条消息
    SM->>API: POST /agents/{id}/runs {content}
    API->>RM: start_run(user, agent, session?, content)
    RM->>DB: 校验归属/串行, 建 session+run(running), 读 completed 历史
    RM->>Loop: 后台 task 启动 (system 前缀 + 历史 + 本次 user)
    API-->>SM: 200 SSE, 头 X-Session-Id / X-Run-Id
    SM->>SM: 草稿原地绑定真实 id, 建订阅 (lastSeq=0)
    loop 事件流
        Loop-->>RM: text_delta / tool_start / tool_end
        RM->>RM: 编号入 buffer, 广播订阅者
        RM-->>SM: 带 seq 的 SSE 事件, applyEvent 渲染
    end
    opt 刷新 / 切走 (订阅断开, task 不受影响)
        SM->>API: GET /sessions + GET /sessions/{id}
        SM->>API: GET /runs/{run_id}/events?after_seq=0
        API->>RM: subscribe(cursor=0)
        RM-->>SM: 重放 buffer 后转实时
    end
    Loop-->>RM: DoneEvent(全量 messages)
    RM->>DB: 剥前缀与历史得增量, 终局事务 (completed + messages + updated_at)
    RM-->>SM: done (瘦身, 无 messages)
    SM->>API: 刷新列表与详情, entries 以 DB 重建为准
    U->>SM: 点「停止」
    SM->>API: POST /runs/{run_id}/cancel
    API->>RM: task.cancel(), 等终局落定 (cancelled)
    RM-->>SM: 当前终局状态
```

## 7. 后端 Runner 生命周期与错误处理

`RunState`：`{task, buffer: [(seq, event)], condition: asyncio.Condition, terminal: bool, lock}`。订阅者不各自持队列，只持游标下标：等 condition 通知→顺序读新事件→读完且已终局则结束；慢订阅者不阻塞 Runner。

1. 启动：Runner 在自有 DB session 内完成归属/串行校验、建行（run 存 `prompt` 原文）、拼上下文（`base_len = len(前缀+历史)` 记下供剥增量），登记 `active_by_session` 后 spawn task；POST 响应本身是游标 0 的第一个订阅者。
2. 运行：task 消费 loop，事件编号入 buffer 并 `notify_all`；订阅生成器断开仅注销游标。
3. 终局：`DoneEvent` 的增量 = `messages[base_len:]`；`ErrorEvent`/异常 → `failed`。Runner 在 per-run 锁内走 store 条件更新落库，赢者广播对应终局事件，输者整笔丢弃。落库后从注册表移除 RunState（已连接订阅者持引用仍可读完尾部）。
4. cancel：`task.cancel()`；`CancelledError` 是 `BaseException`，不会被 loop 的 `except Exception` 吞掉，在 task 包装层捕获后按 `cancelled` 终局（捕获后做落库 await 是安全的，不再二次 cancel）。正在执行的工具被硬中断，已产生的副作用不回滚，沿用现有工具语义。
5. 启动清扫：`main.py` 的 `init()` 在 `init_db` 后调用 store 的 `interrupt_stale_runs`，一条 UPDATE 把遗留 `running` 改 `interrupted`（error 记「server restarted」、补 `finished_at`）；服务关停不做优雅排空，在跑的 run 靠下次启动清扫收尾。
6. 删除 session：路由先经 Runner `cancel_and_wait` 处理在跑的 run，再调 store 一事务删除；若终局恰在删除后到达，条件更新行数为 0 天然无操作。

## 8. 前端 SessionManager

新增 `features/chat/useSessionManager.ts` 作为对话页唯一状态入口，`ChatPage` 只拼布局；纯逻辑继续放 `lib/chat-state.ts` 可单测。

- 列表：挂载拉 `GET /sessions`，icon 以后端状态为准——`running` 旋转/脉冲、`failed` 红警告、`cancelled` 灰停止、`interrupted` 灰警告、`completed` 无特殊标记；终局事件到达时刷新列表。
- 草稿：新建只建本地 draft（内存，刷新消失）；首发从响应头读 id 原地绑定；草稿标题用与后端同规则（折叠空白、`[...text]` 码点截 10）即时显示，列表刷新后以后端为准。
- 详情缓存：打开时拉详情并按 run 重建 entries——`completed` 用 `prompt` 渲染用户气泡、用 `messages`（跳过首条 user）还原 assistant 文本与工具卡片（tool 结果按既有 `{"error": ...}` 规则定状态）；未完成只渲染 prompt + 状态 notice。
- 订阅表：以 `run_id` 为键存 `{lastSeq, AbortController}`，只断本地订阅不代表取消；事件按 `session_id/run_id` 定向写回，切换 session 不中断他处订阅；`seq <= lastSeq` 丢弃。
- 打开 running session：先详情画出 prompt，再 `after_seq=0` 订阅重放重建流式内容并转实时；终局事件后刷新详情，entries 整体以 DB 重建结果替换订阅期构建（防 notice 重复）。
- 串行与停止：active session 有 running run 时 Composer 禁发（409 兜底）；「停止」调 cancel 接口，不再本地 abort 收尾。
- 删除：调 DELETE 后清本地缓存与订阅，按现有逻辑落到相邻 session，无剩余则建新草稿。启动行为：有历史选最近一条，无历史建默认 agent 草稿；前端删除 `apiMessages` 权威历史概念。

## 9. 文件树（c = 新建，m = 修改，d = 删除）

```text
backend/server/
  db/models.py               m  +ChatSession / Run 两模型 (runs 带 (session_id, seq) 联合唯一)
  db/sessions.py             c  store: 建/查/列表(含 latest run 摘要)/终局条件更新/拼历史/启动清扫/删除
  agent/runner.py            c  RunManager/RunState: 启动编排/编号缓冲广播/订阅/cancel/终局落库; 标题派生
  agent/events.py            m  +CancelledEvent; to_sse 带 seq, done 不再外泄 messages
  api/schemas/sessions.py    c  CreateRunIn / SessionSummaryOut / RunOut / SessionDetailOut / RunStatusOut
  api/schemas/chat.py        d  ChatRequest 随旧契约下线
  api/routes/sessions.py     c  六个新接口 (协议层, 领域异常→状态码映射)
  api/routes/chat.py         d  旧 chat 路由下线
  api/app.py                 m  挂 sessions 路由 + app.state.run_manager
  main.py                    m  init() 增加 interrupt_stale_runs 清扫
  tests/test_db_sessions.py  c  两表/标题/seq/终局竞态/拼历史/清扫 (每条带意图注释)
  tests/test_runner.py       c  编号缓冲/断开不影响/重放/cancel/增量剥离 (每条带意图注释)
  tests/test_api_sessions.py c  响应头/422/409/越权 404/cancel 幂等/删除 (每条带意图注释)
  tests/test_api.py          m  chat 用例迁移到新接口, skills 展开断言保留
  tests/test_events.py       m  seq 与 done 瘦身后的序列化断言
frontend/src/
  lib/types.ts               m  +RunStatus/SessionSummary/RunRecord; SseEvent 加 seq 与 cancelled; 去 apiMessages
  lib/api.ts                 m  streamChat 换 startRun(读响应头)/subscribeRunEvents/fetchSessions/fetchSessionDetail/cancelRun/deleteSession
  lib/chat-state.ts          m  从 run 历史重建 entries; applyEvent 处理 seq 去重/done 瘦身/cancelled
  features/chat/useSessionManager.ts c  列表/草稿/详情缓存/订阅表编排 hook
  features/chat/ChatPage.tsx m  改用 useSessionManager, 只做布局渲染
  features/chat/ConversationSidebar.tsx / ConversationListItem.tsx m  列表改吃后端摘要 + 状态 icon
  lib/api.test.ts / lib/chat-state.test.ts m  响应头绑定/after_seq/重建与去重用例 (每条带意图注释)
```

`agent/loop.py`、`llm/`、`tools/` 零改动；`MessageList / ToolCallCard / Composer` 仅随类型微调，渲染与视觉规格沿用 `chat-frontend-2026-10-28`。

## 10. 测试与验收标准

测试策略见文件树：后端 pytest 三个新文件 + 两个改造文件，前端 vitest 两个改造文件；每个新增测试函数上方一行意图注释（guardrail must）。

1. 后端 pytest、前端 `pnpm build` / `lint` / `test` 全绿。
2. 点「新建对话」不发消息就刷新：草稿消失、列表无垃圾数据；首次发送瞬间（流未结束）列表已出现该 session，标题为首条 prompt 前 10 个码点（emoji 不劈半）。
3. 流式中刷新：后端任务不断；重开先重放已生成内容再无缝转实时，最终结果与不刷新一致；完成后再次打开纯 DB 渲染，工具卡片可展开看参数/结果。
4. 两个 session 同时跑，icon 各自 `running`；同一 session 生成中前端禁发、后端直调返回 409。
5. 点「停止」走 cancel 接口，run 变 `cancelled` 并有 notice；随后追问，上下文只含此前 `completed` 轮次（未完成 run 的 prompt 不进上下文，但重开可见其展示记录）。
6. 跑到一半重启后端：run 变 `interrupted`，重开只见 prompt + 中断标记。
7. 换用户登录看不到他人 session；构造他人 id 请求详情 / events / cancel / 删除全 404；session 与 agent 不匹配、agent 不存在均 404，空 content 422。
8. 删除带 running run 的 session：任务被取消、行全删、前端落到相邻会话。
9. done 与 cancel 同时竞态：DB 只保留第一终局，cancel 接口返回实际终局状态。

## 11. 风险点

| 风险 | 缓解 |
|---|---|
| 进程重启丢运行中任务 | A1 已接受；启动清扫 `running→interrupted` 保证状态必有终局、不假死 |
| RunManager 进程内状态，多 worker 即失效 | 明确单进程假设（现 `main.py` 单 uvicorn 进程）；横向扩展再上方案三，不提前买单 |
| buffer 无界增长 | 受 `max_turns=20` 与模型输出上限约束，终局即释放；事件落库方案已否 |
| done/cancel 竞态互相覆盖 | per-run 锁 + DB 条件更新双保险，第一终局者胜，输者整笔丢弃 |
| cancel 时工具已产生副作用 | 硬中断不回滚，沿用现有工具语义，本 spec 明示 |
| 长工具执行无事件被中间层断连 | 15s SSE 心跳注释行 |
| run 无 wall-clock 超时，LLM 挂起长期占用 | 本期只靠 `max_turns` 保险丝，列后续迭代候选 |
| `create_all` 无迁移能力 | 本次全是新表可自动建；将来改字段时再引入迁移工具 |
