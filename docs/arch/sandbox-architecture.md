# 沙箱运行机制架构

> 现状说明（as-is），以代码为准。关键实现：`backend/server/sandbox/{manager,workspace}.py`、
> `backend/server/agent/runner.py`、`backend/server/tools/{builtin,dispatcher}.py`、
> `backend/server/tools/codemode/tool.py`、`backend/server/db/sandboxes.py`。
> 设计背景见 `docs/harness-kit/specs/opensandbox-skills-2026-10-31/design.md`。

## 1. 总体结构

```mermaid
flowchart TB
    subgraph host["宿主机 · 后端进程（单进程假设）"]
        API["FastAPI<br/>api/app.py:create_app"]
        RM["RunManager<br/>agent/runner.py"]
        SM["SandboxManager<br/>sandbox/manager.py<br/>_handles 进程内缓存"]
        DBS["db/sandboxes.py<br/>唯一碰 SQL 的存取层"]
        SYNC["skills/sync.py · agent/agents_md.py<br/>run 前注入 / 结束回写"]
        BR["build_registry（per-run）<br/>tools/builtin.py"]
        DISP["ToolDispatcher<br/>校验 · sequential 锁 · ToolOutcome"]
        WS["SandboxWorkspace（窄接口）<br/>sandbox/workspace.py<br/>路径围栏 /workspace"]
        API --> RM
        RM --> SM
        RM --> DBS
        RM --> SYNC
        RM --> BR --> DISP --> WS
        SYNC --> WS
    end

    subgraph persist["持久层（跨沙箱重建存活）"]
        MYSQL[("MySQL<br/>sandbox_bindings<br/>session_skill_states")]
        HOSTFS[("宿主机目录<br/>SANDBOX_HOST_ROOT/sessions/&lt;session_id&gt;/")]
    end

    subgraph ext["外部服务"]
        OSB["OpenSandbox Server<br/>OPEN_SANDBOX_DOMAIN / API_KEY"]
        QINIU["S3 兼容对象存储<br/>skill artifact（AK/SK 只在后端）"]
    end

    subgraph sbx["Session 沙箱（固定镜像 python:3.13-slim）"]
        EXECD["execd<br/>files / commands"]
        WORK["/workspace<br/>Volume 挂载点"]
        CMRUN[".codemode/&lt;exec_id&gt;/runner.py<br/>codemode 后台进程"]
        EXECD --> WORK
        WORK -.- CMRUN
    end

    DBS --> MYSQL
    SM -->|"Sandbox.connect / create<br/>Volume 只挂单个 session 子目录"| OSB
    OSB --> EXECD
    HOSTFS -.->|"挂载"| WORK
    SYNC -->|"下载 artifact、校验 SHA-256"| QINIU

    WS -->|"生产后端 OpenSandboxBackend<br/>files.* / commands.* / get_endpoint"| EXECD
    WS -.->|"本地后端 LocalWorkspaceBackend<br/>to_thread 文件 IO + 本地 subprocess"| LOCALFS[("workspace_root/.sandbox-sessions/&lt;session_id&gt;/")]
```

SDK 类型只许出现在 `OpenSandboxBackend` 与 `SandboxManager._ensure_opensandbox` 两个适配点；
上层（工具、skills 同步、codemode）只依赖 `SandboxWorkspace` 接口。

## 2. 两种运行模式

模式在 `RunManager.__init__` 一次性选定，运行中不切换、不互相回退：

| | 生产模式 | 本地模式（模拟挂载） |
|---|---|---|
| 触发条件 | 注入了 `sandbox_manager`，或 `OPEN_SANDBOX_DOMAIN` 非空 | 其余情况（未配置 OpenSandbox） |
| 后端 | `OpenSandboxBackend`（远程 execd） | `LocalWorkspaceBackend`（宿主机目录 + 本地子进程） |
| 工作区实体 | 沙箱内 `/workspace` ← 挂载 `SANDBOX_HOST_ROOT/sessions/<session_id>` | `workspace_root/.sandbox-sessions/<session_id>`，逻辑根仍为 `/workspace` |
| `provider_sandbox_id` | OpenSandbox 返回的实例 id | 伪造 `local-<session_id>` |
| 隔离强度 | 进程/文件系统级沙箱隔离 | **无安全隔离**：命令在宿主机执行，仅路径围栏 + cwd 限制，只用于开发/测试语义对齐 |

注意：本地模式是显式的配置选择，不是生产模式失败时的降级。生产模式下沙箱创建失败抛
`SandboxUnavailable` → run 失败（见 §5），禁止回退宿主机执行。

## 3. Run 时序：ensure → 注入 → 执行

```mermaid
sequenceDiagram
    participant U as 用户
    participant R as RunManager.start_run
    participant DB as MySQL
    participant M as SandboxManager
    participant S as OpenSandbox/沙箱
    participant W as SandboxWorkspace

    U->>R: 发起 run（新 session 预生成 session_id）
    R->>DB: 验 agent/归属/串行（同 session 只许一个 running run）
    R->>DB: get_binding(session_id) → 旧 provider_sandbox_id
    R->>M: ensure(session_id, user_id, agent_id, provider_id)
    alt 进程内缓存命中
        M-->>R: 直接返回缓存 handle（不做健康检查）
    else 有旧 provider_id
        M->>S: Sandbox.connect + is_healthy
        alt 健康检查失败/异常
            M->>S: Sandbox.create（同 host_path 重挂，见 §4）
        end
    else 无旧句柄
        M->>S: Sandbox.create
    end
    M-->>R: SandboxHandle
    R->>DB: upsert_binding(provider_id, host_path)
    R->>W: sync_skills（staging 写入 → 换目录 → 最后写 .managed-skills.json）
    R->>DB: upsert_skill_state（manifest 镜像）
    R->>W: scan_workspace_catalog + sync_agents_md_down
    Note over R: 以上任一步失败 → RunSetupFailed<br/>不建 session/run/消息、不调模型
    R->>DB: create session/run/首条消息
    R->>R: build_registry(workspace, catalog) → 后台 task 跑 agent_loop
    loop 每次工具调用
        R->>W: ToolRegistry.execute → Dispatcher.dispatch → SandboxWorkspace
    end
    R->>W: run 结束回写 AGENTS.md（若有变更）
    Note over M,S: run 结束不 release/kill 沙箱<br/>计算实例靠服务端 idle timeout（默认 1800s）回收
```

## 4. 身份、挂载与生命周期

核心不变量：**`session_id` 是稳定身份，`provider_sandbox_id` 只是可变句柄。**

| 主题 | 规则 |
|---|---|
| 身份 | 沙箱、目录、绑定记录、skill 状态全部以 `session_id`（服务端 uuid）为键 |
| 宿主机路径 | `host_path_for()` = `SANDBOX_HOST_ROOT/sessions/<session_id>`；含 `/`、`\`、`.`、`..` 的 id 直接拒绝 |
| 挂载范围 | 只挂该 session 子目录到 `/workspace`，**严禁挂整个 `SANDBOX_HOST_ROOT`**（防跨 session 泄漏） |
| 创建参数 | 固定镜像 `SANDBOX_IMAGE`、idle timeout、metadata `{agent.session_id, agent.user_id, agent.agent_id}`（便于对账找回）、单个 `Volume(name="workspace")` |
| 复用 | 同进程同 session 复用缓存 handle；跨进程/缓存未命中时用 DB 里的 provider_id 重连 |
| 重建 | connect 失败或不健康 → 丢弃句柄、按同一 `host_path` 新建实例重挂，文件不丢 |
| 回收 | 计算实例由 OpenSandbox 按 idle timeout 销毁；宿主机目录与 `sandbox_bindings` 行保留，下次 run 重挂恢复。删 session 只清 DB 侧表，不删宿主机目录 |
| 释放接口 | `SandboxManager.release(kill=False)` 仅弹缓存、默认不 kill；当前无调用方（run 结束不调用） |

`sandbox_bindings` 表：`session_id` PK，`provider_sandbox_id` 唯一可空，`host_path` 唯一，
`workspace_path=/workspace`，`status`，`last_used_at`。

## 5. 工作区窄接口与路径围栏

`SandboxWorkspace` 是工具与 skills 同步唯一可用的工作区接口，后端（backend）可插拔：

- **路径围栏**（`resolve()`）：相对路径拼到 `/workspace` 下；绝对路径必须已在根内；
  `posixpath.normpath` 规范化后逃出根目录一律 `ValueError`。删根目录本身被拒。
  这是与旧本地工具放行 `..` 的明确分界。
- **能力面**：`read/write/delete_file/delete_dir/create_dir/move/list_files/exists`、
  `run(command, timeout)`、后台进程四件套 `start_background/background_status/background_output_tail/interrupt_background`、
  `endpoint(port)`（codemode 桥用）。
- **OpenSandboxBackend**：文件走 `sandbox.files.*`；`run` 走 `commands.run(working_directory=/workspace, timeout)`；
  `list_files` 用 `find -type f`（避开 SDK search 的 pattern 语义差异）；`endpoint` 把 `get_endpoint` 结果规整为 `ws://` URL + headers。
- **LocalWorkspaceBackend**：逻辑路径二次校验后映射到宿主机目录；文件 IO 走 `asyncio.to_thread`；
  `run`/后台进程走本地 `create_subprocess_shell(cwd=根目录)`；`endpoint` 固定 `ws://127.0.0.1:<port>`。

## 6. 沙箱内执行面（谁在沙箱里跑什么）

```mermaid
flowchart LR
    LLM["LLM 工具调用"] --> REG["ToolRegistry.execute<br/>JSON 包装"]
    REG --> DISP["ToolDispatcher.dispatch<br/>查工具/校验/串行锁/异常收敛"]
    DISP --> T1["read / write / edit / bash<br/>skill（读 catalog 快照）"]
    DISP --> T2["codemode 工具"]
    DISP --> T3["get_current_time<br/>唯一宿主无状态工具"]
    T1 --> WS["SandboxWorkspace"]
    T2 -->|"写入 .codemode/&lt;id&gt;/<br/>runner.py + script.py + tools.json"| WS
    WS --> BG["沙箱内后台进程<br/>python3 runner.py --port --token"]
    BG -->|"WebSocket（workspace.endpoint 连入）<br/>嵌套 call 帧"| HOST2["宿主 codemode 执行器"]
    HOST2 -->|"同一 dispatcher 分发（防递归：快照不含 codemode 自身）"| DISP
    BG -->|"done / output 帧"| HOST2
```

要点：

- per-run 现建 registry：`RunManager` 把本 run 的 `workspace` 与 catalog 快照绑进
  `ToolDispatcher`/`ExecutionContext{user_id, agent_id, session_id, run_id, workspace}`。
- codemode 脚本在沙箱内执行用户代码，但工具调用回宿主经同一 dispatcher 分发——
  校验、串行锁、围栏规则与 LLM 直接调用完全一致；脚本层结局
  （`completed/script_error/timeout`）以结果信封返回，基础设施失败才抛 `{error}`。
- skills 运行时只认沙箱内 `/workspace/.agents/skills`；同步走 staging 目录替换、
  最后写 `.managed-skills.json` 作为实际状态真源，DB 记录只是镜像；手工放入的
  未受管文件不删。

## 7. 配置

| 环境变量 | 默认 | 含义 |
|---|---|---|
| `OPEN_SANDBOX_DOMAIN` | 空（→本地模式） | OpenSandbox Server 地址 |
| `OPEN_SANDBOX_API_KEY` | 空 | 服务端 API key，仅后端持有 |
| `SANDBOX_IMAGE` | `python:3.13-slim` | 固定镜像，须带 `python3`（codemode）与 `bash`/`find` |
| `SANDBOX_HOST_ROOT` | `/data/opensandbox` | 宿主机长期目录根，只挂其 `sessions/<id>` 子目录 |
| `SANDBOX_WORKSPACE_ROOT` | `/workspace` | 沙箱内挂载点/逻辑根 |
| `SANDBOX_IDLE_TIMEOUT_SECONDS` | `1800` | 计算实例空闲销毁超时 |

部署侧前置（非本仓库代码）：OpenSandbox Server 须设 `server.api_key` 与
`storage.allowed_host_paths=["/data/opensandbox"]`，生产建议 gVisor（`runsc`）runtime。

## 8. 已知现状与风险

- **单进程假设**：`RunManager` 与 `SandboxManager._handles` 都是进程内状态，
  多 worker 部署下缓存不共享；跨进程靠 DB 的 provider_id 重连，但同进程缓存命中时
  不做健康检查，实例在进程外被销毁后要等工具调用失败才暴露。
- **`release()` 无调用方**：沙箱回收完全依赖服务端 idle timeout，没有主动 kill/续期管理。
- **本地模式无隔离**：命令以宿主机进程权限执行，误把开发配置带到共享环境即等于裸奔。
- **沙箱不持有任何凭证**：七牛 AK/SK、OpenSandbox API key 只在后端；沙箱不直连对象存储，
  skill artifact 一律由后端下载校验后经 workspace 写入。
