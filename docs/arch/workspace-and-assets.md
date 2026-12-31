# 工作区（Sandbox / Local）、Skills 库与 AGENTS.md 同步

> 现状说明（as-is）。全景与数据模型见 [README.md](README.md)，Run 与工具执行见 [runtime.md](runtime.md)。

## 1. 双工作区模式架构

所有文件工具、命令执行、`codemode`、Skills 扫描与 `AGENTS.md` 读写全部面向统一的 `Workspace` 协议（`server/sandbox/workspace.py`），底层按会话 `mode` 分两条完全独立的路径：

```mermaid
flowchart TB
    CALLER["ToolDispatcher / tools / codemode / skills / agents_md"] --> PROTO["Workspace 协议<br/>resolve · read/write/edit/delete/move/list · run · background · endpoint"]

    PROTO -->|"mode = sandbox"| SBXWS["SandboxWorkspace<br/>严格路径围栏 /workspace<br/>scratch_dir = .codemode/{id}"]
    PROTO -->|"mode = local<br/>(需 server.enable_local_mode = true)"| LOCWS["LocalWorkspace (local/workspace.py)<br/>以配置的项目目录为 cwd · 放行绝对路径与 ..<br/>原子写(mkstemp+fsync+replace) · scratch_dir 落系统 temp"]

    SBXWS -->|"默认：真实 OpenSandbox<br/>(sandbox.local_simulation = false)"| OSB_BE["OpenSandboxBackend<br/>execd files.* / commands.* / get_endpoint<br/>(SDK 类型唯一允许出现处)"]
    SBXWS -->|"开发模拟<br/>(sandbox.local_simulation = true)"| SIM_BE["LocalWorkspaceBackend<br/>映射 workspace_root/.sandbox-sessions/{sid}<br/>无容器隔离 · 仅用于开发测试"]

    OSB_BE --> OSB["OpenSandbox Server<br/>固定镜像 python:3.13-slim<br/>Volume: host_root + subPath=sessions/{sid} → /workspace"]
    LOCWS --> HOSTDIR[("Agent 主机项目目录<br/>受 agent_local_dirs 白名单门控")]
```

### 1.1 两个独立开发开关（默认均为 `false`）

| 配置项（`config.toml`） | 语义与影响 |
|---|---|
| `sandbox.local_simulation` | 仅可信开发环境启用。为 `true` 时不连 OpenSandbox，用 `LocalWorkspaceBackend` 在 `{workspace_root}/.sandbox-sessions/{session_id}` 模拟，**无安全隔离**；为 `false` 时强制要求配置 `sandbox.domain` 与合法 POSIX 路径，连接/创建失败抛 `SandboxUnavailable` → 503，**严禁静默回退本机执行**。 |
| `server.enable_local_mode` | 独立控制是否开放本机项目目录（Local 模式）。禁用时：`/api/v1/local/*` 及新增/修改非空 `local_dirs` 返回 403（允许原样提交其他字段或清空目录）；新建/续聊 Local 会话及后台唤醒返回 400 / 拒执行，旧历史仍可查看与删除。 |

### 1.2 Sandbox vs Local 核心差异

| 维度 | Sandbox 模式 | Local 模式 |
|---|---|---|
| 路径围栏 | `posixpath.normpath` 严格限制在 `/workspace` 内，逃逸抛 `ValueError` | 相对路径基于 `workspace_dir`，放行绝对路径与 `..`（遵循进程 OS 权限） |
| `codemode` 临时目录 | `/workspace/.codemode/{exec_id}`（结束清理） | 系统 `tempdir/agent-codemode-{exec_id}`，不污染项目仓库 |
| Skills 来源 | Run 前由中央库同步到 `/workspace/.agents/skills` + 扫描 | 双根扫描：先 `<cwd>/.agents/skills`，再 `~/.agents/skills`（同名项目优先） |
| `AGENTS.md` | 对象存储 ↔ 沙箱 `/workspace/AGENTS.md` 双向同步 | 只读项目根目录 `AGENTS.md`（截断 32K 字符），不回写对象存储 |
| A2A 编排 | 配置了 `agent_orchestrations` 时注入 `a2a_call_agent` | **绝不注入** `a2a_call_agent` |
| SubAgent | 注入 `sub_agent`，共享沙箱工作区 | 注入 `sub_agent`，共享本机项目工作区 |

## 2. SandboxManager：句柄生命周期与挂载部署

核心不变量：**`session_id` 是稳定身份，`provider_sandbox_id` 只是可变句柄；工作区文件跨容器销毁/重建存活，跨 session 绝不共享，系统无空闲沙箱池。**

### 2.1 `ensure` 复用、重建与借用租期（`server/sandbox/manager.py`）

- **按 session 串行 `ensure`**：同进程用 `WeakValueDictionary[session_id, asyncio.Lock]` 串行化，跨实例由 `RunManager` 的 `session_lease` 协调；不碰 DB，由 `RunManager` 负责经 `db/sandboxes.py` 读写 `sandbox_bindings`。
- **复用与重建判定**：
  1. 若 `sandbox_bindings` 中的 `host_path` / `workspace_path` 与当前配置不符（挂载变更），先 `release(session_id)` 丢弃旧句柄直接新建。
  2. 命中进程内 `_handles` 缓存且 DB 中的 `provider_sandbox_id` 未变、且 `is_healthy()` 为真 → 复用。
  3. 未命中或缓存已换新 ID → 用 DB `provider_sandbox_id` 调 `Sandbox.connect`。OpenSandbox SDK 1.2 默认已等待 execd 就绪，重连不再紧接着重复探活；失败或取消由 SDK 关闭临时 transport，只有失败时按同一 `host_path` 调 `Sandbox.create` 重挂重建，取消则中止。
- **有界缓存与 `SandboxHandle.lease()`**：缓存受 `sandbox.handle_cache_size`（默认 128）与 `sandbox.handle_idle_seconds`（默认 300s）限制，按插入顺序 LRU 优先淘汰空闲项。准备阶段、运行中 Run、转后台工具、SubAgent 分别进入 `handle.lease()` 递增 `users` 计数；被淘汰或停机 `close()` 只标记 `retired=True`，由**最后一个归还者**关闭本机客户端——且**只 `close()` 本机客户端，绝不 `kill()` 远端沙箱**。远端实例回收统一由 OpenSandbox 服务端 `sandbox.idle_timeout_seconds`（默认 1800s）控制。

### 2.2 OpenSandbox 挂载与多节点持久化

- **挂载契约**：Agent 仅在 `Sandbox.create` 中发送 `host.path = sandbox.host_root`（默认 `/data/opensandbox`）、`subPath = sessions/{session_id}`、`mountPath = sandbox.workspace_root`（默认 `/workspace`），由 OpenSandbox 服务端创建并单独绑定该会话子目录——**Agent 自身不访问、不探测、不挂载沙箱磁盘**，也严禁在服务端把整个根挂给每个沙箱。
- **服务端配合**：OpenSandbox 服务端配置匹配的 API Key 与 `[storage] allowed_host_paths = ["<host_root>"]`（Docker 运行时需保证 OpenSandbox 进程与 Docker Daemon 看到同一路径数据）。
- **多执行节点与迁移**：单机 OpenSandbox 直接用本地盘；多台执行节点间共享工作区时，在 OpenSandbox / Docker 节点将同一共享存储（如 NFS）挂到相同 `host_root`。删 session 只清 DB 行，不删宿主机目录（存储容量与历史目录清理由部署方管理）。**原路径换卷迁移前必须先停流量、排空并销毁旧沙箱**，避免旧容器继续写旧卷。

## 3. Skills 中央库与 Run 前同步

权威分工：**MySQL 管元数据与版本关系，S3 对象存储管文件本体，沙箱内 `.agents/skills/.managed-skills.json` 是会话实际注入态真源**（`session_skill_states` 表只是镜像）。

普通请求和任务唤醒共用准备流程：在会话租约和沙箱借用期内并行执行「同步 Skills → 扫描 catalog」与 `AGENTS.md` 同步。每轮重新读工作区；失败或取消时先收束并发协程再归还句柄。绑定与清单镜像在验租后随建 Run 一起提交，已有会话先锁父行；工作区和 S3 不参与数据库回滚。

```mermaid
sequenceDiagram
    participant U as 管理员 / 前端
    participant LIB as skills/library.py
    participant DB as MySQL
    participant S3 as S3 对象存储
    participant RM as RunManager (prepare_workspace)
    participant WS as SandboxWorkspace

    Note over U,S3: 一、库管理与发布（对象先落稳，DB 后记账）
    U->>LIB: 上传 ZIP (import_zip) 或编辑草稿 (save/delete_draft_file)
    LIB->>S3: 严格校验 SKILL.md → put_verified 写入不可变版本 artifact 或新草稿快照前缀
    LIB->>DB: 锁 skills 父行 / SkillDraft.revision ORM CAS 提交元数据
    U->>LIB: 发布草稿 (publish)
    LIB->>DB: 锁 skills → 校验 base_version 为最新且内容有变更 → 生成 SkillVersion + 删草稿
    Note over DB: 发布不自动升级已绑定 Agent（agent_skills 锁定 version_id）

    Note over RM,WS: 二、Sandbox Run 前同步（sync_skills）
    RM->>WS: 读 .agents/skills/.managed-skills.json
    alt desired manifest_hash == current manifest_hash
        RM-->>WS: 无变化，跳过下载与写入
    else 有增删改
        RM->>WS: 仅删除已解绑的受管目录（保留未受管手工目录）
        RM->>S3: 每批至多 4 个变更 Skill，下载并校验 artifact + 逐文件 SHA-256
        RM->>WS: 批写 .staging-{name} → 整目录移动替换 → 全部成功才写 .managed-skills.json
    end
    RM->>WS: scan_workspace_catalog 按路径筛选叶目录，每批至多 8 个并发读，按路径顺序去重
    RM->>DB: 随建 Run 提交 sandbox_bindings 和 session_skill_states 镜像
```

- **远端批写**：`SandboxWorkspace.write_files` 先对所有路径执行根目录围栏校验；OpenSandbox 按父目录去重，分批调用 `create_directories`、`write_files`（每批至多 64 项），用 `move_files` 移动同级 staging 目录。工作区清单未变时仍扫描手工与受管 Skill，不用 DB 镜像替代沙箱内容。
- **运行时注入与调用**：`system_prefix()` 将 `SkillCatalog` 渲染为 `<skills>` 提示段；用户消息中的 `/skill:<name>` 命令在建 Run 前由 `skills/expand.py:expand_skill_commands` 展开；模型也可通过 `skill` 工具按名称加载正文或读取该 skill 目录内资源文件（路径围栏限制在对应 `skill.root` 内）。
- **并发编辑冲突**：`SkillDraft` 启用 SQLAlchemy `version_id_col = revision`，并发保存/删除/发布命中 `StaleDataError` 返回 409，前端保留本地修改提示刷新合并。

## 4. AGENTS.md 双向同步与冲突处理

`AGENTS.md` 仅在 **Sandbox 模式** 启用双向同步（`server/agent/agents_md.py`，正文上限 32,000 字符）：

- **三方角色**：S3 `agents/{agent_id}/{sha256}/AGENTS.md` 是内容真源；MySQL `agents.agents_md_hash` 是当前发布指针；沙箱 `/workspace/AGENTS.md` 是模型可直接读改的工作副本，受管状态由 `.agents/.managed-agents-md.json` marker 标记。
- **Run 前注入（`sync_down`）**：
  - 并行读取 DB 指针与工作副本。下行和回写都用一次远端 `test -e` 批探测 marker 和正文，再并发读取存在的文件；命令失败或返回不完整不能推断文件已删除。
  - 若本地副本相对 marker 存在未提交改动（上轮回写失败留下的脏副本），先执行一次 `sync_up` 补交；
  - 若沙箱已有未受管同名项目文件（`marker is None`），不覆盖项目文件，系统提示词仍使用远端正文；
  - 本地内容哈希已匹配就不下载，否则按远端 hash 拉取正文写入 `/workspace/AGENTS.md` 并刷新 marker。直接返回本轮正文、基线 `base_hash` 与同步时的 `remote_hash`（含补交结果），不再用同步后另一次查询推进基线。
- **Run 结束回写（`sync_up`）**：在 `RunManager._do_finish_and_publish` 翻库终局与摘注册表**之前**执行（避免下一 Run 抢跑）。仅当本地内容相对 `base_hash` 有变化（且非未受管遮蔽文件）时，先 `put_verified` 上传新哈希对象，再对 `agents.agents_md_hash` 执行条件 CAS（期望原 `base_hash` / `remote_hash`）：
  - CAS 成功：刷新 marker，回写完成；
  - CAS 冲突（并发会话或管理页已更新）：先将本沙箱改动保存到 `/workspace/AGENTS.md.conflict`（写冲突副本失败绝不覆盖本地），再把 `/workspace/AGENTS.md` 与 marker 对齐到 DB 当前胜出版；
  - 上传或 DB 短暂故障：保留沙箱脏副本，不拖死 Run 终局，待下次 `sync_down` 自动补交。
