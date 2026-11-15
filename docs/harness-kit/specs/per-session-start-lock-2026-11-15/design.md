# Per-Session 启动锁设计

日期:2026-11-15 | 状态:已对齐,待实现

## 1. 目标与非目标

### 目标

- 把 `RunManager.start_run` 的管理器级全局锁改为 per-session 锁:同一 session 的启动过程(校验→沙箱→同步→建 run→登记)继续串行,不同 session 的启动过程可并行,不再互相排队。
- 保持现有用户可见语义逐条不变:同 session 并发启动时,后到者等待先行者完成登记后得到 `RunConflict`(路由转 409);先行者启动失败时,后到者能接手完整重试。
- 锁表有界:锁对象在无人持有、无人等待时回收,长期运行不随历史 session 数累积。

### 非目标

- 不修改 run 执行期的并发模型:`agent_loop` 本就在后台 task 中无锁并行,本次只动启动阶段。
- 不处理删除 session 与 `start_run` 的竞态(删除接口不参与这把锁,该竞态在当前全局锁下同样存在,见 §8;单独议题)。
- 不改 `RunState.finish_lock`(per-run 终局锁)、`cancel/subscribe/_execute` 的任何逻辑。
- 不给 `SandboxManager` 加内锁:同 session 的 `ensure` 由本锁串行,唯一调用点就是 `start_run`。
- 不解决多进程/多 worker 部署:锁仍是进程内 `asyncio.Lock`,单进程假设不变(跨进程仅有 DB running 检查,原样保留)。
- 不给启动锁加超时:同 session 后到者的等待时长即先行者的准备时长,与现状一致;不同 session 不受影响。

## 2. 现状与问题

`RunManager.__init__` 建一把全局锁,`start_run` 全程在锁内:

```python
self._lock = asyncio.Lock()

async def start_run(self, ...):
    async with self._lock:
        # 校验/串行检查 → ensure 沙箱 → 同步 skills/AGENTS.md → 拼装
        # → (新 session)before_session_start hook → 建 session/run → 登记 → create_task
        return out_session_id, run.id
```

引入时临界区只有 DB 查询与本地扫描(毫秒级),全局串行无感;之后沙箱 ensure、skills 对象存储同步、AGENTS.md 同步、hook 陆续加进同一临界区,单次启动可达秒级,导致**任意用户开新 run 都要排前一个无关用户的启动队**,形成队头阻塞。真正的业务不变量只有 session 级(同一 session 同时至多一个 running run,不同 session 应并行),全局粒度是实现放大。

## 3. 核心决策

| 主题 | 决策 |
| --- | --- |
| 锁粒度 | 按 `session_id` 一把锁;锁 key 只含 session_id,不拼 user/agent(资源身份就是 session,错配请求进来快速 404,不该占另一把锁) |
| 临界区范围 | 整段启动过程,不缩到只罩登记段:`SandboxManager.ensure` 自身有同 session 的"查 `_handles`→await 建→回填"竞态,skills 同步写同 session workspace,都需罩住 |
| 同 session 等待语义 | 保留"等待后重新校验":后到者在锁上等,先行者成功则它校验得 409,先行者失败则它完整重试一遍(与现状等价,只缩小等待范围) |
| 新 session | 预生成 id 后走同一取锁路径(随机 id 天然无争用,统一代码不留特例口子) |
| 锁表回收 | 引用计数:取锁引用在 `acquire` 之前 +1(等待者也计数),归零且表内仍是同一把锁才删除 |
| 锁的创建/回收原子性 | 取锁/还引用两个辅助操作内部无 `await`,在事件循环内天然原子,不再套全局小锁 |
| 失败/取消 | 锁的释放由 `async with` 保证;引用归还放外层 `finally`,等待中被取消(未拿到锁)也归还引用 |
| 删除 session 竞态 | 本次不处理(见 §8),不因换锁而引入或加重 |

## 4. 架构

```mermaid
graph LR
    subgraph rm ["RunManager"]
        shell["start_run 薄外壳<br/>定 key → 取引用 → async with → 还引用"]
        body["_start_run_locked<br/>现有函数体(校验/沙箱/同步/hook/建 run/登记)"]
        table[("锁表 _start_locks<br/>+ 引用计数 _start_lock_refs")]
    end
    shell --> table
    shell --> body
    body --> sbx["SandboxManager.ensure<br/>(同 session 被串行,跨 session 并行)"]
    body --> db[("DB: sessions/runs/messages")]
    body --> task["create_task(_execute)<br/>锁外执行,不变"]
```

跨 session 并行后的共享状态已核查:`SandboxManager._handles` 按 session 分键、workspace 按 session 分目录、消息 `seq` 按 session 取 max、AGENTS.md 下行只读(回写 CAS 在无锁执行期本就并发)、`_runs/_active_by_session` 的单次字典赋值在事件循环内不被打断。无需新增其他锁。

## 5. 时序

### 5.1 不同 session 并行启动

```mermaid
sequenceDiagram
    participant A as 请求 A(session-1)
    participant B as 请求 B(session-2)
    participant L as 锁表
    A->>L: retain(session-1) → 锁 L1,acquire 成功
    B->>L: retain(session-2) → 锁 L2,acquire 成功
    par 并行准备
        A->>A: 沙箱/skills/建 run(慢)
    and
        B->>B: 沙箱/skills/建 run(慢)
    end
    A->>L: 释放 L1,refs→0 删表
    B->>L: 释放 L2,refs→0 删表
```

### 5.2 同 session:等待、409 与失败接手

```mermaid
sequenceDiagram
    participant A as 请求 A(session-S)
    participant B as 请求 B(session-S)
    participant L as 锁表
    A->>L: retain(S) refs=1,acquire 成功
    B->>L: retain(S) refs=2,在同一把锁上等待
    alt A 准备成功并登记 run
        A->>L: 释放,refs→1(不删表)
        B->>L: acquire 成功,校验见 active/DB running
        B-->>B: RunConflict(409)
        B->>L: 释放,refs→0 删表
    else A 准备失败(如 RunSetupFailed)
        A->>L: 释放,refs→1
        B->>L: acquire 成功,完整重走准备并成功
        B->>L: 释放,refs→0 删表
    end
```

删除锁的竞态说明:A 在 t3 释放时若直接删表,B 还持旧锁引用在等待,C 会新建第二把锁与被唤醒的 B 并发进入。引用计数保证"有人持有或等待"时计数非零、不删表,从根本上关掉该窗口。

## 6. 实现要点

`RunManager.__init__` 替换锁字段:

```python
self._start_locks: dict[str, asyncio.Lock] = {}
self._start_lock_refs: dict[str, int] = {}
```

两个同步辅助(无 `await`):

```python
def _retain_start_lock(self, session_id: str) -> asyncio.Lock:
    lock = self._start_locks.get(session_id)
    if lock is None:
        lock = asyncio.Lock()
        self._start_locks[session_id] = lock
        self._start_lock_refs[session_id] = 0
    self._start_lock_refs[session_id] += 1
    return lock

def _release_start_lock(self, session_id: str, lock: asyncio.Lock) -> None:
    refs = self._start_lock_refs[session_id] - 1
    if refs > 0:
        self._start_lock_refs[session_id] = refs
        return
    del self._start_lock_refs[session_id]
    if self._start_locks.get(session_id) is lock:
        del self._start_locks[session_id]
```

`start_run` 拆为薄外壳 + `_start_run_locked`(现有函数体整体迁入,只删 `async with self._lock` 一层与内部两处 `out_session_id` 赋值,改为入参):

```python
async def start_run(self, user_id, agent_id, session_id, content):
    # 锁 key 进锁前定:已有 session 用传入 id,新 session 预生成 id(现有逻辑本就预生成)
    out_session_id = session_id if session_id is not None else ChatSession.new_id()
    lock = self._retain_start_lock(out_session_id)
    try:
        async with lock:
            return await self._start_run_locked(
                user_id=user_id, agent_id=agent_id,
                session_id=session_id,          # 原始入参:None 与否决定新建/续发分支
                out_session_id=out_session_id,  # 锁 key,兼沙箱/落库的稳定身份
                content=content,
            )
    finally:
        # acquire 等待中被取消时锁未到手,也必须还引用,故放外层 finally 而非 async with 内
        self._release_start_lock(out_session_id, lock)
```

不变量:

- 同一 `session_id` 的任一时刻,至多一个协程在 `_start_run_locked` 内。
- 任意 `start_run` 返回/抛错/被取消后,其引用必归还;全部启动结束后 `_start_locks` 与 `_start_lock_refs` 均为空。
- `_start_run_locked` 的出口仍只有登记 `_runs/_active_by_session` 并 `create_task` 后返回;`_execute` 不持任何启动锁。

## 7. 拟定文件树

```text
backend/server/
├── agent/runner.py        # 修改:删全局 _lock;加锁表+refs+两个辅助;start_run 拆外壳与 _start_run_locked(函数体整体迁入)
└── tests/test_runner.py   # 修改:_setup 加 sandbox_manager 注入;新增门控假 sandbox manager 与三个并发用例
docs/harness-kit/specs/per-session-start-lock-2026-11-15/design.md  # 本文
```

无 DB、API、前端、sandbox/skills 模块变更。

## 8. 验收标准

- [ ] 不同 session 并行:假 sandbox manager 门控下,第一个新 session 卡在 `ensure` 时,第二个新 session 的 `ensure` 能进入并完成启动;放行后两者都成功且 session_id 不同。
- [ ] 同 session 串行:已有 session 上第一个启动卡在 `ensure` 时,第二个启动不进 `ensure`;放行后第一个正常启动并运行,第二个得 `RunConflict`,且 `ensure` 总调用次数为 1。
- [ ] 失败接手:同 session 第一个启动在 `ensure` 抛错得 `RunSetupFailed`,等待中的第二个启动随后拿到锁并成功;全程无死锁。
- [ ] 锁表不泄漏:上述用例结束后 `_start_locks` 与 `_start_lock_refs` 均为空;等待中取消一个启动后,其引用同样归还(可加用例覆盖)。
- [ ] 既有语义不回归:`test_same_session_conflict` 等现有 runner 用例与全量 pytest 绿;新 session 的 `before_session_start` 仍只触发一次(hook spec 的用例继续绿)。
- [ ] 新增/修改测试按仓库规范带意图注释。

## 9. 风险点

| 风险 | 影响 | 对策 |
| --- | --- | --- |
| 锁表回收实现有误(提前删表) | 同 session 两把锁并存,串行失效且难复现 | 引用计数(等待者先计数)+ §8 的串行与泄漏用例双向覆盖 |
| 全局锁曾是意外的启动限流 | 改后多 session 可同时建沙箱/拉对象存储,可能撞 provider 配额或本机资源上限 | 本次不加限流;上线后观察沙箱创建并发,如需限流另加独立信号量罩 `ensure`,不回退全局锁 |
| 同 session 后到者仍等先行者全程准备 | 慢沙箱时第二个请求等数秒才得 409(与现状一致,非回归) | 接受;前端本就禁重复发送 |
| 删除 session 与启动中 session 的既有竞态 | 删除后仍可能有 run 在已删 session 上启动(僵尸 run) | 本次明确不处理:该竞态在全局锁下已存在(删除不拿锁);将来把删除编排收进 RunManager 并复用同一把 per-session 锁时一并解决 |
| 锁对象跨事件循环残留 | 测试多 loop 场景下旧锁被复用报错 | 引用计数保证用完删表,管理器内不残留锁对象;RunManager 本就按 app/测试独立构造 |
