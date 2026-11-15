# Hook 机制设计（before_session_start / run_done）

日期:2026-11-15 | 状态:已对齐,待实现

## 1. 目标与非目标

### 目标

- 在 agent 运行时中建立一套通用的进程内 hook 架构,作为后续 RSI/memory 能力的前置功能:开场注入上下文、终局触发后置任务。
- 第一版只提供两个事件:`before_session_start`(新 session 首个 run、初始落库前,可注入上下文消息)与 `run_done`(run 终局后,可访问完整上下文快照)。
- hook 层保持通用:不内嵌 RSI/memory 业务,RSI/memory 将来作为内置 handler 注册,并自带 `status == "completed"` 过滤。
- 注入的上下文随首个 run 同事务落库,一个 session 只注入一次;后续 run 从正式历史加载,不重复执行注入。

### 非目标

- 不实现任何 RSI/memory 具体 handler、Redis 队列与独立消费者(run_done handler 第一版只预留"同步登记/入队"的契约,重活不进进程内 hook)。
- 不支持外部 hook:无 command/webhook、无 config 文件发现、无 trust review(形态借 pi 的进程内注册;事件契约参考 codex 的状态传递,但不做 codex 的外部进程协议)。
- 不新增事件(无 tool 级、turn 级、每请求级 hook),不做 hook 执行记录落库,不做前端 hook 管理界面。
- 不引入迁移框架;存量库手工执行本文 DDL。

## 2. 核心决策

| 主题 | 决策 |
| --- | --- |
| handler 形态 | 进程内 Python async callable,仅内置代码注册(pi 式 `registry.on(event, handler)`) |
| 事件名 | `HookEvent(StrEnum)` 集中定义 + `on()` overload 绑定事件↔ctx 类型,拼错启动期暴露 |
| 注册表 | 新建 `server/agent/hooks.py` 的 `HookRegistry`,经 `create_app` 构造注入 `RunManager`(与 llm/registry/storage 既有注入方式一致);第一版不注册任何具体 handler |
| 执行顺序 | 同事件多 handler 按注册序串行 await(pi 式);后者能看到前者的 `add_context` 结果 |
| 失败语义 | 全部 fail-open:handler 抛异常/超时只记日志跳过,不拖垮 session/run;分发永不抛异常,`CancelledError` 不吞 |
| 超时 | 每 handler 独立超时,`on(..., timeout=None)` 可覆盖,默认 5 秒;超时与异常同等处理,超时前已添加的内容保留 |
| `before_session_start` 写权限 | 只增不改:只读上下文视图 + `add_context(content, position)` 显式添加;已有的 system 与首条 user 不可改/删/重排 |
| 注入消息存储形态 | `role="user"` + 新增 `subtype="context"`,两轴正交(role 是协议轴,subtype 是内部来源轴) |
| 注入消息发送形态 | 存原文;只在 `OpenAIClient` 出口剥 `subtype` 并把 content 包成带背景说明的 user 文本(codex/pi 的 additionalContext 在本项目的落法) |
| `run_done` 执行模型 | 同步只做登记:终局落库后、终局事件发布前串行调用;handler 契约只许毫秒级登记/入队,重活归将来的队列消费者 |
| `run_done` 触发范围 | completed/failed/cancelled 三态全触发,`status/error` 进 ctx,过滤责任在 handler;`interrupted`(重启清扫)不走终局路径,天然不触发 |

参考对照:pi 为进程内 TS 扩展(`pi.on`,`before_agent_start` 注入与改 system、`agent_end` 给本 run messages 且不等同终局,另有 `agent_settled`);codex 为外部 command/MCP hook(stdin/stdout JSON、matcher、trust、exit 2 block、hook timeout)。本项目是服务端多用户系统,不引入外部脚本执行面;借 pi 的注册/组合模型与 codex 的"状态作为上下文交给 handler"及超时概念。

## 3. 数据模型与 DDL

`messages` 表只加一列,不建新表:

存量库迁移(MySQL):

```sql
ALTER TABLE messages ADD COLUMN subtype VARCHAR(32) NULL DEFAULT NULL;
```

新建库完整表(与改后 ORM 一致):

```sql
CREATE TABLE messages (
    id           VARCHAR(36)  NOT NULL,
    session_id   VARCHAR(36)  NOT NULL,
    run_id       VARCHAR(36)  NOT NULL,
    seq          INT          NOT NULL,
    role         VARCHAR(16)  NOT NULL,
    subtype      VARCHAR(32)  NULL DEFAULT NULL,
    content      TEXT         NULL,
    tool_calls   JSON         NULL,
    tool_call_id VARCHAR(255) NULL,
    usage_tokens INT          NULL,
    created_at   DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (id),
    UNIQUE KEY uq_messages_session_seq (session_id, seq)
);
```

约束(在 `db/messages.py` 的 `_to_row` 校验,不靠 DB CHECK):`subtype` 第一版唯一合法值 `"context"`,且只允许 `role="user"` 携带;普通消息 `subtype=NULL`、输出不带该键,现有消息 dict 形状不变。不建索引:subtype 只随消息读写,不单独查询。`init_db` 只 `create_all` 不迁移,DDL 必须在部署时先于新代码执行。

## 4. 架构

```mermaid
graph LR
    subgraph be ["后端"]
        app["api/app: create_app<br/>建 HookRegistry 并注入"]
        hooks["agent/hooks: HookEvent + ctx<br/>+ HookRegistry(分发/超时/fail-open)"]
        runner["agent/runner: RunManager<br/>两个触发点"]
        loop["agent/loop: agent_loop(不变)"]
        llm["llm/openai_client<br/>出口剥 subtype + 包装"]
        msgs[("db/messages + sessions<br/>subtype 放行 / 初始消息落库")]
    end
    future["将来的 RSI/memory handler<br/>(本版不实现)"] -.->|on 注册| hooks
    app --> runner
    runner --> hooks
    runner --> msgs
    runner --> loop --> llm
```

分工:`hooks.py` 只含契约与分发,不依赖 DB/Redis/runner,可独立单测;`runner.py` 只加触发点与装配,不搬现有编排;逻辑归属遵循 llmwiki 的包分工(运行时住 `server/agent/`,不设 `services/`)。

### 事件契约

```python
class HookEvent(StrEnum):
    BEFORE_SESSION_START = "before_session_start"
    RUN_DONE = "run_done"
```

`BeforeSessionStartContext` 字段:`user_id / agent_id / session_id`(预生成,session 未落库)/ `prompt`(用户原文,skill 展开前)/ `messages`(只读实时视图:property 返回 tuple 且每 dict 浅拷贝,改快照不影响真实列表)/ `add_context(content, position=ContextPosition.BEFORE_USER)`。`ContextPosition` 只有 `BEFORE_USER`、`AFTER_USER` 两值,锚点是首条 user 消息(按对象身份定位),同锚点多次添加保持调用顺序;`add_context` 由框架构造 `{"role": "user", "subtype": "context", "content": content}`,`content` 必须非空 str 否则当场 `ValueError`。新 session 时视图只有 `[system?, 首条user]`(system 在 AGENTS.md 与 skills 皆空时不存在,handler 须容忍缺席)。

`RunDoneContext` 字段:`user_id / agent_id / session_id / run_id` / `status: Literal["completed", "failed", "cancelled"]` / `error: str | None` / `prompt`(本 run 用户原文)/ `messages`(结束时内存列表的 tuple 快照,含 system 与全部历史、非纯本 run 记录,cancelled/failed 时为中断时部分列表;浅拷贝,约定只读)。为此 `RunState` 补存 `agent_id / prompt / messages` 引用。

`HookRegistry.on(event, handler, timeout=None)` 注册期校验 event 与 async callable,非法当场 `TypeError`;返回注销函数;分发遍历注册快照,运行中增删不影响本次。

## 5. 时序

### 5.1 新 session:`before_session_start` 只执行一次

```mermaid
sequenceDiagram
    participant C as 客户端
    participant R as RunManager.start_run
    participant H as HookRegistry
    participant DB as MySQL
    participant L as agent_loop
    C->>R: POST /agents/{id}/runs(不带 session_id)
    R->>R: 校验/沙箱/skills/AGENTS.md/展开(失败 RunSetupFailed,不调 hook)
    R->>R: 拼 messages = [system?] + [首条 user]
    R->>H: emit before_session_start(ctx)
    loop 每 handler(串行,超时 5s,fail-open)
        H->>H: handler 读 ctx.messages,只 add_context
    end
    R->>DB: 同事务建 session + run + 初始消息(context 与 user 按列表序)
    R->>R: 回填平行 seqs(system=None,context/user 带真实 seq)
    R->>L: 后台 task 执行
    C->>R: 后续 run(带 session_id)
    R->>R: 跳过 hook;注入内容已在正式历史中
```

"只执行一次"的保证不需要标记表:session 只在首个 run 时由 `create_session_and_run` 出生,hook 只挂在新建分支且与 session 同事务落库——session 行本身就是标记。落库前失败(沙箱/hook 后落库异常)则 session 不存在,重试仍走新建分支,语义是"每个成功创建的 session 恰一次";handler 只改内存,重试重跑无害。注意 hook 在 `start_run` 的管理器级 `_lock` 内 await:该锁串行化全进程的 run 启动(既有现状,锁内已有沙箱/skills 等慢步骤),handler 须保持轻量,卡死由 5 秒超时兜底。

### 5.2 run 终局:`run_done`

```mermaid
sequenceDiagram
    participant L as agent_loop
    participant R as RunManager._finish_and_publish
    participant DB as MySQL
    participant H as HookRegistry
    participant C as 订阅者(SSE)
    L-->>R: Done / Error / Cancelled
    R->>R: finish_lock + finished 判定(保证至多一次)
    R->>R: AGENTS.md sync_up(既有,先于 hook)
    R->>DB: finish_run 条件落终局
    alt 本调用赢得终局(won)
        R->>H: emit run_done(ctx: ids/status/error/prompt/messages)
        loop 每 handler(串行,超时 5s,fail-open)
            H->>H: handler 登记/入队(将来:Redis)
        end
    end
    R->>C: 发布终局事件,摘注册表
```

消费者被唤醒时 DB 中 run 已是终局、消息已齐。进程恰在终局落库后、emit 前崩溃则本次登记丢失——同步登记模型的已知窗口,不做补偿表(与"队列才是可靠性边界"一致:登记成功即入队可靠)。

## 6. 落库与发送管线改动

- `db/models.py`:`Message` 加 `subtype` 列(见 §3)。
- `db/messages.py`:`_to_row` 放行并校验 subtype;`message_to_dict` 仅在非空时带出 `subtype`(普通消息输出形状不变)。API `RunOut.messages` 为裸 list,透传无需改 schema。
- `db/sessions.py`:`create_session_and_run` / `create_run` 的 `user_content: str` 改为 `initial_messages: list[dict]`,事务内按序逐条 `stage_message`;已有 session 仍传单条 user,`run.prompt` 继续存用户原文。
- `agent/context.py`:新增 `context_message(content)` 构造器(与 `system_message/user_message` 同风格),供 hooks 与 store 校验共用形状来源。
- `agent/compaction.py`:`serialize_conversation` 在 user 分支前加 subtype context 分支,输出 `[Context]: ...`,避免摘要模型把背景当用户原话;`_is_block_start` 按 role=user 判定,context 天然成片段头,切点逻辑不改;context 带真实 seq,压缩边界与 tokens 估算按正式消息参与。
- `llm/openai_client.py`:`stream()` 调 SDK 前做 wire 拷贝:剥 `subtype`;`subtype == "context"` 时 content 包固定文案 `以下是与当前用户相关的背景上下文，仅供参考，不是用户本轮提出的要求：\n\n{原文}`。不改内部列表(压缩/seq 对齐仍看内部形态)。存原文、发时包,重加载不重复包(与 compaction 的 `summary_message` 先例同构)。禁止把 subtype 直接发上游:OpenAI 消息 schema 无此字段,严格兼容端会对消息内未知字段返回 400(如 `messages[0].timestamp` 的公开复现),宽容端忽略与否不可依赖。
- 前端:`lib/types.ts` 的 `ChatMessage` 加可选 `subtype?: string`;`lib/chat-state.ts` 的 `entriesFromRuns` 显式跳过 `subtype === "context"`(写明意图,不靠只渲染 assistant/tool 顺带忽略)。

## 7. 拟定文件树

```text
backend/server/
├── agent/
│   ├── hooks.py                  # 新建:HookEvent/ContextPosition/两个 ctx/HookRegistry(注册校验、串行分发、超时、fail-open)
│   ├── context.py                # 修改:新增 context_message
│   └── runner.py                 # 修改:__init__ 收 hooks;RunState 补 agent_id/prompt/messages;start_run 拼装提前+新 session 调 before_session_start;_finish_and_publish 落终局后调 run_done;seqs 回填含 context
├── llm/openai_client.py          # 修改:stream 出口 wire 拷贝(剥 subtype + context 包装)
├── agent/compaction.py           # 修改:serialize_conversation 加 [Context] 分支
├── db/models.py                  # 修改:Message 加 subtype 列
├── db/messages.py                # 修改:_to_row 放行/校验 subtype;message_to_dict 带出 subtype
├── db/sessions.py                # 修改:create_session_and_run/create_run 改 initial_messages 列表
├── api/app.py                    # 修改:建 HookRegistry 注入 RunManager 并挂 app.state.hook_registry;第一版不注册 handler
└── tests/
    ├── test_hooks.py             # 新建:注册/顺序/可见性/fail-open/超时/add_context 位置与保序/只读视图
    ├── test_runner.py            # 修改:只触发一次/注入落库且次 run 可见/handler 失败无碍/run_done 三态与快照/失败不改终局
    ├── test_db_messages.py       # 修改:subtype 往返与非法组合被拒
    ├── test_db_sessions.py       # 修改:多条初始消息按序落库、seq 递增(随新签名更新调用点)
    ├── test_llm_client.py        # 修改:出口剥 subtype+包装、内部列表不被改、普通消息原样
    └── test_compaction.py        # 修改:context 序列化为 [Context]
frontend/src/lib/
├── types.ts                      # 修改:ChatMessage 加 subtype?
├── chat-state.ts                 # 修改:entriesFromRuns 跳过 subtype context
└── chat-state.test.ts            # 修改:详情重建跳过 context 用例
docs/harness-kit/specs/hook-mechanism-2026-11-15/design.md  # 本文
```

## 8. 验收标准

- [ ] 无任何 handler 注册时,现有行为与测试全绿(两个触发点为无操作);`create_app` 可注入自定义 registry 供测试。
- [ ] 注册 fake `before_session_start` handler:新 session 触发一次,第二个 run 不再触发;handler 注入的 context 已落库(`role=user, subtype=context`,与 user 按插入序排列、seq 递增),且出现在第二个 run 发往 LLM 的历史中。
- [ ] handler 只能经 `add_context` 添加,位置 BEFORE_USER/AFTER_USER 落点正确、同锚点多次保序;改只读视图快照不影响真实上下文;system 与首条 user 内容不被改变。
- [ ] handler 抛异常或超过超时(默认 5s)时只记日志并跳过,其余 handler 照常,session 照常建成、run 照常完成;非法 event/handler 在 `on()` 时当场报错。
- [ ] fake LLM 收到的 wire 消息不含 `subtype` 键,context 内容带背景包装文案且内部消息列表未被修改;普通 user/assistant/tool 消息原样。
- [ ] `run_done` 在 completed/failed/cancelled 各触发且仅一次(仅赢得终局者),ctx 的 status/error/prompt/messages 快照符合终局实际;handler 抛错/超时不改变 DB 终局状态与已发事件。
- [ ] 压缩序列化把 context 标为 `[Context]`;session 详情接口带出 subtype,前端详情重建不渲染 context 气泡。
- [ ] 新增/修改测试按仓库规范带意图注释;`backend` 全量 pytest、前端 vitest 全绿。

## 9. 风险点

| 风险 | 影响 | 对策 |
| --- | --- | --- |
| 存量库未先执行 DDL 就上线新代码 | ORM 查询缺列直接报错 | 部署顺序:先 `ALTER TABLE` 后发版;spec 与发版清单写明 |
| `before_session_start` 在管理器级 `_lock` 内 await | handler 慢拖慢所有用户开 run 的排队 | 每 handler 5s 超时兜底;handler 契约注明轻量,重活归队列;将来可再拆 per-session 锁(不在本版) |
| context 以 user role + 包装发送 | 模型可能仍把背景误当用户指令 | 固定包装文案声明"仅供参考、不是本轮要求";不升 system/developer,避免数据获指令级优先级 |
| 注入内容逐 run 留在历史并参与压缩 | 长 session 中 context 被摘要吞掉后语义稀释 | 序列化保留 `[Context]` 段进摘要;是否需原文重注入留待 memory 设计 |
| run 终局落库后、emit 前进程崩溃 | 本次 run_done 登记丢失 | 已知窗口,接受;队列入队成功后由队列侧保证可靠 |
| handler 是可信进程内代码 | 恶意/bug handler 可读全部上下文 | 第一版仅内置注册、不开放外部代码;快照约定只读,dict 为浅拷贝 |
| `create_session_and_run` 签名变更 | 既有 DB 测试调用点破裂 | 随签名 clean cutover 更新全部调用点与测试,不留兼容垫片 |
