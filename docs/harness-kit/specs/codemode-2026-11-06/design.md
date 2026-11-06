# Codemode 工具设计

日期:2026-11-06 | 状态:已对齐(harness-brainstorm 产出,待实现)

## 1. 目标与非目标

### 目标

- 新增 `codemode` 工具:模型写 Python 代码,在当前 session 沙箱内编排调用本 run 的其他 tools,一次完成多步、并发、过滤/聚合类任务。
- codemode 是"干净的"编排工具:只负责用代码方式调用 tools;与现有 tools **并存**,模型可直接调用单个 tool,也可写代码编排。
- 嵌套调用与 LLM 直接调用走同一分发路径:`ToolDispatcher.dispatch()`(结构化 `ToolOutcome`)完成查表、参数校验、sequential 串行锁与异常收敛。
- 模型可按调用点自选形态:`tools.*` 为异步调用(可 `await`、`asyncio.gather` 并发),`tools_sync.*` 为同步阻塞调用,签名与返回值一致。
- 工具的 Python 类型声明由 JSON Schema 自动生成;沙箱运行时(`runner.py`)仅依赖 Python 标准库。

### 非目标

- 不做 deferred / tool_search / `only` 模式:不隐藏其他 tools、不改变直接调用的 schemas 集合(那是 defer 加载的范畴,另行立项)。
- codemode 不可递归:沙箱内可调用集合排除 `codemode` 自身。
- 不做跨 codemode 调用的持久化状态(无 pi 式 `store`/`load`);脚本变量只活在单次执行内。
- 不为嵌套调用发独立的 ToolStart/ToolEnd 事件,不落库嵌套调用消息;前端无改动。
- `output_schema` 只用于生成声明,不做运行时返回值校验(与 pi/Codex 一致)。
- 不给沙箱脚本做 import 黑/白名单:与 `bash` 同一信任边界(见 §2)。
- 不改存量表、不改 LLM 直接工具调用协议与消息落库契约;无 DB 变更。

## 2. 核心决策

| 主题 | 决策 |
|---|---|
| 执行位置 | 模型 Python 代码在 session 沙箱内由 `python3` 执行;宿主不执行模型代码,禁止回退宿主机本地运行脚本 |
| 反向桥 | WebSocket:沙箱内 runner 起 WS server,宿主经 `SandboxWorkspace.endpoint(port)` 主动连入;协议与传输分离,帧格式见 §6 |
| 分发路径 | 每个嵌套调用都回宿主 `ToolDispatcher.dispatch()`;codemode 不复制工具实现 |
| 并存关系 | 直接 tools 保留在 LLM schemas 中;`codemode` 描述内嵌其他 tools 的 Python 声明 |
| 脚本外壳 | 异步函数体:顶层 `await` 与 `return` 可用,模型不写入口函数、不调 `asyncio.run()`;可直接用 `tools`/`tools_sync`/`asyncio`/`print` |
| 调用形态 | `tools.*` 异步 + `tools_sync.*` 同步双命名空间,共用同一条桥;并发靠 `asyncio.gather(tools.*)` |
| 签名形式 | 显式关键字参数(仅限关键字);`Tool` 新增可选 `output_schema`,与 `parameters` 并列为单一事实源 |
| 失败语义 | 嵌套 tool 失败在脚本内抛 `ToolError`;未捕获则脚本终止,返回部分输出 + traceback |
| 执行上限 | codemode 独立硬超时默认 60s,`timeout_seconds` 参数可覆盖(1–300);单嵌套 tool 的自身限制不变 |
| 输出上限 | print 输出与 return 值各 64KB:输出超出截断加标记;return 的 JSON 超出则报错,提示先 `tools.write` 落文件 |
| 信任边界 | 脚本与 `bash` 同级(同在 session 沙箱内),不做二次限制;`tools.*` 是经 dispatcher 的官方路径,描述中引导优先使用 |
| 注入方式 | 每次执行现拼一次性注入包(`runner.py` + `script.py` + `tools.json`),执行后整目录删除;runner 不进镜像 |
| 可见性 | 嵌套调用汇总为 codemode 结果中的 `calls` 清单(name/status/duration),不进 LLM 上下文、不发独立事件 |
| 沙箱镜像 | `SANDBOX_IMAGE` 换带 `python3` 的镜像;镜像内须同时具备 `bash` 与 `find`(既有工具依赖),以真实冒烟为准 |
| 并发安全 | codemode 的 `execution_mode="parallel"` + 自带 per-run 互斥锁(防 dispatcher 串行锁自锁,见 §7) |

## 3. 架构

```mermaid
graph LR
    subgraph host ["后端宿主进程"]
        loop["agent/loop"]
        reg["ToolRegistry.execute: JSON 包装"]
        disp["ToolDispatcher.dispatch: 校验/串行锁"]
        cm["tools/codemode/tool.py: 宿主侧执行器"]
        decl["tools/codemode/declarations.py: Schema→Python 声明"]
        ws["sandbox/workspace.py: 窄接口"]
    end
    subgraph sbx ["Session 沙箱(带 python3 的固定镜像)"]
        runner["runner.py: WS server + 双桩 + 执行 script.py"]
        script["script.py: 模型代码(异步函数体)"]
        files["/workspace 文件"]
    end
    loop --> reg --> disp --> cm
    decl --> cm
    cm -->|"写注入包 / start_background / endpoint"| ws
    ws -->|"OpenSandbox SDK(仅适配层)"| runner
    runner <-->|"WebSocket call/result 帧"| cm
    cm -->|"逐帧并发 dispatch"| disp
    runner --- script
    disp --> files
```

要点:

- codemode 逻辑住 `server/tools/codemode/`(守 `backend-logic-placement`:工具概念自己的包,不设 services 层)。
- `SandboxWorkspace` 是 codemode 与沙箱的唯一通道:新增后台进程与 endpoint 窄接口,OpenSandbox SDK 类型仍只出现在 `OpenSandboxBackend` 适配层。
- runner 与宿主只通过 WS 帧协议耦合;runner 源码由宿主按文本写入沙箱,宿主不 import 它。
- 宿主侧 WS 客户端新增 `websockets` 依赖;沙箱侧只用标准库手写最小 WS 服务端。

## 4. 时序

```mermaid
sequenceDiagram
    participant M as 模型
    participant D as ToolDispatcher(宿主)
    participant C as codemode 执行器(宿主)
    participant W as SandboxWorkspace
    participant R as runner.py(沙箱)
    M->>D: codemode(code, timeout_seconds?)
    D->>C: Tool.fn(取得 per-run 锁, 起算硬超时)
    C->>W: 写 /workspace/.codemode/<exec_id>/{runner.py, script.py, tools.json}
    C->>W: start_background(python3 runner.py --port P --token T)
    C->>W: endpoint(P) → 主动连入 WebSocket(重试至就绪)
    C->>R: hello{token}
    R-->>C: ready(脚本开始执行)
    loop 脚本运行期
        R->>C: call{id, name, args}
        C->>D: dispatch(name, args)(每帧一个任务, 并发分发)
        D-->>C: ToolOutcome{ok, value/error}
        C-->>R: result{id, ok, value/error}
        R->>C: output{text}(print 增量, 可选)
    end
    R-->>C: done{ok, value | error}
    C->>C: 关 WS / 宽限后 interrupt / 删注入目录
    C-->>D: 结果信封{status, output, return_value, calls}
    D-->>M: {result: ...} JSON(一次 tool 结果)
```

## 5. 类型转换与工具描述

### 5.1 `output_schema` 补齐

`Tool` 增加可选字段 `output_schema: dict | None = None`,只用于生成 Python 声明:不进 LLM 直接 schemas、不做运行时校验。本期为 6 个 tool 补齐:

| tool | Python 返回类型 |
|---|---|
| `get_current_time` | `str` |
| `read` | `ReadResult{path: str, content: str, truncated: bool}` |
| `write` | `WriteResult{path: str, bytes_written: int}` |
| `edit` | `EditResult{path: str, applied: bool}` |
| `bash` | `BashResult{exit_code: int \| None, output: str, truncated: bool}` |
| `skill` | `SkillResult{content: str, skill_root: str, truncated: bool}` |

### 5.2 转换规则(`declarations.py` 纯函数,同源产出声明文本与 `tools.json`)

- 基础类型:`string→str`、`integer→int`、`number→float`、`boolean→bool`、`null→None`。
- `array→list[T]`;带 `properties` 的 `object`→命名 `TypedDict`(可选键 `NotRequired[...]`);`additionalProperties→dict[str, T]`。
- `enum`/`const→Literal[...]`;`anyOf`/`oneOf`/多类型→`X | Y`。
- 参数展开为仅限关键字参数:必填无默认值;可选以 `= None` 表示未传,桩转发时丢弃未显式传入的 `None`(schema 本身可空的除外)。
- 不支持的构造(远程 `$ref`、递归、复杂 `allOf`)降级 `Any`;转换永不失败、永不阻断 run。
- 工具与参数的 `description` 以注释形式跟随声明;真正的参数校验仍由 `dispatcher.validate_args` 执行,与直接调用完全一致。

### 5.3 模型看到的样子(拼进 codemode 描述)

```python
class ReadResult(TypedDict):
    path: str
    content: str
    truncated: bool

class _Tools:       # tools:异步,可 await / asyncio.gather
    async def read(*, path: str, offset: int | None = None, limit: int | None = None) -> ReadResult: ...

class _ToolsSync:   # tools_sync:同步阻塞,同签名同返回
    def read(*, path: str, offset: int | None = None, limit: int | None = None) -> ReadResult: ...

tools: _Tools
tools_sync: _ToolsSync
```

## 6. WebSocket 桥与 runner

### 6.1 注入包与启动

每次执行生成随机 `exec_id`、随机高位端口与 per-run token,写入 `/workspace/.codemode/<exec_id>/`:

- `runner.py`:后端自带的版本化运行时源码(仅标准库),随发版更新,不进镜像。
- `script.py`:模型代码原样落文件,避免长代码进 shell 字符串的引号/转义问题。
- `tools.json`:本次工具规格(name + parameters JSON Schema,排除 `codemode`),与声明同源生成。

宿主以后台命令启动 runner;runner 先绑定端口起 WS server(bridge 独立线程),收到合法 `hello` 后才把 `script.py` 按异步函数体执行。进程在握手前退出时,宿主读取其输出尾部拼入错误(如 `python3: command not found`);端口冲突等瞬时失败换端口有限重试。token 只做本次连接绑定(防串连),不是对脚本的安全边界。

### 6.2 帧协议(JSON 文本帧,带版本 `v: 1`,单帧上限 16 MiB)

| 方向 | 帧 | 说明 |
|---|---|---|
| 宿主→沙箱 | `hello{token}` | 连接校验;runner 校验通过后开跑脚本 |
| 沙箱→宿主 | `ready` | 已通过校验、脚本已启动 |
| 沙箱→宿主 | `call{id, name, args}` | 一次 tool 调用,id 递增 |
| 宿主→沙箱 | `result{id, ok, value \| error}` | 与 `ToolOutcome` 一一对应;`ok=false` 时沙箱侧抛 `ToolError` |
| 沙箱→宿主 | `output{text}` | print 增量推送,宿主边收边累积并截断,超时不丢已产生输出 |
| 沙箱→宿主 | `done{ok, value \| error{name, message, traceback}}` | 终局帧;calls 清单由宿主侧记录,不经此帧 |

### 6.3 runner 职责(沙箱侧)

- WS 服务端只用标准库实现最小 RFC 6455:握手、文本/continuation 帧、ping→pong、close;仅接受一条连接。
- 双桩共用 bridge 线程与 pending 表:异步桩登记 asyncio Future(bridge 线程跨线程唤醒),同步桩登记 concurrent Future 直接阻塞;bridge 独立于脚本事件循环,同步调用不堵桥。
- 从 `tools.json` 动态构造带显式参数名的函数对象,按声明签名转发 `**kwargs`。
- 收集 print(重定向为 output 帧)、return 值(JSON 可序列化检查);捕获"coroutine never awaited"类 RuntimeWarning 并在结果中给出提示。
- 脚本异常时以 `done{ok:false}` 回报 name/message/traceback;return 不可序列化或 JSON 超 64KB 同样收敛为脚本错误。

### 6.4 Workspace 接口扩容

`SandboxWorkspace` 新增(句柄与返回值均为本层自有 dataclass,SDK 类型不外泄):

- `start_background(command) -> BackgroundHandle`
- `background_status(handle) -> {running, exit_code}` 与 `background_output_tail(handle)`(启动失败诊断)
- `interrupt_background(handle)`
- `endpoint(port) -> EndpointInfo{url, headers}`(本地为 `ws://127.0.0.1:<port>`,OpenSandbox 由 adapter 转换 `SandboxEndpoint`)

`OpenSandboxBackend` 用 SDK 的 background 模式、`get_command_status`、`get_background_command_logs`、`interrupt`、`get_endpoint` 实现;`LocalWorkspaceBackend` 用 `asyncio` subprocess 实现等价语义,保证本地测试与真实沙箱同路径。

## 7. 错误、超时、取消与并发

### 7.1 结果信封(三层错误严格区分)

脚本层面的结局不抛异常,由 codemode 返回统一信封,registry 按既有契约包成 `{"result": ...}`:

```jsonc
{"status": "completed",    "output": "...", "return_value": <JSON 值或 null>, "calls": [{"name": "read", "status": "ok", "duration_ms": 12}]}
{"status": "script_error", "output": "...", "return_value": null, "error": {"name": "ToolError", "message": "...", "traceback": "..."}, "calls": [...]}
{"status": "timeout",      "output": "...", "return_value": null, "calls": [...]}
```

| 层 | 例子 | 呈现 |
|---|---|---|
| 嵌套 tool 错误 | 文件不存在、参数校验失败、`ToolOutcome.ok=false` | 沙箱内抛 `ToolError`,脚本可 try/except;未捕获则升为 `script_error` |
| 脚本错误 | 语法错误、脚本自身异常、return 不可序列化/超限 | `script_error` 信封,保留部分 output、calls 与 traceback |
| 基础设施错误 | python3 缺失、runner 握手前退出、endpoint 连不上、WS 中途断开且无 `done` | codemode `Tool.fn` 抛异常 → dispatcher 收敛为既有 `{"error": ...}`;不回退宿主机执行 |

### 7.2 超时与取消

- `codemode` 参数:`code`(必填字符串)、`timeout_seconds`(可选,默认 60,范围 1–300,越界由 fn 报错)。计时自 `Tool.fn` 进入起算,含注入、启动、握手与脚本执行。
- 超时:关 WS → 取消未完成的嵌套分发任务 → 短暂宽限后 `interrupt_background` → 删注入目录,返回 `timeout` 信封(output 与 calls 保留)。
- run 级取消:同样清理在 `finally` 中执行,但 `CancelledError` 继续上抛,走既有 run cancelled 终局,不产生 codemode 结果。
- 清理一律 best-effort,失败只记日志,不覆盖已定结果。

### 7.3 一把关键的锁

codemode 注册为 `execution_mode="parallel"`,且自带一把 per-run `asyncio.Lock`:同一 run 同时只跑一个脚本。若标 sequential,dispatcher 的串行锁会在脚本全程被持有,脚本内再调 sequential 工具(`write`/`bash` 等)经同一 dispatcher 时必然自锁。嵌套 sequential 工具仍由 dispatcher 的锁逐个串行,语义与直接调用一致。宿主收到 `call` 帧后为每帧起一个分发任务(不串行等待),使 `asyncio.gather` 能真正并发。

## 8. 文件树(新增/修改)

```
backend/pyproject.toml                          # 改:加 websockets 依赖(宿主 WS 客户端)
backend/.env.example                            # 改:SANDBOX_IMAGE 换带 python3 的镜像说明
backend/server/settings.py                      # 改:sandbox_image 默认值/注释同步
backend/server/sandbox/workspace.py             # 改:窄接口扩容(start_background/status/output_tail/interrupt/endpoint)+ 两后端实现
backend/server/tools/dispatcher.py              # 改:Tool 加可选 output_schema(不进 LLM schemas)
backend/server/tools/builtin.py                 # 改:get_current_time 补 output_schema;最后组装并注册 codemode
backend/server/tools/{read,write,edit,bash}.py  # 改:各补 output_schema
backend/server/skills/tool.py                   # 改:skill 补 output_schema
backend/server/tools/codemode/__init__.py       # 新增:包标记
backend/server/tools/codemode/declarations.py   # 新增:Schema→Python 声明 + tools.json 规格生成(纯函数)
backend/server/tools/codemode/tool.py           # 新增:codemode Tool 定义与宿主侧执行器(注入/启动/连 WS/分发/回收/清理)
backend/server/tools/codemode/runner.py         # 新增:沙箱侧运行时源码(仅标准库;宿主只读文本写入,不 import)
backend/server/tests/test_codemode_declarations.py # 新增:转换规则用例
backend/server/tests/test_codemode.py           # 新增:本地后端真跑子进程的端到端用例
backend/server/tests/test_{dispatcher,tools,sandbox}.py # 改:output_schema 不泄漏、workspace 新接口等价语义等回归
```

无前端、无 DB、无 API 变更。

## 9. 验收标准

- [ ] **编排可用**:脚本可顺序调用多个 tools 并用返回值继续计算;`return` 的 JSON 值与 print 输出按信封回模型,嵌套结果不进 LLM 上下文。
- [ ] **双形态**:`tools.*` 支持 `await` 与 `asyncio.gather` 真并发(宿主并发分发);`tools_sync.*` 同签名同步可用;两种形态混写正常。
- [ ] **同路分发**:嵌套调用经 `ToolDispatcher.dispatch()`:未知工具/缺参/类型错在脚本内抛 `ToolError`;sequential 工具不并发冲突;codemode 内不可再调 codemode。
- [ ] **声明生成**:6 个 tool 的声明含 kwargs 签名与 `TypedDict` 返回值;声明文本与 `tools.json` 同源;不支持的 schema 构造降级 `Any` 不报错。
- [ ] **错误分层**:脚本语法错误/异常回 `script_error` + traceback + 部分输出;基础设施失败回既有 `{"error": ...}` 且不回退宿主机执行。
- [ ] **超时取消**:脚本超时回 `timeout` 信封且沙箱进程被杀;run 取消时进程与注入目录被清理,run 走 cancelled 终局。
- [ ] **上限**:print 超 64KB 截断带标记;return JSON 超 64KB 报错并提示落文件。
- [ ] **隔离与清理**:两 session 的 codemode 互不可见;执行后 `.codemode/<exec_id>/` 已删除;同一 run 双脚本被 per-run 锁串行,不自锁。
- [ ] **真实沙箱冒烟**:新镜像下 `python3 --version`、`bash`、`find` 可用;codemode 端到端(含超时中断)通过。
- [ ] **测试纪律**:行为改动附 pytest 且每用例带意图注释(守 `general-test-required`);既有测试全绿。

## 10. 风险点

| 风险 | 缓解 |
|---|---|
| 新镜像缺 `bash`/`find`,既有工具回归 | 冒烟前置为合并门槛;若 `python:*-slim` 不满足,改用自建 ubuntu+python3 镜像,只动配置 |
| `get_endpoint` 的 WS 转发在自部署拓扑(server proxy/直连)下行为差异 | 实现期以真实 OpenSandbox 验证直连与 proxy 两种模式;adapter 内收敛 endpoint 转换,失败明确报错不回退 |
| runner 标准库 WS 实现的协议边角(分帧/ping/大帧) | 只服务自家客户端:限文本帧 + continuation、单帧 16 MiB 上限;本地子进程端到端测试覆盖 |
| codemode 误标 sequential 导致 dispatcher 自锁 | 固定 `parallel` + per-run 锁,并有专门回归用例锁死此契约 |
| 同步桩阻塞脚本事件循环导致 gather 失效误用 | 描述中写明同步仅用于顺序代码/helper;桥在独立线程,不会死锁,仅同脚本协程停摆 |
| 注入目录残留在工作区被用户/脚本看到 | `exec_id` 随机、执行后整目录删除;与 `bash` 同信任边界,不视为泄漏面 |
| codemode 描述随 tools 增多膨胀上下文 | 本期仅 6 个 tool;deferred/按需声明属另一立项,本设计明确不做 |
| 宿主崩溃后沙箱后台进程成僵尸 | 进程随沙箱空闲超时销毁;runner 收到 WS 断开即退出,不长期驻留 |

## 11. 实现顺序建议

1. `workspace` 接口扩容(本地后端先行 + fake OpenSandbox 映射测试)→ 2. `output_schema` 补齐 + `declarations.py`(纯函数 TDD)→ 3. `runner.py` + WS 桥本地端到端(子进程真跑)→ 4. codemode `Tool` 组装、per-run 锁与信封 → 5. 镜像/settings + 真实 OpenSandbox 冒烟。每步按 TDD:先写带注释的失败测试,再实现。
