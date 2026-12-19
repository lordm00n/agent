# Manager 全景：RunManager、SandboxManager 与 useSessionManager

> 现状说明（as-is）。全仓以 Manager 命名的自有组件只有三个：后端两个类 + 前端一个 hook。
> 沙箱总体架构见 [sandbox-architecture.md](sandbox-architecture.md)，本文只讲 Manager 的职责、状态与边界。

## 1. 清单与关系

| 组件 | 位置 | 管什么 | 键 | 状态寿命 |
|---|---|---|---|---|
| `RunManager` | `backend/server/agent/runner.py:86` | 活着的 run：启动编排、后台执行、事件订阅、取消、终局 | `run_id`（兼 `session_id → run_id`） | 进程内，run 终局即摘除 |
| `SandboxManager` | `backend/server/sandbox/manager.py:30` | session 的沙箱句柄：复用、重连、重建 | `session_id` | 进程内缓存；沙箱与目录可跨进程/重建存活 |
| `useSessionManager` | `frontend/src/features/chat/useSessionManager.ts:32` | 对话页 UI 状态：列表、草稿、详情缓存、SSE 订阅 | 前端 `sessionId` / `runId` | React 组件树内，刷新即重建 |

不计入：测试里的
`FailingManager`（fake）、`RedisSessionStore`（登录会话存储，命名是
Store 不是 Manager，且与聊天 session 不是一回事，见 §5）。

```mermaid
flowchart LR
    subgraph fe["前端"]
        UI["ChatPage"] --> USM["useSessionManager<br/>UI 状态/草稿/订阅表"]
    end
    subgraph be["后端（单进程）"]
        RT["api/routes/sessions.py<br/>协议层：状态码/SSE 转发"]
        RM["RunManager<br/>app.state.run_manager"]
        SM["SandboxManager"]
        LOOP["agent_loop + ToolDispatcher<br/>（非 Manager，RunManager 调用）"]
        STORES["db stores<br/>sessions/messages/skills/sandboxes"]
        RT --> RM
        RM --> SM
        RM --> LOOP
        RM --> STORES
    end
    USM -->|"HTTP startRun / SSE / cancel"| RT
    SM --> OSB["OpenSandbox Server 或本地目录"]
    STORES --> MYSQL[("MySQL")]
```

装配点：`api/app.py:create_app` 把 `RunManager` 挂在 `app.state.run_manager`（进程内单例），
路由层只经它发起/订阅/取消 run；`SandboxManager` 由 `RunManager.__init__` 持有，
不单独挂 app.state，外部只能经注入替换（测试）。

## 2. RunManager：管「活着的 run」

定位一句话：**把 agent 执行从 HTTP 请求上摘下来**。请求只负责触发和订阅，
run 在后台 `asyncio.Task` 里跑；DB 管已终局的 run，RunManager 只管运行中的那一份状态。

### 2.1 状态

```python
self._runs: dict[run_id, RunState]            # 活跃 run 注册表
self._active_by_session: dict[session_id, run_id]  # 同 session 串行约束
self._lock: asyncio.Lock                      # start_run 全程串行（见 §2.3）
```

`RunState`（每个活跃 run 一份）关键字段：

| 字段 | 用途 |
|---|---|
| `task` | 后台执行 task（`_execute`），cancel 的作用对象 |
| `buffer` + `condition` | 带 seq（从 1 递增）的事件缓冲，支撑断线重放 |
| `seqs` | 与 loop 的 messages 平行，记录每条消息的 DB seq（压缩对齐用） |
| `boundary_seq` / `summary` / `compaction_created_at` | 上下文压缩检查点状态 |
| `registry` | 本 run 现建的工具 registry（绑该 session 沙箱 + catalog 快照） |
| `agents_md_*` | 本 run 的沙箱 workspace 与 AGENTS.md 同步基线/远程 hash（终局回写用） |
| `finish_lock` / `finished` / `final_status` | 终局幂等：第一个终局者胜 |

### 2.2 对外接口（路由层实际调用面）

| 方法 | 调用方 | 语义 |
|---|---|---|
| `start_run(user_id, agent_id, session_id, content)` | `POST /agents/{id}/runs` | 编排 §2.3 全流程，返回 `(session_id, run_id)` |
| `subscribe(run_id, after_seq)` | SSE 路由 | 先重放 buffer 中 `seq > after_seq`，再转实时；不在册且 DB 已终局则合成终局事件 |
| `cancel(user_id, run_id)` | `POST /runs/{id}/cancel` | 取消 task 并等终局落定；已终局幂等返回 DB 状态 |
| `cancel_and_wait(...)` | `DELETE /sessions/{id}` | 与 cancel 同语义，单独命名供删 session 前收尾 |

异常契约：`RunNotFound` → 404，`RunConflict` → 409（同 session 已有 running run），
`RunSetupFailed` → 503（沙箱/同步失败）。

### 2.3 start_run 编排（全部在 `_lock` 内串行）

1. **校验**：agent 存在；已有 session 验归属与 agent 一致；同 session 无活跃/DB running run；
   新 session 预生成 `session_id`（沙箱 ensure 需要它作稳定身份）。
2. **准备**（失败即 `RunSetupFailed`，不建任何正式记录、不调模型）：
   读 `sandbox_bindings` 旧句柄 → `SandboxManager.ensure()` → 回写 binding →
   `sync_skills` 注入并回写 skill 状态 → 扫描 catalog → `sync_agents_md_down`。
3. **落库与启动**：展开 `/skill:` → 建 session/run/首条消息 → 拼 system
   （AGENTS.md + skills 段）→ `build_registry(workspace, catalog)` →
   登记 `_runs`/`_active_by_session` → `create_task(_execute)`。

注意 `_lock` 覆盖的是**启动编排**（含沙箱 ensure 与 skills 同步这类慢 IO），
所以同一时刻只能有一个 run 在启动；run 真正执行起来后不在锁内，多 run 可并发跑。

### 2.4 执行、订阅与终局

`subscribe(run_id, after_seq)` 只关注**单个 run 的事件消费进度**：订阅者已读到第几条、
后面有没有新事件、run 是否已经终局。它存在的核心目的，是把 run 的执行寿命与单条
HTTP/SSE 连接的寿命解耦——run 在后台 task 里跑，连接只是可断开、可重连的观察者：

| 订阅时机 | 行为 |
|---|---|
| run 仍在 `_runs` 注册表 | 先重放 `buffer` 中 `seq > after_seq` 的事件，再经 `condition` 等待并实时产出新事件 |
| run 已终局并被摘除 | 查 DB 合成**一个**终局事件（done/cancelled/error）后结束，不重放过程事件 |
| run 不存在 | 抛 `RunNotFound` |

为什么需要这套机制，而不是把输出直接绑定在发起请求的连接上：

- **run 是长任务且增量产出**：文本增量、工具进度、压缩事件需要实时推送，而不是等终局一次性返回。
- **连接不可靠、run 不能跟着死**：刷新、切 tab、断网只关掉订阅生成器，后台 task 不受影响。
- **晚到者要能补课**：事件在入 buffer 时编号（per-run 的事件 seq，与 DB 消息 seq 是两套编号），
  每个订阅者自带游标 `after_seq`；共享 buffer + 独立游标实现“先重放错过的，再转实时”。
  普通的每订阅者队列做不到这一点——晚订阅的人收不到加入前的事件。
- **终局要有确定信号**：订阅者读完 buffer 尾部的终局事件即关流；来晚了也有 DB 合成终局，
  前端不会永远停在“流式中”假状态。

`subscribe` 不做的事：不生产事件（`_execute`/`_publish` 负责）、不断言取消（断开订阅 ≠ 取消 run）、
不落库（终局后前端以 session 详情接口为准）、不做 SSE 编码/心跳/鉴权（路由层负责）。
代价是 buffer 只在进程内存中：进程重启后运行中的 run 直接按 `interrupted` 处理，不续跑。

- `_execute` 消费 `agent_loop`，回调做三件事：`_persist_message` 逐条落库并回填 seq、
  `_before_request` 超阈值时生成摘要并改写上下文（压缩）、`_publish` 给事件编号入 buffer。
- 订阅者断开只注销自己的游标，不影响后台 task；刷新后按 `after_seq` 重放，
  这是“关页面 run 不丢、回来能续看”的实现基础。
- `_finish_and_publish` 在 `finish_lock` + DB 条件更新下保证第一终局者胜：
  先回写 AGENTS.md（在摘注册表前，避免下一 run 抢跑），再翻 run 状态、
  发终局事件，最后从 `_runs`/`_active_by_session` 摘除。此后新订阅走 DB 合成终局。

### 2.5 不归它管

- 沙箱的创建/重连细节：只调 `SandboxManager.ensure()`，且 **run 终局不 release 沙箱**。
- 工具执行规则：在 `agent_loop`/`ToolDispatcher`，它只负责把 per-run registry 递进去。
- SQL：全部经 `db/` 下的 store 函数，它只编排事务边界。

## 3. SandboxManager：管 session 的沙箱句柄

定位一句话：**`session_id` 是稳定身份，`provider_sandbox_id` 只是可变句柄**——
它负责让“这个 session 现在对应哪台沙箱”这件事永远有答案。

### 3.1 状态与产物

```python
self._settings          # 沙箱相关配置（镜像、根目录、超时…）
self._factory           # 可注入的 async 工厂（测试/本地模式用）；None = 走 OpenSandbox
self._handles: dict[session_id, SandboxHandle]
```

产物 `SandboxHandle` 是进程内打包对象：`session_id`、`provider_sandbox_id`、
`host_path`（宿主机长期目录）、`workspace`（已绑后端的 `SandboxWorkspace` 窄接口）、
`sandbox`（原始 SDK 实例，本地模拟为 `None`）。
详见 [sandbox-architecture.md §4](sandbox-architecture.md)。

### 3.2 ensure：取或建入口，不是纯查询

`ensure(session_id, user_id, agent_id, provider_sandbox_id)` 的语义是
**“保证调用返回时这个 session 有沙箱可用”**（类似 `get_or_create`）：先找可复用的，
没有就当场重连或新建。真实模式由 OpenSandbox 在其主机创建目录，Agent 只传挂载参数。只可能有两种结果：
返回 `SandboxHandle`，或抛 `SandboxUnavailable`，没有“查不到”这个返回值。

| 条件 | 行为 |
|---|---|
| `_handles` 命中 | 挂载和 provider 一致且真实客户端通过健康检查时复用 |
| 未命中、有旧 `provider_sandbox_id` | `Sandbox.connect` + `is_healthy`；失败/不健康只打 warning，落到重建 |
| 未命中、无旧句柄或重连失败 | `Sandbox.create`：固定镜像、idle timeout、session metadata、只挂 `sessions/<session_id>` 子目录到 `/workspace` |

参数语义：`session_id` 是缓存键与稳定身份；`provider_sandbox_id` 是 RunManager 从 DB
`sandbox_bindings` 读出的该 session 旧句柄，可为 `None`；`user_id`/`agent_id` 只作为
沙箱 metadata 打标（便于对账找回），不参与鉴权与复用判定。
`host_path_for()` 先做防逃逸校验（含 `/`、`\`、`.`、`..` 的 session_id 直接抛
`SandboxUnavailable`）；创建失败统一包装为 `SandboxUnavailable`，由 RunManager
转成 `RunSetupFailed`——禁止回退本地执行。

### 3.3 可复用的标准

复用判定不是“有没有空闲沙箱”，而是 **session 身份相同 + 旧句柄仍有效**：

| 层 | 标准 | 失效时 |
|---|---|---|
| 进程内缓存 | 绑定未变化且 `is_healthy()` 为真 | 旧客户端移出缓存，优先使用 DB 中的新 provider ID |
| 跨进程/缓存未命中 | 该 session 的挂载路径匹配，`Sandbox.connect` 且 `is_healthy()` 为真 | 实例不存在、连接失败或不健康则新建 |

两层都不满足时的“新建”按同一 `host_path` 重挂：此时复用的是**工作区文件**，
不是原来的计算实例——这是理解生命周期的关键区分（实例可换，目录不变）。

### 3.4 跨 session 边界：不共享、无沙箱池

一个沙箱不能被不同 session 复用，系统里没有空闲池概念：

- 缓存以 `session_id` 为键，session B 永远命中不了 session A 的 handle；
- 每个 session 有独立宿主机目录 `sessions/<session_id>`，创建时只挂自己那一份到 `/workspace`；
- DB 中 `session_id` 是 `sandbox_bindings` 主键、`provider_sandbox_id` 唯一，
  同一实例不能同时绑定两个 session。

结果：同 session 的多个 run 复用同一沙箱；同用户/同 Agent 的不同 session 各建各的。
实现 caveat：`SandboxManager` 本身不校验传入的 `provider_sandbox_id` 是否真属于该 session，
它信任调用方；系统路径下 RunManager 只传该 session 自己的绑定，DB 唯一约束再兜一层。
脱离 RunManager 手工把 A 的 provider id 传给 B，代码会连上 A 的实例并贴上 B 的标签——不支持的用法。

### 3.5 数量增长与回收

沙箱按 **session** 分配，不按 run/消息分配。进程内缓存上限不限制远端沙箱数量：

| 资源 | 增长方式 | 当前回收方式 |
|---|---|---|
| 沙箱计算实例 | 每个新 session 首次 run 创建一个 | 预期靠 OpenSandbox 服务端 timeout（默认 1800s）回收 |
| `SandboxHandle` 缓存 | 每个进程默认最多 128 项 | LRU 和空闲淘汰；在用客户端归还后才关闭 |
| 宿主机 session 目录 | 每个 session 一个 | **长期保留**：删 session 只清 DB 行，不删目录（设计即如此） |

### 3.6 模式选择（在 RunManager 构造时定死）

| 优先级 | 条件 | 结果 |
|---|---|---|
| 1 | 注入了 `sandbox_manager` | 用注入的（测试） |
| 2 | `SANDBOX_LOCAL_SIMULATION=true` | `local_sandbox_manager` 在 `WORKSPACE_ROOT/.sandbox-sessions` 模拟，每 session 一个子目录 |
| 3 | 默认 | 真实 OpenSandbox，`localhost` 也一样；缺少 `OPEN_SANDBOX_DOMAIN` 则启动失败 |

### 3.7 本地模式的“复用”：只剩 handle 与目录

本地模式仍走同一个 `ensure`，所以缓存层复用成立（同进程、同 manager、同 session 命中同一 handle）。
但 factory 只做一件事：给 session 建/开一个子目录，包装成 `LocalWorkspaceBackend`，
provider id 是伪造的 `local-<session_id>`。**没有可 connect、可验活的计算实例**：

| 层级 | 本地模式 |
|---|---|
| `SandboxHandle` 对象 | 复用（进程内缓存） |
| 工作区目录与文件 | 复用（换 manager/进程重启后指向同一目录，文件还在） |
| 沙箱计算实例 | 不存在此概念，无重连/健康检查 |
| 命令进程 | 每次 `bash` 在本地目录新起子进程，不复用 |
| 后台进程 | 只被创建它的那个 `LocalWorkspaceBackend` 对象跟踪，换 manager 后句柄状态不延续 |

### 3.8 持久化边界

SandboxManager 本身**不碰 DB**：读旧句柄、回写 binding 都是 RunManager 经
`db/sandboxes.py` 做的。Agent 通过 SDK 发送 `host.path` 与 `subPath=sessions/<session_id>`，
不直接访问 OpenSandbox 的磁盘。进程重启后靠 DB 里的 provider_id 重连或重建，
靠同一 `host_path` 重挂恢复文件。详见[部署说明](sandbox-multi-instance.md)。

### 3.9 release：只释放客户端

挂载配置变化时，`release(session_id)` 移出缓存，最后一个使用者归还后关闭客户端。沙箱计算实例的实际回收靠
OpenSandbox 服务端 idle timeout（默认 1800s）；宿主机目录长期保留待下次重挂，
binding 行随 session 删除由 DB 侧清理。

## 4. 两个后端 Manager 的分工对照

| 维度 | RunManager | SandboxManager |
|---|---|---|
| 管理对象 | run（一次模型执行） | sandbox（一个 session 的计算实例+工作区） |
| 键 | `run_id` | `session_id` |
| 一对多关系 | 一个 session 同时只许一个活跃 run，历史 run 在 DB | 一个 session 一个句柄，run 换了沙箱不换（除非重建换 provider id） |
| 生命周期终点 | 终局落库后立即摘除 | 客户端按容量、空闲和停机回收，实例随服务端 timeout 回收，目录长期保留，binding 随 session 删除清理 |
| 失败语义 | 三类异常映射 404/409/503 | 只抛 `SandboxUnavailable`，由上层收敛 |
| 并发控制 | 按 session 互斥启动，独立任务收尾 | 同进程按 session 串行 `ensure`，跨实例靠 RunManager 的会话锁 |
| 持久化 | 经 stores 全量落库（run/消息/检查点/绑定） | 不落库，只留内存缓存与宿主机目录 |

## 5. useSessionManager：前端的同名不同物

React hook（非类），`ChatPage` 的唯一状态入口，与后端两个 Manager 没有代码关系，
只是名字撞了。它管四件事：

- **列表与草稿**：后端 session 列表（状态图标以后端 run 状态为准）与未落库的本地
  草稿会话并存；草稿首发时从响应头 `X-Session-Id`/`X-Run-Id` 原地换成真实 id。
- **详情缓存**：打开 session 时拉详情、按 run 历史重建 entries；终局后刷新以 DB 为准，
  不在本地猜状态。
- **订阅表**：`runId → AbortController`、`sessionId → runId` 两个 ref 表管理 SSE 订阅；
  正在跑的 run 打开时从 seq 0 重放续看。
- **动作收口**：`send`/`stop`/`removeConversation`/`openSession` 全走这里，
  `ChatPage` 只拼布局。

关键边界：本地 `abort()` 只断自己的订阅，**不等于取消 run**（后端 task 照跑）；
停止必须走 `cancelRun` 接口落到后端 `RunManager.cancel`。删会话时先 abort 本地订阅，
后端 run 由 DELETE 接口负责取消。

术语消歧（三个 “session” 不是一回事）：

| 名字 | 指什么 | 管辖 |
|---|---|---|
| 聊天 session（`ChatSession`） | 用户与某个 Agent 的一段对话 | RunManager / SandboxManager 都以它为键 |
| 登录 session | JWT + Redis 白名单里的登录态 | `RedisSessionStore`（`app.state.sessions`），与本文 Manager 无关 |
| 前端草稿 session | 未落库的本地会话占位 | useSessionManager，首发后绑定为聊天 session |

## 6. 已知现状

- 沙箱客户端缓存不跨进程。跨实例启动用 Redis 会话锁协调，工作区文件由 OpenSandbox 的挂载提供。
- 沙箱目录不随实例超时而删除，存储容量和历史目录清理由部署方管理。
