# Agent 消息独立存储设计（messages 表 + 逐条落库）

- 日期：2026-10-30
- 状态：已批准（brainstorm 四节设计逐节确认）
- 关联 guardrail：`general-test-required.md`（must：行为改动附带带意图注释的测试）、`backend-logic-placement.md`（should：不设 services，逻辑按概念分包，db 只碰 SQL）
- 关联 spec：`session-persistence-2026-10-28`——本 spec 取代其中三条约定：`runs.messages` JSON 增量、未完成 run 不展示消息、未完成 run 不进后续上下文；其余约定（进程内 Runner、SSE 重放、第一终局者胜）继续有效
- 现有实现依据：`backend/server/db/{models,sessions}.py`、`backend/server/agent/{loop,runner,events,context}.py`、`backend/server/api/{routes,schemas}/sessions.py`、`frontend/src/lib/chat-state.ts`

## 1. 目标 / 非目标

### 目标

1. 消息独立存储：每条正式消息单独一行存入新 `messages` 表，带稳定 `id` 与会话内全局 `seq`；`runs` 只保留执行生命周期。这是后续上下文压缩（compaction）的前置子项目，压缩边界将直接引用 `seq` / 消息 id。
2. 逐条落库：消息 finalized 后立即持久化，不再等 run 终局一次性写入增量；刷新或服务重启后，已落库部分不丢失。
3. 未完成 run 的已落库消息同时进 UI 与后续 LLM 上下文；其中悬空的 tool call 用临时占位结果修补为协议完整序列（占位不落库）。
4. 失败语义收紧：只有「finalized 且成功落库」的消息算正式历史；任一条消息落库失败即终止 run 并标 `failed`。
5. 外部契约不变：会话详情接口仍返回 `runs[].messages` 形状，前端只调整未完成 run 的渲染。

### 非目标

- 上下文压缩本身：token 计数、模型窗口配置、摘要生成、`compactions` 检查点表——全部留待下一个子项目。
- 旧数据迁移：现有会话数据已删除，不写迁移脚本；旧库删表重建（见 §3 说明）。
- `system` 消息落库：继续每个 run 开始时现拼（agent 的 system prompt + 实时重扫 skills）。
- 流式半成品落库：未输出完的文本片段只走 SSE，不落库、不进历史（不做 draft 消息机制）。
- 消息编辑 / 重新生成 / 分支 / 按正文搜索、接口改扁平 `messages[]`：不做。

## 2. 关键决策

| 决策 | 取值 | 理由 |
|---|---|---|
| runs 职责 | 只存生命周期：`id/session_id/seq/prompt/status/error/created_at/finished_at`，删 `messages` 列 | 内容与执行状态分离；run 是会话的分组与状态单位，不是内容容器 |
| `runs.prompt` | 保留，语义为用户原始提交快照 | 与 messages 中 skill 展开后的 user 文本不是同一份；失败 run 无消息时它是 UI 显示用户输入的唯一依据 |
| 消息排序键 | 会话内全局 `seq`，`(session_id, seq)` 唯一 | 拼上下文直接按 seq；未来压缩 boundary 可用单个 `boundary_seq` 表达 |
| 消息字段形态 | 结构化拆列（非整包 JSON） | 发往 LLM 的消息只有 user/assistant/tool 三种形态，很稳定；`tool_calls` 个数不定，单列留 JSON |
| 落库时机 | 每条 finalized 立即落库 | 支撑目标 2/3；代价是未完成 run 的可见性语义需重新定义（下一行） |
| 未完成 run 消息 | UI 展示 + 进后续上下文（方案 C） | 用户已看到、工具已产生的结果不应凭空消失 |
| 悬空 tool call 修补 | 方案 B：真实结果保留，缺失的逐个补状态占位 | 协议完整，且模型能理解「这批调用未正常完成」，优于整批丢弃或伪造业务结果 |
| 占位是否落库 | 不落库，仅拼上下文时临时生成 | DB 只存真实发生过的事实；占位是可由 run 终局状态推导的视图 |
| 并行工具落库序 | 整批结束后按原始调用顺序逐条落库 | 与现有「tool 消息入历史严格按批内原始顺序」一致；ToolEnd 事件仍按完成顺序实时推 |
| 落库失败 | 立即终止 run 标 `failed`，已落库的前序消息保留 | messages 是 UI 与上下文的唯一真相，缺一条即历史断裂，不能假装成功 |
| 集成方式 | `agent_loop` 新增 `on_message` 回调，runner 提供、store 执行 | loop 只报「消息定稿」时机、不感知 DB；落库失败能即时阻断后续模型/工具推进 |
| `system` 消息 | 不落库 | skills 每 run 重扫会变，存快照反而误导；压缩边界也只覆盖对话消息 |
| 接口形状 | 不变，后端从 messages 表按 `run_id` 分组组装 | 前端类型与既有接口测试基本不动，改动面最小 |

## 3. 数据模型

ORM 风格沿用现有模型（`String(36)` uuid 主键、`func.now()` 时间戳、表间只用 ID 字符串关联、不加 FK，归属过滤在 store 查询里做）。

### runs（修改）

保留 `id`、`session_id`、`seq`（与 `session_id` 联合唯一不变）、`prompt`、`status`、`error`、`created_at`、`finished_at`；删除 `messages` 列。状态机不变：`running → completed / failed / cancelled / interrupted`，终局第一终局者胜。

### messages（新建）

| 字段 | 类型 | 说明 |
|---|---|---|
| `id` | String(36) PK | 消息稳定身份，未来压缩 boundary 可引用 |
| `session_id` | String(36) | 所属会话 |
| `run_id` | String(36) | 产生它的 run（分组与终局状态来源） |
| `seq` | Integer | 会话内全局序号，`(session_id, seq)` 唯一 |
| `role` | String(16) | `user` / `assistant` / `tool` |
| `content` | Text 可空 | 文本内容；纯工具调用的 assistant 为 null/空 |
| `tool_calls` | JSON 可空 | 仅 assistant：OpenAI 形态的 tool_calls 数组 |
| `tool_call_id` | String 可空 | 仅 tool：它在回应哪个调用 |
| `created_at` | DateTime | 落库时间 |

按 role 的不变量（store 的消息 dict ↔ 行转换函数校验，违反直接报错）：

| role | content | tool_calls | tool_call_id |
|---|---|---|---|
| user | 非空（skill 展开后、实际发 LLM 的文本） | 空 | 空 |
| assistant | 可空 | 可空 | 空 |
| tool | 非空 | 空 | 非空 |

规则：

- `seq` 由 store 在写入事务内取当前会话 `max(seq)+1` 分配。同一 session 同时只有一个 running run（既有串行约束），不存在并发抢号；唯一约束作第二道防线，撞号即落库失败、按 §6 终止 run。
- 消息一旦落库不可变（除删会话外从不更新/删除）；删会话时 store 一事务内按 `messages → runs → sessions` 顺序删。
- 建表仍靠 `init_db` 的 `create_all`（新表自动建）；但它不会删 `runs.messages` 旧列、也不会搬数据——本地旧库需先删除 `sessions/runs` 表（或整库）再启动重建，本期不引入 Alembic。

## 4. 架构

```mermaid
flowchart LR
    subgraph fe["frontend"]
        cs["lib/chat-state.ts<br/>entriesFromRuns: 全部 run 渲染消息 + 状态提示"]
    end
    subgraph be["backend/server"]
        routes["api/routes/sessions.py<br/>详情: runs + 分组组装的 messages"]
        runner["agent/runner.py RunManager<br/>编排落库回调与终局; 组装上下文视图"]
        loop["agent/loop.py<br/>定稿时机 yield 事件 + await on_message"]
        ctx["agent/context.py<br/>消息构造 + 悬空 tool call 修补"]
        mstore["db/messages.py store<br/>消息行读写/seq 分配/dict 互转"]
        sstore["db/sessions.py store<br/>sessions/runs 生命周期"]
        routes --> runner
        runner --> loop
        runner --> ctx
        runner --> mstore
        runner --> sstore
        routes --> mstore
    end
    db[("SQLite<br/>sessions / runs / messages")]
    mstore --> db
    sstore --> db
    cs -->|"GET /sessions/{id} (形状不变)"| routes
```

要点：`agent_loop` 不碰 DB，只通过 `on_message` 回调报定稿；消息↔行的转换与校验只在 `db/messages.py`；上下文修补这类领域规则住 `agent/context.py`，不进 store（guardrail：db 只碰 SQL）。

## 5. 写入路径

```mermaid
sequenceDiagram
    actor U as 用户
    participant API as routes/sessions
    participant RM as RunManager
    participant DB as store (messages/sessions)
    participant Loop as agent_loop
    participant LLM as LLM/工具
    U->>API: POST runs {content}
    API->>RM: start_run
    RM->>RM: 展开 skill 命令 (先于开事务)
    RM->>DB: 一事务: 建 session(首发时)+run(running) + user 消息 (seq 分配)
    RM->>DB: 读历史消息 (排除本 run) 并修补
    RM->>Loop: system + 历史视图 + 本条 user, 带 on_message 回调
    loop 每个 turn
        Loop->>LLM: 流式请求 (text delta 透传 SSE)
        LLM-->>Loop: assistant 定稿
        Loop->>Loop: 本地追加 assistant
        Loop->>RM: await on_message(assistant)
        RM->>DB: 独立事务写入, commit 成功才返回
        alt 落库失败
            Loop-->>RM: ErrorEvent (持久化失败)
            RM->>DB: run 标 failed, 已落库消息保留, 终止
        else 无 tool_calls
            Loop-->>RM: DoneEvent (不再带 messages)
            RM->>DB: run 标 completed (仅状态)
        else 有 tool_calls
            Loop->>LLM: 执行工具批 (ToolEnd 按完成顺序推 SSE)
            Loop->>RM: 整批结束, 按原始调用顺序逐条 await on_message(tool)
            RM->>DB: 逐条独立事务写入
        end
    end
```

定死的行为：

- **先展开、后开事务**：user 消息落库内容是 skill 展开后的文本，展开依赖 skills 扫描，必须在建行事务之前算好，避免「run 建好、首条 user 没写进」的孤儿状态。
- **assistant 先落库、后推进**：落库成功才执行它的 tool_calls 或发 DoneEvent；失败时工具还没跑，不留半吊子副作用。
- **tool 结果的定稿点是整批结束**：单个工具完成只发 ToolEnd 事件，结果在内存暂存；整批结束后按原始顺序逐条落库，全部成功才发起下一轮模型请求。写到一半失败：已写的保留，未写的将来靠占位修补。
- **回调与失败通道**：`on_message` 为可选 async 回调（无回调时 loop 行为与现一致，方便单测）；回调抛错被 loop 现有 `except Exception` 收敛为 ErrorEvent，runner 据此标 `failed` 并在 error 中写明是持久化失败。取消（`CancelledError`）不走此通道，仍按 `cancelled` 终局。
- **DoneEvent 瘦身**：不再携带全量 messages；runner 收到后仅翻状态，`_synthetic` 合成终局事件同步去掉对 `run.messages` 的依赖。

## 6. 读取路径（上下文 + UI）与失败语义

上下文组装（runner，替代现 `completed_messages()` 的 completed-only 语义）：

1. 按 `seq` 读会话全部消息行（排除当前 run），按所属 run 的终局状态分组处理。
2. `completed` 的 run：消息原样进入。
3. `failed/cancelled/interrupted` 的 run：已落库消息全进，再修补悬空 tool call——对每个带 `tool_calls` 的 assistant，真实 tool 结果保留，缺失结果的调用逐个生成占位 tool 消息；占位与真实结果统一按 `tool_calls` 原始顺序排列、紧跟该 assistant。占位 content 为 JSON 字符串，如取消时 `{"status": "cancelled", "error": "run cancelled before a tool result was recorded"}`，`failed`/`interrupted` 换对应状态词。占位只存在于本次组装的内存视图，永不落库。
4. 组装顺序固定：`system`（现拼）+ 修补后历史 + 本 run 的 user 消息（取刚落库的那条，不走历史加载，避免重复）。
5. 防御校验：若某 run 出现更严重损坏（如 tool 消息找不到所属 assistant），该 run 消息整体不进上下文并记录日志，宁可少喂一段也不能把坏协议发给模型。

UI 回放：`GET /sessions/{id}` 仍返回 `runs[].messages`，由路由从 messages 表按 `run_id` 分组组装，**所有状态的 run 都带已落库消息**（不再只有 completed 才有）。前端 `entriesFromRuns` 只改一处：未完成 run 也渲染其 assistant 文本与工具卡片，末尾照旧跟状态提示。未 finalized 的半截文本从未落库，刷新后天然不出现，前端不做特殊处理。

失败语义汇总（一句不变量：只有 finalized 且成功落库的消息算正式历史）：

| 场景 | 处理 |
|---|---|
| 建 run + 首条 user 写入失败 | 同一事务整体回滚（新会话连 session 一起），接口直接报错，不留孤儿 run |
| assistant/tool 落库失败 | 立即停止：不再调模型、不执行后续工具；run 标 `failed`；已落库前序消息保留 |
| 模型流中途断掉 | 半截文本未 finalized，不落库；run 标 `failed`，刷新不可见 |
| 工具自身报错 | 非失败场景：错误 JSON 即正常 tool 消息，照常落库、run 继续 |
| 用户取消 / 服务重启 | 已落库保留；`cancelled`/`interrupted` 终局照旧第一终局者胜，之后不再产生消息 |

## 7. 文件树（c = 新建，m = 修改，d = 删除）

```text
backend/server/
  db/models.py            m  +Message 模型 ((session_id, seq) 唯一); Run 删 messages 列
  db/messages.py          c  消息 store: append_message(seq 分配)/list_session_messages/按 run 分组/删会话级联; dict↔行转换与 role 不变量校验
  db/sessions.py          m  建 session/run 时同事务写首条 user 消息; finish_run 去 messages 参数(仅翻状态); delete_session 先删 messages
  agent/context.py        m  +占位 tool 结果构造与悬空 tool call 修补 (纯函数, 可单测)
  agent/loop.py           m  agent_loop 加可选 on_message 回调: assistant 定稿后、tool 批按原始序逐条定稿时 await; DoneEvent 不再回传 messages
  agent/events.py         m  DoneEvent 去 messages 字段; to_sse 不变 (done 本就不外泄)
  agent/runner.py         m  start_run 先展开 skill 再事务建 run+user; 历史组装走新读取路径; 提供落库回调 (每条开独立 session); 终局仅翻状态; _synthetic 去 messages 依赖
  api/schemas/sessions.py m  RunOut.messages 改为后端组装注入 (形状不变)
  api/routes/sessions.py  m  详情接口按 run_id 分组组装 runs[].messages (含未完成 run)
  tests/test_db_messages.py c  seq 分配/role 不变量/分组读取/级联删除 (每条带意图注释)
  tests/test_db_sessions.py m  建 run 同写首条 user/finish_run 仅状态断言迁移
  tests/test_context.py   m  +悬空 tool call 修补: 真实结果保留/占位顺序/占位状态词/损坏 run 整体跳过
  tests/test_loop.py      m  on_message 时机与顺序 (assistant 在工具前/tool 批按原始序); 回调抛错立即停且不再调模型
  tests/test_runner.py    m  原 run.messages 断言迁至 messages 表; 落库失败→failed 且无后续消息; 未完成 run 历史修补后进上下文
  tests/test_api_sessions.py m  未完成 run 详情带 messages; 接口形状回归
frontend/src/
  lib/chat-state.ts       m  entriesFromRuns: 未完成 run 也渲染已落库消息, 末尾仍跟状态 notice
  lib/chat-state.test.ts  m  未完成 run 消息+notice 的重建用例 (每条带意图注释)
```

`llm/`、`tools/`、`api/routes` 其余文件、前端 `types.ts`/`api.ts` 不动（接口形状不变）。

## 8. 验收标准

后端 pytest、前端 `pnpm build`/`lint`/`test` 全绿，且：

1. 每次 run 终局后查 DB：`runs` 无 messages 数据；`messages` 行与实际对话逐条对应，`seq` 会话内从 1 连续递增、无重复；`runs.prompt` 仍为原文，user 消息 content 为 skill 展开后文本。
2. 并行工具批：ToolEnd 事件按完成序到达前端，但 DB 中 tool 消息的 `seq` 与上下文中的顺序均按原始调用序。
3. 模拟某条消息落库抛错：run 立即 `failed`、error 指明持久化失败；此前已落库消息保留，其后不再产生任何消息、不再调用模型；若失败点在 assistant，其 tool_calls 未被执行。
4. 工具批写到一半失败：已写结果保留；下个 run 的上下文中，缺失调用被对应状态的占位 tool 消息补齐，顺序与调用序一致；DB 中不存在任何占位行。
5. 模型流中途断开：run `failed`；刷新页面只见用户气泡与失败提示，无半截回复；下个 run 上下文中不含该半截文本。
6. 取消一个已产生部分工具结果的 run 后追问：新 run 上下文包含此前已落库消息（含真实 tool 结果与 cancelled 占位），模型不报协议错误；UI 中该 run 的消息与「已取消」提示都在。
7. 服务跑到一半重启：run 变 `interrupted`，已落库消息仍展示且进下个 run 上下文（缺失工具结果为 interrupted 占位）。
8. 会话详情接口形状与改造前一致（`runs[].messages`），前端打开任意历史会话渲染结果不变；删除会话后 `messages`/`runs`/`sessions` 三表均无残留。
9. 旧库未重建时不做兼容承诺：删表重建后新会话全流程（发送/工具/取消/追问）正常。

## 9. 风险点

| 风险 | 缓解 |
|---|---|
| `create_all` 不删旧列、不迁移 | 本期明确删表重建；将来首次改已上线表结构时再引入 Alembic |
| 逐条落库增加 DB 往返（每条一事务） | 消息量受 `max_turns=20` 与单进程 SQLite 约束，可接受；真成瓶颈再改同 run 批量事务（但会动失败语义，需另行设计） |
| seq 抢号 | 同 session 单 running run 的既有串行约束 + `(session_id, seq)` 唯一兜底 |
| 占位修补规则与模型协议细节不符 | 修补为纯函数集中在 `agent/context.py` 并单测覆盖；占位紧跟所属 assistant、按调用序排列 |
| loop 回调抛错被吞成普通 ErrorEvent，难区分持久化失败 | runner 回调内先记录日志，error 文案带「persistence」标识；测试断言该文案 |
| 未完成 run 内容进上下文后，模型误把占位当真实结果 | 占位 content 带显式 `status` 与说明文案，不伪装业务数据 |
| 前端缓存的旧详情（messages=null 的未完成 run）与新组装不一致 | 终局/打开时前端本就以 DB 重建为准（既有约定），改造后重拉即一致 |
