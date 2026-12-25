# SubAgent：主会话内的临时子任务

日期：2026-12-21 ｜ 状态：交互已对齐，待实现 ｜ [Pencil 设计稿](../../../../frontend/designs/agent-website.pen) · Page 1，A2A 画板下方（`y=6420`）

主 Agent 把一项边界清楚的工作交给临时助手，拿到任务句柄后继续工作。用户在原会话查看执行过程；主模型只接收最终结果。**独立的是上下文和执行生命周期，共享的是工作区，不是文件的已读版本。**

## 1. 目标与非目标

- Local、Sandbox 的主 Agent 均内置 `sub_agent`，无需预建 Agent 或配置编排目标。每次调用动态创建一个子实例，复用 `agent_loop`，完成即释放；历史随父会话保留。
- 一次调用对应一个 `BackgroundTask`。登记即返回，哪怕子任务很快完成也不走前台结果分支。主会话忙时在下次模型请求前合并回执，空闲时自动唤醒。
- 面向所有 Agent 的 `read/write/edit` 增加共享文件并发保护，覆盖 `codemode` 工具代理。卡片和后台栏打开同一只读浮层；后台栏和浮层提供单独终止入口。
- 不创建子 `ChatSession`、子 `Run`、Agent 配置或侧栏会话；不提供子输入框、继续聊、主动轮询工具、递归派生或 Agent Team。仅保留稳定的 `subagent_id`。
- 不走 A2A。既有 `a2a_call_agent` 仍是 Sandbox 按配置调用站内目标、通过 `context_id` 跳转真实会话；不改其协议、权限、卡片、来源标签或唤醒策略。不把所有后台工具改成立即后台或忙时注入。

依据：[后台任务规格](../background-tasks-2026-12-12/design.md)、[A2A 规格](../agent-orchestrate-2026-12-20/design.md)、[前端设计规范](../../../../frontend/DESIGN.md)。多实例行为以现行 [并发约束](../../../llmwiki/guardrails/backend-multi-instance-concurrency.md) 和代码为准，不沿用早期单进程假设。

## 2. 架构与边界

```mermaid
flowchart LR
    P["主 Run · agent_loop"] --> D["ToolDispatcher"]
    D -->|sub_agent 立即登记| B["BackgroundTaskManager"]
    D -->|其他工具原路径| O["同步或超时 adopt"]
    B -->|独立上下文| C["临时子实例 · agent_loop"]
    P --> F["各自的文件版本记录"]
    C --> F
    F --> W["同一个 Workspace · 目标锁与条件写"]
    C -->|可见事件| E["子任务事件表 + Redis Stream"]
    B -->|状态与最终结果| T["background_tasks"]
    T --> R["回执领取 · 会话行锁 + CAS"]
    R -->|忙时 before_request| P
    R -->|空闲 task_wakeup| M["RunManager"]
    M --> P
    T -->|会话详情与通知| U["主会话卡片 / 后台栏"]
    U -->|task_id| V["SubAgentPanel"]
    E -->|快照与增量| V
```

主 Run 通过 `RunManager._registry_for` 注入启动子任务所需的执行上下文。`tools/` 负责工具定义、校验和分发，`agent/` 编排执行、投递与回收，`db/` 负责 SQL 和事务，`api/` 仅处理鉴权、协议和状态码。无需新队列或独立服务。

### 2.1 工具契约

| 项 | 约定 |
|---|---|
| 入参 | `sub_agent({name: string, task: string})`。必填、去空白后非空，建议分别限 64、8,000 字符，拒绝多余字段。`name` 是临时显示名，`task` 须自包含目标、必要背景、边界与交付格式。禁止模型指定身份、目录、模型、权限、深度或 ID。 |
| 注册 | 主 Run 顶层 `source="llm"`，`execution_mode="parallel"`。建议 v1 仅用户发起的 Run 可派生；`task_wakeup` 不再派生子任务，阻断「唤醒 → 派生 → 唤醒」。A2A 协议发起的 Run 不新增派生能力。按本次 Run 的真实 `trigger` 判断，不靠会话创建来源；`wakeup_setup` 构造 registry 前须显式设置 `task_wakeup`，不能沿用 `RunSetup` 默认的 `user`。 |
| 标识 | 服务端分配 `task_id = BackgroundTask.id`；v1 `subagent_id` 与它同值，一次执行内、实时与历史稳定。`origin_run_id` 固定指向派生 Run，`tool_call_id` 闭合原调用，`wakeup_run_id` 记录实际消费 Run，三者不可互换。 |
| 即时返回 | `ToolOutcome(ok=True, value=占位对象, backgrounded=True)`，`ToolRegistry.execute` 直出 `{"status":"backgrounded","tool":"sub_agent","task_id":"…","subagent_id":"…","message":"已派发；继续其他工作，结果会自动回传，无需轮询。"}`。不多包一层 `result`，不承诺必定另开唤醒 Run。 |
| 拒绝 | 参数、权限、深度、配额、缺任务管理器或登记失败走既有 `{"error":"具体原因和下一步"}`，不伪造运行中卡片、不降级同步执行。 |
| 任务快照 | `args={name,task}`；`meta={subagent_id,last_action,last_action_seq}`，最近动作仅为「正在分析」「读取 src/a.py」「执行测试」等受限短文案，不放子对话、命令全文、凭据或 A2A 字段。`status/created_at/finished_at/result/error` 沿用任务表。 |
| 终局 | 取最后一次**无工具调用**的可见 assistant 答复；成功的 `result` 是 JSON 字符串 `{"subagent_id":"…","output":"…","truncated":false}`。空答、模型错误、耗尽轮次或无法保存过程为 `failed`，只回安全错误。不得把 `ErrorEvent` 作为普通返回值让 watcher 判为成功。 |

`ToolDispatcher` 的普通 `backgroundable` 分支先运行再 `asyncio.wait`，连 `timeout=0` 都可能同步返回。这里走专用登记入口：生成 ID、借用工作区、预挂受启动闸门保护的本机句柄；在 `session_write` 下当前读核对父 Run 仍 `running`、属主、会话及额度，插入带 `owner_instance_id` 的任务。提交并装好 watcher 后才放行执行。登记不等模型、子工具或 5 秒阈值；`task_started` 先于该任务后续通知。其余工具保持原 `adopt` 路径。

同一次派发在事务重试时复用 ID，以主键核对已提交的行和归属，不重跑子实例。父调用取消或提交结果不明时，关闸、回收句柄，由独立收尾逻辑按 ID 查证和补偿；已登记的行必须进入真实终局。不能让普通 `create_task()` 的内部 `commit` 拆开配额检查与插入。

### 2.2 执行与额度

- **深度硬限 1**。独立的子执行标记，不复用 A2A `call_depth`。重建子 registry：父授权 ∩ 子允许集（`read/write/edit/bash/skill/codemode`），不传编排目标、父回调或可接管工具的任务管理器。子实例禁 `sub_agent`、`a2a_call_agent`；父 `codemode` 也不能代派 `sub_agent`。生成 Python 声明与 `tools.json` 时过滤，宿主 dispatcher 对嵌套请求再校验，拒绝伪造名称和 `codemode` 自调用；保留父正常 A2A 行为。
- 复用父模型客户端与已准备的工作区、`AGENTS.md` 和获准技能快照。新 `messages = 受限系统指令 + task`，独立工具状态与 token 预算；不复制父历史、摘要、其他子消息或私有推理，不触发会话初始化、父 Run hook、二次环境同步或独立 `AGENTS.md` 回写。子实例不占父会话唯一活跃 Run 槽。
- Local 仍校验 `local_mode_enabled`、已选工作目录及原有 OS 权限；Sandbox 独立持有同一 `SandboxHandle.lease()` 至子工具全部退出，不能重建空工作区、回退本机或杀掉共享沙箱。多实例沿用共享挂载和 Local 部署限制。
- **建议默认值**：同一 `session_id` 跨 Run 最多 4 个 `running` 子任务；每 `origin_run_id` 累计最多 8 个已登记子任务（含终局、取消和失败）；主 Agent `max_turns=30`，每子 `max_turns=20`。按 `tool_name='sub_agent'` 在父行锁内统计，不能用 `_live` 或切换 Run 重置并发数。超额即报错，不排队占住父调用。子超轮只结束自身，不触发父 Run 的全会话保险丝。
- 子 `bash/codemode` 即使超过 5 秒也由子 loop 等待，禁止再移交独立后台任务。按工具原有超时和子执行预算限制；超出上下文能力要给出明确失败，不能借父会话的压缩检查点。主提示说明独立上下文、共享文件、尽量拆分写入目标、派发后继续可做的工作，不用空工具等待。

## 3. 异步时序与回执

```mermaid
sequenceDiagram
    participant P as 主 Run
    participant B as Dispatcher / 任务管理器
    participant DB as MySQL
    participant C as 子 agent_loop
    participant UI as 卡片 / 浮层
    P->>B: sub_agent(name, task)
    B->>DB: 锁会话、核父 Run 与额度、登记 running
    DB-->>B: commit
    B-->>P: backgrounded + task_id
    B-->>UI: task_started
    par 父继续
        P->>DB: 整批工具按原顺序补齐 role=tool
    and 子独立执行
        B->>C: 开闸，借用同一工作区
        loop 可见回复及工具执行
            C->>DB: 按任务追加可见事件
            C-->>UI: 子事件流与最近动作
        end
        C-->>B: 最终答案或错误，回收执行资源
        B->>DB: running 到终局 CAS
        B-->>UI: 任务终局通知
    end
    alt 终止或中断
        Note over DB,P: 不主动唤醒，下次用户 Run 事务前置静默回执
    else 父会话有下一次请求
        P->>DB: before_request 领取已完成或失败的子任务
        DB-->>P: 同事务落 task_result 和已投递标记，返回消息与 seq
        P-->>UI: 本轮已同步
        P->>P: 更新上下文，压缩检查，继续请求模型
    else 无下一次请求且会话空闲
        B->>P: start_wakeup_run 再查待投递
        P->>DB: 建 task_wakeup + 合并回执 + 标记，同事务
        P-->>UI: wakeup_run_started，订阅新 Run
    end
```

### 3.1 三个消费者，共用一次领取

以父**会话**为投递目的地，按 `(finished_at,id)` 排序。`notice_delivered=True` 只表示回执已经持久写进父历史，不保证模型请求、网络事件或用户阅读恰好一次。子任务筛选规则在预检、事务复查和补偿路径共用；`trigger="a2a"` 即使复用同一会话，也不代领子任务回执。

| 入口 | 可领取的子任务 | 不做什么 |
|---|---|---|
| 当前 Run 的 `RunContext.before_request` | 本会话未投递 `completed/failed`，包括前一 Run 留下、此时刚完成的子任务；每个安全点合并一次 | 不抢 `bash/codemode/a2a_call_agent` 的后台结果，不吸收 `cancelled/interrupted`，不打断进行中的流 |
| 新用户 Run 启动 | 创建 Run 同事务把所有未投递终局前置到真实用户消息之前，含静默状态 | 不把回执伪装成用户本次要求，不重复消费忙时已写入的行 |
| 空闲 `start_wakeup_run` | 任务终局或 `on_session_idle` 触发，至少一条可主动投递的成功/失败才建 `trigger="task_wakeup"`，合并可领取任务 | 过滤子任务的静默行，即使有其他工具同时唤醒也不夹带；非子工具沿用现有筛选与合并行为 |

1. **安全点**：`agent_loop` 已在每次 `client.stream` 前调用 `before_request`。先领取再执行现有压缩判断，放在 `profile is None` 早退之前。只在整批 `assistant.tool_calls → tool₁ … toolₙ` 按原序全部落库后插入；包括串行批的最后一个工具。`tool_end`、子 watcher、会话推送线程均不得直接改 `messages`。本次领取之后才完成的，等下一安全点；若主模型直接回答结束，则转空闲路径。
2. **事务**：统一锁序 `sessions → 消费 Run → background_tasks → messages`。启动路径沿用 `_start_guard` 可续租约并在写前复验，忙时用 `_run_write(message=True)` + `session_write`，当前读核验 `running`、属主和未投递行。使用 `task_result_message`、可参与外层事务的消息写入及 `stage_mark_delivered`，同事务分配 `Message.seq`、写 `role="user", subtype="task_result"`、条件更新 `notice_delivered` 和 `wakeup_run_id`。不能先调会自提交的 `append_message` 再标记。
3. **提交后**：更新同一份 `messages` 和 `state.seqs`，再做 token 估算与压缩；保留最近回执，摘要中也标注为后台结果。OpenAI 出口沿用非用户发言前缀并剥 `subtype`。回执 `tasks[]` 沿用 `task_id/tool/tool_call_id/status/label/duration_ms/result|error`，子项 `label=name`，附 `subagent_id`；绝不拼接子过程、工具输出或内部上下文。
4. **竞争**：空闲唤醒与用户启动串行，工作区准备后在同一事务再次当前读，不沿用预检旧快照。用户先赢，唤醒空返；唤醒先赢，用户请求遵循现有 409，保留输入可重试。忙时已领取则空闲回调空返。CAS 行数不符整笔回滚、重新选取；提交结果不明先从 DB 核对已写消息及消费 Run，不凭内存补发。提交后崩溃靠历史恢复；丢失通知不重跑子任务。
5. **漏唤醒补偿**：终局已提交但进程退出、唤醒启动失败时，利用现有 `InstanceLiveness` 巡检的集群互斥，分批找未投递的成功/失败子任务，按会话去重后重走同一启动入口；忙、已领取、删除或熔断则跳过。即使没有 `running` 行也要检查积压，释放查询连接再安排唤醒，不阻塞心跳和回收。限速退避，记录持续失败，仍可由用户 Run 领取。

示例：父同批派发 A、B 并执行 `read`。A 在 `read` 之前结束、B 在 `read` 期间失败，模型下一次看到的是三条完整 `tool` 后的一条 A+B 回执。若 B 晚于领取且父本轮直接结束，只有 B 触发唤醒；若 B 被手动终止，只在下一条用户消息前带入。

## 4. 停止、故障与释放

| 场景 | 行为 |
|---|---|
| 父自然结束 | 释放父 Run，已登记的子任务继续。切换会话、关面板、订阅断开不影响执行。 |
| 用户显式停止父 Run | `POST /api/v1/runs/{run_id}/cancel` 经 `RunControl` 通知属主，停止派发并等待在途登记结束；随后按 `session_id + origin_run_id` **级联取消本轮派生的所有存活后台任务**（包含 `sub_agent` 以及同轮已转后台的 `bash`/`codemode`/`a2a_call_agent`；不误停更早 Run 遗留的任务）。被级联取消的任务落 `status="cancelled", error="cancelled with parent run"` 并推 `task_cancelled`；A2A 协程捕获 `CancelledError` 同步发 `tasks/cancel`。响应除 `status` 外附结构化级联取消摘要 `cascade_cancel: {cancelled, unstopped, already_terminal}`（含 `id/tool_name/label` 及未停止原因），供前端明确提示。已自然结束的 Run 收到迟到取消不追杀其后台任务。注：此项覆盖原后台任务规格 §5.4「转后台后取消主 run 不影响后台任务」的语义，实施时同步更新对应测试。 |
| 完成与停止相撞 | 首个有效终局胜。已接受终止的执行不得回写成功；已提交成功不改成取消。建议父被显式取消时，该 Run 已完成但未投递的子结果保留到下一用户 Run，避免刚停止就被重新唤醒；按来源 Run 状态筛选，不屏蔽无关任务。 |
| 单独终止 | 复用 `POST /api/v1/tasks/{task_id}/cancel`，只停目标及其工具；返回真实 `BackgroundTaskOut`，重复请求幂等。`cancelled` 不主动唤醒。若已自然完成，展示真实终局。 |
| 轮次保险丝 | 父 `max_turns` 仍走现有全会话后台任务停止及禁唤醒保护，区别于用户主动停止。补偿巡检也要识别最近一次触发保险丝的 Run，在新用户输入前不重启该链。 |
| 删除父会话 | 持会话租约阻止新启动，停 Run、停该会话全部后台任务，覆盖登记中任务及 `interrupted` 后恢复在线的属主；确认退出后复验租约、行锁下复查无活跃执行，同事务先删子事件再删任务与父历史。失败保留记录，禁止继续删。 |
| 关停、重启、失联 | 优雅关停只清本 `instance_id`，各步骤限时；失联由 Redis 心跳 + Reaper 按属主 CAS 为 `interrupted`，不全表清扫、不续跑、不主动唤醒。旧属主恢复须停止，迟到事件、写入和终局被拒绝。 |

- `_live` 只存本机句柄。跨实例取消按 `owner_instance_id` 走 Redis Pub/Sub，重发幂等，等 DB 终局；被回收后属主恢复在线还要停机确认。等待期间释放 DB 连接，Redis 不可用、超时或无法确认时返回可重试 503，不能以「本机无句柄」代替终局。取消收尾不反向获取删除方的会话租约。
- 子执行 `finally` 关闭模型流、取消并等待并发工具及 `codemode` 嵌套调用、清理桥和临时目录、释放文件记录及独立借用。写库重试只重试持久化；watcher 在真实终局确认后摘除。父 Run 已结束不是拒绝子进度的条件，子阶段检查的是**任务**属主与状态。
- 不仅取消 Python 协程：Local 命令和桥进程按任务管理进程组并 kill + wait；OpenSandbox 现有前台 `run()` 没有可供外部停止的执行 ID，子命令须走可追踪执行、interrupt 并确认退出。以任务标识关联受管进程，执行侧设硬超时及失联自停机制（本地监护进程感知父管道关闭，远端租期到期停进程组）；属主崩溃时不能依赖本机 `finally`。无法提供可回收执行时拒绝该子工具。已完成的文件修改不因取消回滚。

## 5. 共享工作区的文件写保护

`ToolDispatcher._sequential_lock` 只覆盖单个 dispatcher，挡不住并行子实例、另一个 Local 会话或另一台后端。将版本检查下沉到三种文件工具共同使用的入口，实际文件系统负责原子提交；与是否启用 `sub_agent` 无关。

### 5.1 谁读过哪个版本

- 每个主 Run、每个子实例各持有一份 `真实目标 → {SHA-256, 已读范围, 路径绑定}`，不从父或兄弟复制，不跨 Run 复用。`codemode` 的 `tools.*` / `tools_sync.*` 经相同 dispatcher 和版本规则；并发脚本使用调用时的执行者版本快照，内部读写只推进该脚本，尤其后台脚本不能替仍在思考的模型刷新基线。脚本外要基于其新内容编辑须重新 `read`。
- `read` 从同一份 `read_bytes` 计算**完整原始字节** SHA-256，再解码、按 `offset/limit` 和现有 2,000 行上限切片。不得哈希返回片段、归一化换行、替换坏字符后的文本、时间戳或大小。只记录成功返回的范围；不同版本的范围不能拼合。内部预读、技能加载、`edit` 内部读取或 shell 输出不构成模型已读。
- **读到不等于模型已看到**。同一次模型响应里同时发出的 `read` 和 `write/edit`，写入不能借用这批 `read` 刚拿到的新版，否则旧内容仍可能覆盖新文件。整批结果交给模型后，新观察版本才对下一轮调用生效。版本由运行时维护，模型无需传入哈希。
- 建议部分读取可 `edit` 已看到且全文件唯一的非空 `old_text`；整文件覆盖 `write` 前须看过同一版本全部内容，可分段补齐。只改未返回的行也会使旧摘要失效。文本无法无损解码时不允许以替换字符回写。更新工具描述，告知如何补读与处理冲突。

| 当前目标与执行者记录 | `write` / `edit` |
|---|---|
| 从未读过且文件存在 | 两者均拒绝：`READ_REQUIRED`，先 `read` 后判断；即使 `old_text` 恰好匹配也不能绕过。 |
| 确认不存在、没有旧版基线 | 仅 `write` 可创建，父目录按原规则创建；必须原子 no-replace，若被抢先创建则报冲突。`edit` 不创建。 |
| 读后内容变更、目标改指或被删除 | `FILE_CHANGED` / `FILE_DELETED`，保留磁盘现状和冲突标记，不偷偷重读、更新基线、自动合并、覆盖或重建。显式 `read` 确认已不存在后，模型才可决定重新创建；权限或 I/O 错误不等于不存在。 |
| 同一版本且满足已读范围 | 锁内校验并提交；`edit` 还要校验全文件恰好一次匹配。成功后只给本执行者记录实际写入字节的新摘要；整写标全读，局部修改只保留可确认的新范围。失败不推进版本。 |

冲突走既有工具错误围栏，例如 `{"error":"FILE_CHANGED: src/a.py 已被其他执行者修改，未写入。请重新 read 最新内容，再判断是否及如何修改。"}`；`codemode` 收到 `ToolError`。不能只把提示显示给用户而让模型看到成功。

### 5.2 同一目标只有一个提交点

1. 先执行工作区权限与路径校验，再解析规范目标键。Local 用绝对真实路径（跨目录别名、跨会话共享）；Sandbox 用稳定会话/挂载源标识 + 容器内规范相对路径，不用易变的 `provider_sandbox_id`。处理 `.`、`..`、绝对路径与符号链接；Sandbox 解析后仍须在根内。
2. **统一用 Redis 分布式锁 + 全量字节版本校验，不再另设进程内内存锁**（本项目生产必配 Redis，单测统一注入 `FakeAsyncRedis`）：以规范目标键申请可续期 Redis 互斥锁（复用 `run_lease.py` 锁模式），Redis 不可用或抢锁超时 fail-closed 拒绝写入，不静默降级覆盖。
3. 持锁进入临界区后，重新检查目标存在性、路径绑定并重算当前完整原始字节 SHA-256：
   - 已有文件：摘要与执行者观察基线一致才写入；`edit` 同时校验全文件唯一匹配；不一致立刻报 `FILE_CHANGED` / `FILE_DELETED` 并释放锁。
   - 新建文件：锁内确认目标不存在才写入；若已被其他执行者抢先创建，报冲突拒绝覆盖。
   - Local 写同目录临时文件后 `os.replace` 原子替换；Sandbox 经 `OpenSandboxBackend` 在持锁临界区内完成检查与提交。取消须等在途临界区退出，提交结果不明则强制重读。
4. 边界是**所有参与上述工具协议的写入**（`read/write/edit` 及 `codemode` 工具代理）。`bash` 重定向、Python 直接文件 I/O、外部编辑器等不走 Redis 锁，不产生已读版本；提交前已发生的字节变化仍会被锁内 SHA-256 校验拦截，检查后到落盘瞬间与非合作写者的极小竞争窗口无法保证。提示模型优先用文件工具，不得遇冲突改走 shell 强写。工作区受管文件仍遵循原同步与对象存储 CAS；不允许子实例另起一套发布或覆盖流程。

## 6. 子历史、存储与协议

### 6.1 数据归属与 MySQL

`background_tasks` 是唯一任务状态源。指令取不可变 `args.task`；另表只追加子对话的可见事件，按 `task_id + seq` 还原回复、调用与结果。父 `messages` 只存父工具调用、占位及终局回执，父详情不联查事件正文。过滤在落库及发流**之前**完成：仅可见文本、公开工具名、脱敏参数和结果，不保存系统提示、私有推理、凭据、原始模型包或内部异常栈。

容量假设（非实测）：存量后台任务约 100 万行，每日 1,000 个子任务、平均 30 个合并事件，未删除时约 1,095 万行/年、三年约 3,285 万行。文本按短时窗合并，遇工具边界及终局先刷尾段，不逐 token 写表；按任务顺序读、按父会话删除，不做全文检索或预分表。时间沿用全实例统一 MySQL 时区（建议 UTC）和 DB 时钟。

```sql
CREATE TABLE subagent_events (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    task_id VARCHAR(36) NOT NULL COMMENT 'background_tasks.id，同父会话生命周期',
    seq INT UNSIGNED NOT NULL COMMENT '任务内从 1 递增，亦为 SSE 游标',
    kind TINYINT UNSIGNED NOT NULL COMMENT '1 可见文本片段，2 工具开始，3 工具结束',
    content MEDIUMTEXT NULL COMMENT '可见文本或工具结果字符串',
    tool_call_id VARCHAR(255) NULL,
    tool_name VARCHAR(64) NULL,
    args JSON NULL COMMENT '仅工具开始时的脱敏参数对象',
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (id),
    UNIQUE KEY uq_subagent_events_task_seq (task_id, seq),
    CONSTRAINT ck_subagent_events_seq CHECK (seq > 0),
    CONSTRAINT ck_subagent_events_shape CHECK (
        (kind = 1 AND content IS NOT NULL AND tool_call_id IS NULL AND tool_name IS NULL AND args IS NULL)
        OR (kind = 2 AND content IS NULL AND tool_call_id IS NOT NULL AND tool_name IS NOT NULL
            AND args IS NOT NULL AND JSON_TYPE(args) = 'OBJECT')
        OR (kind = 3 AND content IS NOT NULL AND tool_call_id IS NOT NULL AND tool_name IS NULL AND args IS NULL)
    )
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='临时子任务可见对话，仅追加';

ALTER TABLE background_tasks
    ADD INDEX idx_bg_pending_tool (tool_name, notice_delivered, status, session_id),
    ALGORITHM=INPLACE, LOCK=NONE;
```

- `uq_subagent_events_task_seq` 约束任务内唯一顺序，支持 `WHERE task_id=? AND seq>? ORDER BY seq LIMIT ?`、取尾号及按任务清理。只追加，无 `revision/updated_at`，重试同序号须核对内容一致。沿用会话表组无物理外键做法；删会话用任务 ID 同事务清理，不留游离历史。
- 现有 `idx_bg_tasks_session_status` 服务单会话活跃与配额查询，累计限制在会话内按来源过滤。新增索引仅为全局补偿按工具、未投递、终态和会话分批查找，代价是状态变更和投递各维护一次索引。发布前核实数据量、`EXPLAIN` 和建索引耗时，MySQL 8.0.16+ 手工执行，线上不支持 `LOCK=NONE` 则安排在线迁移或维护窗口，禁止启动时 `ALTER`；新库 ORM 与 DDL 一致。
- 单一任务写者，先锁会话再当前读任务，验证 `owner_instance_id` 和 `running`，按序批量追加；仅动作变化时同步更新 `meta`，不能用无条件 `update_task_meta` 覆盖新状态。尾段落稳再终局 CAS，检查影响行数；DB 时间用 `func.now()`。取消或故障保留已提交过程，未配对工具标为未完成，不伪造结果。
- 限制任务指令、事件单帧及终局输出大小，截断必须显式标注。既有 `background_tasks.result` 和 `messages.content` 是 MySQL `TEXT`，按**最终 JSON 的 UTF-8 字节数**预算，包含嵌套转义；多条回执超限则在同事务按完整任务项拆包，逐包保持协议与顺序，不静默丢项。长答案完整可见部分留在子事件表，父仅收有界最终输出。

### 6.2 HTTP、SSE 与恢复

| 通道 | 约定 |
|---|---|
| 现有 `GET /api/v1/sessions/{session_id}` 与 `/events` | `background_tasks` 和 `task_started/task_updated/task_finished/task_cancelled` 只含任务快照；动作变化节流通知，领取后也更新 `notice_delivered/wakeup_run_id`。中断通过快照校准，不把失联当执行失败。 |
| 新 `GET /api/v1/tasks/{task_id}/subagent?after_seq=0&limit=100` | 返回 `{task,events:[{seq,type,...}],next_seq,has_more}`，会话归属及任务类型以服务端为准。`args.task` 渲染一次，正文按 `seq` 递增；分页有上限。 |
| 新 `GET /api/v1/tasks/{task_id}/subagent/events?after_seq=N` | 先重放再实时：`text_delta{content}`、`tool_start{id,name,args}`、`tool_end{id,result}` 均带任务内 `seq`，终局 `task_terminal{status,last_seq}` 取任务行，表示收齐至 `last_seq` 后关流，不占正文序号。传输问题用不推进游标的 `stream_error`。 |
| 父 Run SSE | 新增可重放的 `task_result` 通知（Run 流 `seq`、任务 ID、状态、名称与耗时等展示字段），在忙时回执提交后、下一次模型输出前发出。初始回执由建 Run 的历史或等价通知还原。`wakeup_run_started` 仅用于确实新建的唤醒 Run，绝不用于忙时同步。 |

- 子事件提交后写独立 Redis Stream `subagent:events:{task_id}`，ID 为 `seq-0`，带 TTL；快照翻页到尾后用最后连续序号接流。缺号、发布失败、游标过期或终局帧缺失，从 DB 补齐再续读；有界阻塞超时核对任务真实状态。收到终局仍要补齐尾段，重复序号去重。会话 Pub/Sub 仅通知，重连回查详情。删除后拒绝新订阅并结束旧流，短期缓存失效或过期。
- 所有读取、订阅、取消使用 `get_current_user` 验归属；子详情和子流另验 `tool_name='sub_agent'`，非本人、类型不符或已删除统一 404。鉴权后释放 DB 连接再 SSE 或等待取消；沿用 15 秒心跳、`Cache-Control: no-cache, no-store, no-transform`、`X-Accel-Buffering: no`。掉线只取消订阅，不取消执行。

## 7. 前端交互

沿用 `ChatPage`、`MessageList` 和 `Composer` 的主会话布局。按 `frontend/DESIGN.md` 使用白底、1px `hairline`、12px 卡片圆角、胶囊按钮、14px 正文、12px 辅助信息、等宽代码与可见焦点环。浮层靠定位和边框分隔，不加渐变或装饰阴影。

### 7.1 画板索引

可复用组件：`CEZ9L` SubAgent 任务卡片、`K3eOAq` 后台任务行 · SubAgent、`ghrpq` SubAgent 对话浮层。以下四个对话页按时间顺序展示同一会话，两项任务均未进入左侧列表。示例耗时不代表超时阈值。

| 画板 ID | 画板 | 关键交互 |
|---|---|---|
| `BbQOh` | 对话页 · SubAgent 异步派生 | 前端开发、回归测试同时运行，主 Agent 继续调用自己的工具。 |
| `s1hLf` | 对话页 · SubAgent 实时对话 | 选中回归测试，在原页右侧查看任务、回复与展开的工具结果。 |
| `U6VtQ` | 对话页 · SubAgent 本轮回执 | 前端开发提前完成，主 Agent 下次推理已使用结果；测试继续运行。 |
| `v5cspp` | 对话页 · SubAgent 空闲唤醒 | 回归测试结束时主会话已空闲，仅该结果触发新一轮汇总。 |
| `sHYI4` | SubAgent 交互状态规范 | 任务五态、忙时/空闲/静默回执及历史对话。 |
| `g1ppK` | SubAgent 浮层与异常反馈 | 任务切换、连接与加载、终止反馈、文件冲突、并发上限和待投递行。 |

### 7.2 查看与操作

1. **专属卡片**：`ToolCallCard` 按 `sub_agent` 分流 `SubAgentTaskCard`。显示临时名称、子任务标识、任务摘要、状态、耗时及最近动作，结束后显示结果摘要或可理解的原因。整卡点击或 Enter/Space 打开；未取得 ID 显示「正在派发」，登记失败直接展示错误，不提供无效入口。
2. **后台栏**：沿用输入框上方可折叠任务栏和侧栏后台计数。展开行显示名称、摘要、耗时和「查看对话」；独立「终止」按钮不触发打开。成功或失败尚未投递时，保留查看入口、移除终止按钮；主 Agent 忙时标「待同步」，空闲时标「待唤醒」。已投递或静默终局离栏，原卡仍能回看。
3. **右侧 `SubAgentPanel`**：由 `ChatPage` 持有当前 `session_id + task_id`，单个非模态浮层覆盖在主区右侧，不占布局列、不跳路由、不切主会话。1440 × 1024 示例中，距右、下各 16px，距顶 72px，宽 448px，主消息列与输入列保持 768px；窄屏限制在视口内。轻遮罩不拦截主会话操作。点击卡片或标题下拉原位切换同一会话的任务，只有一项时隐藏下拉箭头。关闭、Esc、切会话只撤订阅，不终止任务。关闭时保留主会话草稿和滚动位置，焦点返回原入口；后台行已移除则返回对应卡片。切换时忽略旧请求迟到响应。
4. **只读时间线**：顶部为名称、状态、耗时和关闭按钮；正文依次为任务指令、可见回复、可展开的工具参数与结果、最终输出或故障原因。底栏标明只读，运行时提供「终止子任务」，结束后显示结束时间。无子输入框、发送或续聊。只为打开的任务订阅；贴底时跟随，上翻时保留位置并提示新内容。历史态通过同一接口回放，不依赖活实例。
5. **状态归并**：以 `task_id` 为准；占位前仅在当前 `origin_run_id` 内按 `tool_call_id` 关联，不能全会话按调用 ID 覆盖。拒绝旧 `last_action_seq`、终局回退和已投递回退。即时与历史 `task_result` 按消费 Run 和任务 ID 去重，不画用户气泡。子任务在当前 Run 中途注入显示「结果已送达本轮对话」，用户消息前置的静默回执显示「已同步至本轮对话」。仅 `task_wakeup` 的首批回执显示「已自动唤醒 {主 Agent 名称}」及回复上的「后台唤醒」标记，不能按整轮 `trigger` 给后续回执误打标。普通工具和 A2A 沿用原有文案。
6. **停止父 Run 级联取消反馈与卡片可见性**：
   - **会话内提示（复用现有 `notice` 提示条）**：
     - 本轮有后台任务/SubAgent 且**全部成功取消**：「已停止生成，并已级联终止本轮 N 个任务（列出名称，如前端开发、bash）」。
     - **存在未确认停止的项**（如超时或属主不可达）：用错误/警告态明确列出「已停止生成；已终止 X 个，另有 Y 个未能确认停止（列出名称），请在后台任务栏查看或重试终止」，不静默吞错。
     - **部分在停止前已自然完成**：诚实提示「已停止生成；已终止 X 个，Y 个在停止前已完成」，卡片保持真实终局。
     - 本轮无衍生后台任务时沿用「已停止生成」。
   - **卡片与浮层同步可见**：经 `task_cancelled` SSE 与详情刷新，被级联取消的 `SubAgentTaskCard`、`ToolCallCard`（`bash`/`codemode`）、`A2ATaskCard` 全部实时切为灰色「已终止」（`OctagonPause`），并在卡片摘要/原因处明确标注「**随主任务停止已级联终止**」（区分于单独终止的「已手动终止」）；打开中的 `SubAgentPanel` 同步切终局并隐藏终止按钮；成功取消项移出后台栏，未确认停止项保留在后台栏供手动重试。

| DB 状态 | 卡片与面板 | 父模型 |
|---|---|---|
| `running` | 运行中，计时、最近动作、可单独终止 | 仅派发句柄 |
| `completed` | 已完成，固定耗时，结果可回看 | 最终答案，忙时同步或空闲唤醒 |
| `failed` | 失败，保留过程与原因，提示可让主 Agent 重新派发 | 安全错误，同成功路径 |
| `cancelled` | 已终止，保留已完成步骤 | 下一用户 Run 静默回执 |
| `interrupted` | 已中断，说明服务失联或重启，不假装恢复执行 | 下一用户 Run 静默回执 |

加载中给出占位；暂无输出显示「已分配任务，正在等待第一条回复。」加载超时保留可用内容，提供「重试」。断网保留已读内容，从连续游标恢复，自动恢复失败提供「重新连接」。404 提示「记录已删除或你没有查看权限。」并可关闭。终止期间两个入口共享「终止中…」防连点，503 显示「尚未确认任务已停止」并提供「重试终止」，按服务端状态校准。重试加载、重连和重试终止都不重新执行任务；有副作用的重派须经主会话明确发起。

## 8. 建议文件树

```text
backend/server/
├── agent/
│   ├── subagent.py                      # 新：子执行、上下文裁剪、可见事件与资源释放
│   ├── tasks.py                         # 立即登记、属主取消、按来源回收与漏唤醒补偿
│   ├── runner.py、run_start.py、run_control.py  # 注入运行参数、启动领取、显式停止与删会话
│   ├── run_context.py、context.py、compaction.py # before_request 领取、格式化、压缩
│   └── events.py、run_stream.py         # 父回执事件，复用游标及重放约定
├── tools/
│   ├── sub_agent.py、file_versions.py   # 新：工具契约、执行者版本与读写规则
│   ├── builtin.py、dispatcher.py、codemode/tool.py # 注册、嵌套授权、执行域与清理
│   └── read.py、write.py、edit.py、bash.py # 版本化文件操作、受管命令
├── local/workspace.py、sandbox/workspace.py # 真路径、锁内条件写、受管进程回收
├── db/
│   ├── subagent_events.py               # 新：有序追加、范围读取、级联清理
│   └── models.py、tasks.py、messages.py、sessions.py # ORM、额度、领取事务、删除
├── api/routes/tasks.py、api/schemas/tasks.py # 只读详情与子 SSE
├── api/app.py、liveness.py              # 生命周期与分批补偿
└── tests/test_subagent.py、test_file_versions.py、test_background_tasks.py、test_task_instances.py
frontend/src/
├── lib/{types,api,chat-state}.ts         # 任务、游标、通知和历史归并
└── features/chat/
    ├── SubAgentTaskCard.tsx、SubAgentPanel.tsx # 新：独立卡片与只读悬浮块
    ├── ChatPage.tsx、MessageList.tsx、ToolCallCard.tsx、Composer.tsx、BackgroundTasksBar.tsx
    └── useSessionManager.ts、subagent-ui.test.tsx # 会话同步、取消与交互测试
```

## 9. 验收与风险

- [ ] 双模式派发：阻塞子模型首帧，父已收到 `backgrounded` 且能继续工具批；瞬时完成也只有一条任务、一条占位。无新增侧栏会话、子 Run 或 A2A 请求；子模型看不到父历史，父模型看不到子过程，任何通道都无私有推理。
- [ ] 额度与隔离：并发派发、跨 Run 及跨实例竞争均不突破 4/8；主 Agent 达 30 轮 / 子 Agent 达 20 轮仍要求工具时按上限收敛（子超轮仅该子失败）。顶层、`tools`、`tools_sync` 和伪造桥请求均不能突破深度或授权；唤醒 Run 不能续派。
- [ ] 用可控屏障覆盖并行、串行、无压缩档案、压缩开启、末轮直接结束及跨 Run 迟到。断言每个工具协议批完整、同一安全点一组回执、DB 消息与内存序号一致，无重复唤醒；混入普通后台和静默任务不误领。
- [ ] 用户启动、自动唤醒、忙时领取、双实例回调并发，注入提交失败、提交后崩溃、通知丢失，验证每个终局只写入一份父历史；静默行等用户，成功/失败可补偿，熔断后不自动重启。
- [ ] 父自然结束后子继续；显式停止本轮时级联取消本轮所有存活后台任务（含 `sub_agent`/`bash`/`codemode`/`a2a_call_agent`）且不误停旧 Run 任务，返回 `cascade_cancel` 摘要；验证全部取消提示、部分未取消警告与三类卡片显示「随主任务停止已级联终止」；单停、重复取消、登记中取消、失联恢复、删会话及重启均无游离受管进程、迟写、悬空历史或伪终局。取消无法确认返回 503。
- [ ] 两执行者（含跨实例共享 Redis）同读后竞争写只有一个成功；覆盖未读、片段外变更、换行与原始字节、删除再创建、别名/逃逸、新建冲突、写后续改、并发脚本与旧基线，以及 Redis 锁故障时 fail-closed 拒写。
- [ ] A 读到 V1，B 写入 V2，A 在同一批请求重读和覆盖。即使重读先执行，覆盖仍被拒绝，磁盘保留 V2；A 看到 V2 后再做的新决定才允许提交。
- [ ] 卡片和后台栏可开同一浮层，主会话不跳转、不挤压；五态、断网补帧、切换、刷新历史、终止失败重试、键盘及越权 404 均可验证。回归 A2A 跳转、普通工具 5 秒接管及原有唤醒（同步更新原 `test_pre_vs_post_background_run_cancel` 为级联取消预期）。
- [ ] 实施时后端行为变化均在 `backend/server/tests/` 写 pytest，每例上方注释场景及预期；SQLite/FakeRedis 适配仅在测试层。前端用 Vitest 覆盖状态与交互，真实 MySQL、Redis 和 OpenSandbox 验证并发与停机。

上线前重点验证：Redis 分布式文件锁续期与超时拒写、远端命令可追踪且能自停、长输出对 MySQL `TEXT` 及上下文的影响。监测登记耗时、未投递最老等待时间、取消确认超时和文件冲突次数，日志只带关联 ID 与原因，不写对话正文。先完成手工 DDL 与全实例兼容部署，再开放派发，避免旧实例抢领或绕过文件保护。
