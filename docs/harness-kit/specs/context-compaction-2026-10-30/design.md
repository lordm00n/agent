# Agent 上下文压缩设计（请求前自动 compaction）

- 日期：2026-10-30
- 状态：已批准（Q1–Q18 + 四节设计逐节确认）
- 关联 guardrail：`general-test-required.md`（must：行为改动附带带意图注释的测试）、`backend-logic-placement.md`（should：不设 services，压缩规则住 `server/agent/`，db 只碰 SQL）
- 关联 spec：`message-storage-2026-10-30`——本 spec 实现其明确留待后续的 compaction 子项目；其余约定（逐条落库、只追加、第一终局者胜、上下文修补）继续有效
- 现有实现依据：`backend/server/{settings.py,llm/openai_client.py}`、`backend/server/db/{models,messages,sessions}.py`、`backend/server/agent/{loop,runner,events,context}.py`、`frontend/src/lib/{types,chat-state}.ts`、`frontend/src/features/chat/MessageList.tsx`

## 1. 目标 / 非目标

### 目标

1. 每次 LLM 请求前自动检查上下文大小，超过当前模型阈值时生成结构化摘要并改写本次上下文，覆盖跨 run 长历史与单 run 内工具轮次膨胀两种溢出。
2. 原始历史与压缩视图分离：`messages` 永远存全量真实消息，摘要只存在于 `compactions` 检查点与内存视图中，UI 历史不出现摘要行。
3. 与 Pi 对齐的 token 核算：Provider 真实 usage 作锚点 + 锚点后增量本地估算；无有效锚点时全量本地估算。
4. 工具协议完整性优先：切点只落完整片段开头，绝不拆开 `tool_calls` 与其结果、绝不拆开 user 与其后续回答链。
5. 压缩过程对前端可见：SSE 临时提示「正在压缩上下文…」，不落库、不进历史。

### 非目标

- 模型切换功能（Agent 选模型、请求级选模型）：不做；只预留「模型名 → 档案」映射结构。
- 手动压缩（`/compact`、API、前端入口）与压缩 UI（历史中的压缩分隔标记）：不做。
- 独立摘要模型配置：摘要复用当前会话模型。
- 工具结果专项截断/清理、上下文溢出后自动重试、摘要出处核查（SJC 类）：不做。
- 存量 usage 回填、旧 compaction 迁移：不做（存量锚点为 NULL，自然自愈）。

## 2. 关键决策

| 决策 | 取值 | 理由 |
|---|---|---|
| 模型档案 | 映射表（Q1=B）：模型名 → `context_window`，可覆盖 `reserve/keep` | 当前仍单模型；以后切模型只传实际模型名查表，不重写压缩逻辑 |
| token 来源 | usage 锚点 + 增量估算（Q2=C，与 Pi 对齐） | 锚点天然含 system/skills/tools 开销且最准；估算只用在增量与无锚点兜底 |
| 预留参数 | `reserve_tokens`/`keep_recent_tokens` 全局默认 + 按模型覆盖（Q3=B） | 小窗口模型不被固定 16k/20k 卡住；大窗口模型可沿用默认 |
| 检查点存储 | 新建只追加 `compactions` 表，边界为单个 `boundary_seq`（Q4=A） | 消息已有全局 seq；可审计、可回退上一版，原始历史不动 |
| 切点规则 | 片段级成对切分（Q5）：user 或带 `tool_calls` 的 assistant 开头 | 两侧都协议完整；保留量可超 `keep_recent_tokens`，完整性优先于凑数 |
| 压缩失败 | 当前 run 直接 `failed`（Q6=A） | 与「落库失败即终止」一致；不带超限上下文硬发、不引入降级裁剪 |
| 接入方式 | `loop` 新增 `before_request` 回调，runner 执行（Q7=A） | loop 不碰 DB/配置；回调失败沿现有通道收敛为 `ErrorEvent` |
| 摘要模型 | 当前会话模型（Q8=A） | 复用 `OpenAIClient`，不新增第二条模型路径 |
| 摘要结构 | 固定 Markdown 模板（Q9=A） | 稳定可审计，增量更新时易合并 |
| 重复压缩 | 增量更新：上一版摘要 + 新覆盖段（Q10=A） | 摘要请求不随历史膨胀，避免摘要请求自身溢出 |
| usage 持久化 | 随 assistant 消息落 `messages.usage_tokens`（Q11=B，同 Pi） | 锚点跨 run/跨重启有效；存量 NULL 不回填、靠新轮次自愈 |
| 本地估算 | `ceil(ascii/4 + non_ascii/1)`（Q12=B） | Pi 的 /4 对中文严重低估；非 ASCII 按 1 字 1 token 保守估 |
| 配置形式 | TOML 文件（Q13=B）；未知模型关闭压缩 + warning | 标准库 `tomllib` 可读；不猜窗口，避免压太早或挡不住溢出 |
| 摘要身份 | 一条 `user` 消息 + 包装语（Q14=A，同 Pi） | 兼容性最好；摘要只在内存视图生成，不写 `messages` |
| 摘要输入 | 旧消息序列化为纯文本、tool 结果截 2000 字（Q15=A，同 Pi） | 防摘要模型续写对话；防摘要请求自身膨胀 |
| 检查点落库时机 | 摘要成功后立即写（Q16=A） | 覆盖的都是已落库消息；run 后续失败/取消，检查点仍成立 |
| 手动压缩 | 不做（Q17=A） | 只做请求前自动检查，范围最小 |
| 前端提示 | `compaction_start/end` SSE 临时提示（Q18=B） | 摘要耗时数秒，无提示像卡死；提示不落库、刷新天然消失 |

## 3. 数据模型与配置

### messages（修改）

新增可空列 `usage_tokens INTEGER`：仅 assistant 消息写入 Provider 回传的 `total_tokens`（该次请求的 input+output 总量，即 Pi 的锚点量）；user/tool 与存量数据恒 NULL。`message_to_dict` 不输出该列（不发给 LLM）；落库经 `append/stage_message(..., usage_tokens=...)` 显式传参。

### compactions（新建，只追加）

| 字段 | 类型 | 说明 |
|---|---|---|
| `id` | String(36) PK | 检查点 id |
| `session_id` | String(36) | 所属会话 |
| `boundary_seq` | Integer | 摘要覆盖的最大 message seq；`(session_id, boundary_seq)` 唯一 |
| `summary` | Text | 结构化摘要正文 |
| `tokens_before` | Integer | 压缩前估算的上下文 token（审计用） |
| `model` | String(255) | 生成摘要时实际使用的模型名 |
| `created_at` | DateTime | 生成时间（锚点有效性判断用） |

规则：取同一 session `boundary_seq` 最大的一行为最新检查点；新 boundary 必须大于现有最大值，store 层拒绝不递增的写入；删会话时随 `messages → runs → sessions` 一并删本表行。

存量库上线 DDL（先执行、再部署代码；新库由 `create_all` 自动建表）：

```sql
ALTER TABLE messages ADD COLUMN usage_tokens INTEGER;
CREATE TABLE compactions (
    id VARCHAR(36) NOT NULL PRIMARY KEY,
    session_id VARCHAR(36) NOT NULL,
    boundary_seq INTEGER NOT NULL,
    summary TEXT NOT NULL,
    tokens_before INTEGER NOT NULL,
    model VARCHAR(255) NOT NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT uq_compactions_session_boundary UNIQUE (session_id, boundary_seq)
);
CREATE INDEX ix_compactions_session_boundary ON compactions (session_id, boundary_seq);
```

### 模型档案（TOML）

新增 `backend/model_profiles.toml`，`settings.py` 用标准库 `tomllib` 在启动时加载；路径由环境变量 `MODEL_PROFILES_PATH` 覆盖，缺省为该默认文件。

```toml
[defaults]
reserve_tokens = 16384
keep_recent_tokens = 20000

[models."gpt-4o-mini"]
context_window = 128000

[models."some-small-model"]
context_window = 32000
reserve_tokens = 4096
keep_recent_tokens = 8000
```

`Settings` 新增带默认值的 `compaction_profile` 字段（`context_window/reserve_tokens/keep_recent_tokens`），`load_settings` 按 `Settings.model` 查表填充；当前模型不在档案、文件缺失或格式/取值非法时为 `None`——压缩关闭、打 warning、服务照常启动。`create_app` 把 `settings.model` 与该档案传给 `RunManager`。本期不做模型切换，只是查表键已按模型名预留。

## 4. 架构

```mermaid
flowchart LR
    subgraph fe["frontend"]
        cs["lib/chat-state.ts<br/>compacting 标记 + applyEvent"]
        ml["features/chat/MessageList.tsx<br/>临时提示渲染"]
        cs --> ml
    end
    subgraph be["backend/server"]
        loop["agent/loop.py<br/>每轮请求前 await before_request<br/>定稿时把 usage 交给 on_message"]
        runner["agent/runner.py RunManager<br/>核算/切点/摘要/写检查点/改写上下文<br/>发 compaction SSE 事件"]
        comp["agent/compaction.py<br/>估算/片段切分/序列化/摘要提示词（纯逻辑）"]
        llm["llm/openai_client.py<br/>include_usage, Finish 带 total_tokens"]
        cstore["db/compactions.py<br/>只追加/取最新/单调校验"]
        mstore["db/messages.py<br/>usage_tokens 读写"]
        loop -->|"before_request(messages)"| runner
        runner --> comp
        runner -->|"摘要调用（直调 stream）"| llm
        runner --> cstore
        runner --> mstore
        loop -->|"stream"| llm
    end
    db[("SQLite/MySQL<br/>messages / compactions")]
    cstore --> db
    mstore --> db
    runner -->|"compaction_start/end（经事件缓冲）"| cs
```

要点：压缩规则住 `agent/compaction.py`（纯函数、可单测），编排住 runner，store 只碰 SQL；摘要调用直调 `llm.stream`，不走 `agent_loop`，避免递归触发 `before_request`。

## 5. 执行流程

```mermaid
sequenceDiagram
    participant AgentLoop as agent_loop
    participant RM as RunManager.before_request
    participant DB as messages/compactions
    participant LLM as 当前模型
    participant FE as 前端（SSE 订阅）
    AgentLoop->>RM: 每轮发请求前 await before_request(messages)
    RM->>RM: 估算上下文 token（锚点或全量）
    alt 未超 window - reserve，或无档案
        RM-->>AgentLoop: 放行（原样发请求）
    else 超限
        RM->>DB: 读最新 compaction(boundary, 上一版摘要)
        RM->>RM: 片段级回累保留段；无可压前缀则放行
        RM->>FE: compaction_start
        RM->>DB: 取 (old_boundary, new_boundary] 真实消息
        RM->>LLM: 序列化文本 + previous-summary，增量生成摘要
        alt 摘要失败/为空/length 截断/写检查点失败
            RM-->>AgentLoop: 抛错 → ErrorEvent → run 标 failed
        else 成功
            RM->>DB: compactions 追加一行（先写库）
            RM->>RM: 改写 messages = system + 摘要(user) + 保留原文
            RM->>FE: compaction_end
            RM-->>AgentLoop: 放行（新上下文发请求）
        end
    end
    AgentLoop->>LLM: 流式请求
    LLM-->>AgentLoop: Finish(reason, total_tokens)
    AgentLoop->>RM: on_message(assistant, usage_tokens=total_tokens) 逐条落库
```

定死的行为：

- **seq 对齐**：runner 维护与 `messages` 平行的 seq 列表（历史组装带入、落库时回填；system/摘要/修补占位为 `None`，占位依附其 assistant 所在片段）。请求前内存中的真实消息都已落库，故切点可落进当前 run 内部。
- **先写检查点、后改写内存**：顺序固定，避免内存已压缩而 DB 无检查点；改写只动内存，`messages` 与 UI 历史保持全量。
- **一次 `before_request` 最多压一次**：压后仍超阈值也直接发请求，不在同一轮反复压缩；同 run 后续轮次会再次检查。
- **同 run 可多次压缩**：每次只处理 `(old_boundary, new_boundary]` 新段 + 上一版摘要增量更新。
- **无可压前缀不算失败**：历史太短、或最新片段本身超 `keep_recent_tokens` 时放行原请求。

## 6. Token 核算与切点规则

估算函数（`agent/compaction.py`，全文统一）：对序列化文本计 `ceil(ascii_chars/4 + non_ascii_chars/1)`；消息的计数对象为正文 + `tool_calls` 的 name 与 arguments JSON。

```text
有有效锚点: 上下文 token = 锚点 usage_tokens + 锚点消息之后消息的本地估算
无有效锚点: 上下文 token = system + tools schema + 摘要 + 全部保留原文的本地估算
触发条件:   上下文 token > context_window - reserve_tokens
```

锚点 = 当前保留段内 `usage_tokens` 非空的最新 assistant 消息；若存在最新 compaction 且该消息 `created_at` 不晚于 compaction 的 `created_at`，其 usage 计量的是压缩前上下文，作废。tools schema 的估算对象为 `registry.schemas()` 的 JSON 序列化文本。

切点（片段级回累）：

1. 片段开头只能是 user 消息或带 `tool_calls` 的 assistant 消息；片段延伸到下一个片段开头之前（tool 结果、批次后的普通 assistant 回复都在片段内）。
2. 从最新片段往前整段累加估算 token，累计首次 `>= keep_recent_tokens` 即停，该片段整体保留；`boundary_seq` = 保留段首条真实消息的 seq − 1。
3. 被摘要段 = `(old_boundary, new_boundary]` 的 DB 真实消息（不用内存占位视图）；序列化为 `[User]/[Assistant]/[Assistant tool calls]/[Tool result]` 文本，每个 tool 结果截 2000 字，附截断标记。
4. 摘要正文为固定模板：`## Goal / Constraints & Preferences / Progress（Done/In Progress/Blocked）/ Key Decisions / Next Steps / Critical Context`，要求保留精确文件路径、函数名、错误信息与关键 ID；增量更新时把上一版摘要放 `<previous-summary>` 并指示保留旧信息、更新进度。
5. 摘要在上下文中是一条 user 消息：`以下是先前对话的上下文摘要，仅供延续工作，不要把它当作新的用户请求：` + 正文；每个 run 由最新检查点重新拼出，不写 `messages`。

## 7. 前端临时提示

- `agent/events.py` 新增 `CompactionStartEvent/CompactionEndEvent`，`to_sse` 输出 `compaction_start/compaction_end`；经 RunManager 现有编号/缓冲/重放机制下发，不落库。runner 在摘要生成前发 start、改写完成后发 end；失败由随后的 error 终局收尾。
- `Conversation` 新增 `compacting: boolean`（默认 false）：`applyEvent` 收到 start 置 true，end 及 done/error/cancelled 任一终局置 false；重放同理（压缩中刷新，start 被重放后提示仍在）。
- `MessageList` 在 `compacting` 为真时于消息列底部渲染一行居中弱提示「正在压缩上下文…」；不进 `entries`，详情重建后天然消失。

## 8. 失败语义

| 场景 | 处理 |
|---|---|
| 无档案/档案非法 | 不估算、不压缩，warning 后放行（每次检查不重复刷日志由实现节制） |
| 无合法新切点 | 放行原上下文，不报错 |
| 摘要调用失败、摘要为空或 `length` 截断 | 不写检查点、不改写上下文；run 标 `failed`，error 含 `compaction failed:` |
| 写检查点失败 | 同上（先写库后改写的顺序保证不出现内存/DB 不一致） |
| 压缩期间用户取消 | 沿现有取消通道标 `cancelled`；检查点未写则不产生、已写则保留 |
| 检查点异常（如 boundary 超最大 seq） | 忽略该检查点并 warning，历史回退全量真实消息 |
| Provider 不回 usage | `total_tokens=None`，锚点自然缺失，走全量估算，不报错 |
| Provider 溢出报错 | 本期不做压后重试，沿现有错误路径标 `failed` |

## 9. 文件树（c = 新建，m = 修改）

```text
backend/
  model_profiles.toml          c  模型档案：defaults + models（context_window 必填）
  .env.example                 m  +MODEL_PROFILES_PATH 说明（可选覆盖）
  server/settings.py           m  tomllib 加载档案；Settings.compaction_profile；非法/未知 → None+warning
  server/llm/openai_client.py  m  stream_options.include_usage；Finish 增加 total_tokens（可空）
  server/db/models.py          m  Message.usage_tokens；+Compaction 模型
  server/db/messages.py        m  stage/append 增加 usage_tokens 参数（不进 message_to_dict）
  server/db/compactions.py     c  append_compaction（单调校验）/latest_compaction
  server/agent/compaction.py   c  估算、片段切分与切点、序列化、摘要提示词、摘要 user 消息构造（纯函数）
  server/agent/loop.py         m  before_request 回调；Finish 的 total_tokens 随 assistant 定稿传给 on_message
  server/agent/runner.py       m  档案注入、seq 平行跟踪、历史拼装读最新检查点、_before_request 编排、摘要直调、compaction 事件发布
  server/agent/events.py       m  +CompactionStart/EndEvent 与 to_sse 映射
  server/api/app.py            m  RunManager 注入 settings.model 与 compaction_profile
  server/tests/test_settings.py      m  档案加载：默认/覆盖/未知模型/坏 TOML（带意图注释）
  server/tests/test_llm_client.py    m  usage 分片透传为 Finish.total_tokens；无 usage 为 None
  server/tests/test_db_messages.py   m  usage_tokens 落库与不进 dict
  server/tests/test_db_compactions.py c  只追加/取最新/boundary 单调（带意图注释）
  server/tests/test_compaction.py    c  估算/片段切点/序列化截断/锚点有效性（带意图注释）
  server/tests/test_loop.py          m  before_request 每轮请求前执行；回调失败不再请求模型；usage 传入 on_message
  server/tests/test_events.py        m  compaction_start/end 序列化
  server/tests/test_runner.py        m  超限压缩全流程/同 run 多轮膨胀/增量二压/失败标 failed/上下文形状/原始历史不变
frontend/src/
  lib/types.ts                 m  SseEvent +compaction 两类；Conversation.compacting
  lib/chat-state.ts            m  applyEvent 维护 compacting；createConversation 默认 false
  lib/chat-state.test.ts       m  start 显示、end/终局清除、重放行为（带意图注释）
  features/chat/MessageList.tsx m  compacting 时底部临时提示
```

`api/routes/*`、`db/sessions.py` 的 run 生命周期、`agent/context.py` 修补逻辑不动（历史组装在 runner 内改为先按检查点切分、再复用既有修补）。

## 10. 验收标准

后端 pytest、前端 `pnpm build`/`lint`/`test` 全绿，且：

1. 长会话触发后，模型实际收到的上下文为 `system + 摘要(user) + 保留片段`，`messages` 表与会话详情仍返回全量原文、无摘要行。
2. 单 run 多轮工具调用中途触发压缩，保留段中每个 `tool_calls` 都配齐结果（含未完成 run 的占位修补不被拆开）。
3. 连续两次压缩：`boundary_seq` 单调递增，第二次摘要请求只含新覆盖段 + 上一版摘要。
4. 存量会话（`usage_tokens` 全 NULL）走全量估算可正常触发；新轮次落库后，后续请求改用真实锚点（可用请求快照断言估算路径）。
5. 摘要失败/为空/被截断：run `failed` 且 error 含 `compaction failed:`，`compactions` 无新行，上下文未被改写。
6. 未知模型或删除/写坏 TOML：服务正常启动与对话，日志有 warning，全程不压缩。
7. 前端：压缩期间出现「正在压缩上下文…」，结束后消失；刷新页面后历史中无该提示与摘要消息；压缩中刷新经重放提示可恢复。
8. 并行工具批落库顺序、`on_message` 时机、取消/失败语义与 `message-storage` spec 的既有测试不回归。

## 11. 风险点

| 风险 | 缓解 |
|---|---|
| 本地估算与真实 tokenizer 仍有偏差（代码/JSON 的 ASCII 占比高时偏低） | usage 锚点校准 + `reserve_tokens` 缓冲；非 ASCII 保守估 |
| 个别兼容厂商不支持/拒绝 `include_usage` | 无 usage 时降级估算；若厂商直接报错，需在 client 层对「尚未产出事件」的失败以无该参数重试一次（实现时验证） |
| 锚点 `created_at` 秒级精度与 compaction 同秒时有效性误判 | 误判方向为作废锚点走全量估算，只是精度损失，不漏触发 |
| 摘要同步阻塞在请求关键路径，长会话压缩明显停顿 | 前端临时提示 + 触发点在请求前（用户等待期）；后台预生成（APEC 类）留后续迭代 |
| 摘要失真/把推测写成事实 | 固定模板要求保留原文路径/函数名/错误信息；原始消息全量保留可追溯；出处核查留后续迭代 |
| `create_all` 不加列/不建已存在库的新表之外的变更 | 上线顺序先跑 §3 DDL 再部署；本期无其他表结构变更 |
| 每轮 `before_request` 都读 DB 历史与检查点 | 与逐条落库同量级（受 `max_turns=20` 与单进程约束），可接受；瓶颈出现再做 run 内缓存 |
