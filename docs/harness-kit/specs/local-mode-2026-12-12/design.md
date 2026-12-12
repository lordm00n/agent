# 双运行模式（Sandbox / Local）设计

日期:2026-12-12 | 状态:设计定稿

## 1. 目标与非目标

### 目标

- 在同一后端服务内同时提供 **Sandbox** 与 **Local** 两种平级运行模式,粒度落到 **Session**（新建会话时确定,落库后不可变更）。
- **Sandbox 模式保持完整兼容**：底层继续支持远程 OpenSandbox 与本地 Mock 沙箱（`local_sandbox_manager`）,远程失败严禁回退本地。
- 全局 `Skills` Tab 更名为 **`Sandbox Skills`**,始终可用,专供 Sandbox 模式绑定与注入。
- Agent 配置拆分为 **Sandbox 配置**（`AGENTS.md`、绑定 Skills）与 **Local 配置**（关联的本机项目目录列表,须为绝对路径;前端支持手动输入与后端目录浏览选择）。
- **Local 模式语义（类 Claude Code / Codex / Cursor）**：
  - 以 Session 选定的项目目录作为工作目录（`cwd`）,允许多 Session 共用同一目录。
  - 工具允许读写项目目录外的本机路径（相对路径基于 `cwd`,绝对路径与 `..` 放行）。
  - `AGENTS.md` 直接只读 `<cwd>/AGENTS.md`（不存在则不注入）,不经过对象存储、run 结束不回写。
  - Skills 直接扫描 `<cwd>/.agents/skills` 与 `~/.agents/skills`,同名时**项目目录优先**覆盖 `~/.agents/skills`;不写 `.managed-skills.json` 与 `session_skill_states`。
  - `codemode` 临时文件写入系统 temp 目录并在结束时清理,不污染用户项目仓库。
- 对话页交互：点击全局新建直接建空白草稿（默认 `Sandbox`）;Composer 下方提供模式/目录选择栏（草稿可编辑,落库后只读）;左侧会话栏按 `Sandbox` 与各本地项目目录分组,分组头支持 `+` 快捷新建并预填状态。

### 非目标

- 不做全局模式开关;不支持对已落库的 Session 切换模式或更换 `workspace_dir`。
- 添加项目目录时不接受相对路径、不做 `~` 模糊展开（前端浏览返回本身即绝对路径,手动输入强制绝对路径）。
- Local 模式不做文件系统围栏、容器隔离或交互式命令审批弹窗（定位为个人本机 Agent,遵循进程 OS 权限）。
- 不新增 Sandbox 镜像字段的 UI/表结构（本次仅将现有配置归类为 `Sandbox 配置` 区块,留出概念位置）。
- 不引入数据库迁移框架;存量 MySQL 库手工执行本文 DDL。

## 2. 核心决策

| 主题 | 决策 |
|---|---|
| 模式粒度 | Session 级：`sessions.mode ∈ {"sandbox", "local"}`,默认 `"sandbox"`;落库后不可变 |
| 核心抽象 | 抽公共 `Workspace` 协议,并列 `SandboxWorkspace`（`/workspace` 围栏,支持 OpenSandbox/Mock）与 `LocalWorkspace`（真实 `cwd`,放行外部路径） |
| 目录配置 | `agent_local_dirs` 归属 Agent;保存时后端校验 `os.path.isabs` 且目录存在,规范化去重 |
| 多 Session 同目录 | `sessions.workspace_dir` 无唯一约束,允许任意数量 Local Session 指向同一项目目录 |
| 表边界 | `sandbox_bindings` 与 `session_skill_states` 保持纯 Sandbox 语义,Local Session 不写入 |
| Local `AGENTS.md` | 只读 `<workspace_dir>/AGENTS.md`（≤32k,UTF-8 容错）,不碰对象存储、不回写 |
| Local Skills | 双根扫描 `<workspace_dir>/.agents/skills` + `~/.agents/skills`,前者同名覆盖后者 |
| 工具适配 | 执行逻辑不下沉 `if mode`,行为由 `Workspace` 承担;工具仅按 `workspace.mode`/`root` 调整描述文案,`codemode` 改用 `workspace.scratch_dir()` |

## 3. 数据模型与 DDL

`sessions` 新增 `mode` 与 `workspace_dir`;新增 `agent_local_dirs` 存放 Agent 关联的本地项目目录（无 FK 约束,删除 Agent 时同步清理,与 `agent_skills` 风格一致）。

存量库迁移（MySQL）:

```sql
ALTER TABLE sessions
    ADD COLUMN mode VARCHAR(16) NOT NULL DEFAULT 'sandbox' AFTER title,
    ADD COLUMN workspace_dir VARCHAR(512) NULL AFTER mode;

CREATE TABLE agent_local_dirs (
    id         VARCHAR(36)  NOT NULL,
    agent_id   VARCHAR(36)  NOT NULL,
    path       VARCHAR(512) NOT NULL,
    position   INT          NOT NULL DEFAULT 0,
    created_at DATETIME     DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (id),
    UNIQUE KEY uq_agent_local_dirs_agent_path (agent_id, path),
    KEY idx_agent_local_dirs_agent_pos (agent_id, position)
);
```

## 4. 架构

```mermaid
flowchart TB
    subgraph fe["前端"]
        NAV["GlobalSidebar<br/>Skills → Sandbox Skills"]
        AGF["AgentFormPage<br/>Sandbox 配置 + Local 项目目录 + 目录选择弹窗"]
        CSB["ConversationSidebar<br/>Sandbox 分组 + 本地目录分组（组头 + 新建）"]
        CMP["Composer 下方栏<br/>草稿: 模式/目录选择 · 已落库: 只读标签"]
    end

    subgraph be["后端（单进程,按概念分包）"]
        API["api/routes/{agents,sessions,local}"]
        RM["agent/runner.py: RunManager<br/>按 session.mode 分流准备链"]
        DIR["local/directories.py<br/>绝对路径校验 + 列目录"]
        SM["sandbox/manager.py<br/>OpenSandbox / 本地 Mock"]
        WSP["Workspace 协议"]
        SBXWS["SandboxWorkspace<br/>/workspace 围栏"]
        LOCWS["LocalWorkspace<br/>cwd = workspace_dir, 放行外部路径"]
        TOOLS["tools/{read,write,edit,bash,codemode} + skills/tool"]
        LOAD["skills/loader.py<br/>单根(Sandbox) / 双根合并(Local)"]
    end

    subgraph store["持久层 & 本机文件系统"]
        MYSQL[("MySQL<br/>sessions · agent_local_dirs<br/>sandbox_bindings · session_skill_states")]
        HOST[("本机文件系统<br/>&lt;project_dir&gt; · ~/.agents/skills · /tmp")]
        OSB["OpenSandbox / 本地 Mock 目录"]
    end

    AGF --> API
    CSB --> API
    CMP --> API
    API --> DIR --> HOST
    API --> RM
    RM -->|"mode=sandbox"| SM --> SBXWS --> OSB
    RM -->|"mode=local"| LOCWS --> HOST
    SBXWS -.-> WSP
    LOCWS -.-> WSP
    RM --> LOAD --> WSP
    RM --> TOOLS --> WSP
    API --> MYSQL
    RM --> MYSQL
```

## 5. 时序：Local Session `start_run`

Sandbox 分支时序保持现状不变（见 `docs/arch/sandbox-architecture.md`）。Local 分支如下：

```mermaid
sequenceDiagram
    participant U as 用户(前端)
    participant API as POST /agents/{id}/runs
    participant R as RunManager.start_run
    participant DB as MySQL
    participant LW as LocalWorkspace
    participant FS as 本机文件系统
    participant L as agent_loop

    U->>API: {session_id?, content, mode:"local", workspace_dir}
    API->>R: start_run(...)
    R->>DB: 验 agent / session 归属与串行
    alt 新建 Session
        R->>DB: 校验 workspace_dir ∈ agent_local_dirs
    else 已有 Session
        R->>DB: 读取已落库的 session.mode 与 workspace_dir（忽略入参覆盖）
    end
    R->>FS: 校验 workspace_dir 为绝对路径且存在目录（失败 → RunSetupFailed 503）
    R->>LW: 构造 LocalWorkspace(root=workspace_dir)
    R->>FS: 读 <workspace_dir>/AGENTS.md（无则跳过）
    R->>FS: 扫描 <workspace_dir>/.agents/skills + ~/.agents/skills（项目优先）
    R->>DB: 落库 session(mode, workspace_dir) / run / 首条消息
    R->>R: build_registry(LocalWorkspace, catalog, ctx)
    R->>L: 后台执行 agent_loop（工具读写本机, codemode 用 /tmp 并在 finally 清理）
    L-->>R: 终局（completed/failed/cancelled）
    Note over R: Local 模式不回写 AGENTS.md、不写 sandbox_bindings
```

## 6. 接口、工具与前端交互契约

### 6.1 后端 API

- **`GET /api/v1/local/directories?path=&show_hidden=false`**（需登录）
  - `path` 为空时默认返回用户 Home 目录（`Path.home()`）;非空时须为绝对路径且存在目录,否则 400。
  - 返回 `{ current: str, parent: str | null, directories: [{ name, path }] }`（按名称排序,无权限目录跳过不炸接口）。
- **Agent CRUD（`POST/GET/PATCH /api/v1/agents`）**
  - `AgentCreate` / `AgentUpdate` / `AgentOut` 新增 `local_dirs: list[str]`（`Update` 缺省不改,传列表则整表替换）。
  - 校验每条路径：`os.path.isabs(p)` 且 `os.path.isdir(p)`,用 `os.path.realpath` 规范化并保序去重;非法/不存在返回 400 并附具体路径错误。
- **Run / Session（`POST /api/v1/agents/{id}/runs`, `GET /api/v1/sessions`, `GET /api/v1/sessions/{id}`）**
  - `CreateRunIn` 新增 `mode: Literal["sandbox", "local"] = "sandbox"`、`workspace_dir: str | None = None`。
  - `mode == "local"` 且新建 Session 时 `workspace_dir` 必填且须命中该 Agent 的 `local_dirs`（否则 400）;续聊已有 Session 时沿用 DB 里的 `mode`/`workspace_dir`。
  - `SessionSummaryOut` / `SessionDetailOut` 新增 `mode`、`workspace_dir`。

### 6.2 `Workspace` 协议与工具适配

- `Workspace` 协议（`server/sandbox/workspace.py` 或抽 `server/workspace.py`）增加只读属性 `mode: Literal["sandbox", "local"]`、`root: str` 及方法 `scratch_dir(name: str) -> str`：
  - `SandboxWorkspace`：`mode="sandbox"`, `root="/workspace"`, `scratch_dir(name)` 返回 `.codemode/{name}`。
  - `LocalWorkspace`（`server/local/workspace.py`）：`mode="local"`, `root=<workspace_dir>`, `resolve(path)` 将相对路径拼至 `root` 并 `os.path.normpath`（不拦逃逸）,`run()`/`start_background()` 以 `cwd=root` 启动子进程,`scratch_dir(name)` 返回系统 temp 下独立目录并在 `codemode` `finally` 中 `shutil.rmtree` 清理。
- `read`/`write`/`edit`/`bash`/`codemode` 保持执行逻辑零分支,仅按 `workspace.mode` / `workspace.root` 切换工具 `description` 与参数说明;`skill` 工具复用 `workspace.read_text`,天然支持读取 `<workspace_dir>/.agents/skills` 与 `~/.agents/skills` 资源。

### 6.3 前端交互

- **全站侧栏**：`Skills` 文案改为 `Sandbox Skills`。
- **AgentFormPage**：顶部保留名称;下方分「Sandbox 配置」（`AGENTS.md` + 绑定 Skills）与「Local 配置」（已添加项目目录列表 +「添加目录」弹窗：支持手动输入绝对路径与基于 `GET /api/v1/local/directories` 逐层点选）。
- **ConversationSidebar**：固定渲染 `Sandbox` 分组 + 各本地项目目录分组（组头带目录名、tooltip 显示完整路径、折叠切换与 `+` 快捷新建）。筛选单 Agent 时,其已配置的空目录也显示为空分组;历史会话指向已被移除的目录时保留分组展示。
- **Composer 下方运行环境栏**：
  - 草稿态：`Sandbox` / `Local` 切换;选 `Local` 时右侧显示目录选择按钮（弹窗列出该 Agent 的 `local_dirs`;若为空提示并提供跳转编辑 Agent 入口）;未选目录时禁用发送并显示提示。
  - 全局 `+ 新建对话` 建空白草稿默认 `Sandbox`;点击某分组 `+` 建空白草稿并自动预填对应 `mode` 与 `workspaceDir`（同步映射到 Composer 下方栏）。
  - 首条消息发送落库后,下方栏切换为只读标识（`Sandbox` 或 `Local · <目录名>`）。

## 7. 拟定文件树

```text
backend/server/
├── local/
│   ├── __init__.py
│   ├── workspace.py                  # 新建: LocalWorkspace(cwd=workspace_dir, 允许外部路径, scratch_dir 用 temp)
│   └── directories.py                # 新建: 绝对路径校验、规范化、只读列子目录
├── sandbox/workspace.py              # 修改: 抽/对齐 Workspace 协议(mode, root, scratch_dir)
├── db/
│   ├── models.py                     # 修改: ChatSession 加 mode/workspace_dir; 新增 AgentLocalDir
│   ├── agents.py                     # 修改: agent_local_dirs 读写与删除清理
│   └── sessions.py                   # 修改: create_session_and_run 持久化 mode/workspace_dir
├── api/
│   ├── app.py                        # 修改: 注册 local 路由
│   ├── schemas/{agents,sessions}.py  # 修改: local_dirs / mode / workspace_dir 字段
│   └── routes/{agents,sessions,local.py}  # 修改/新建: 目录浏览接口、Agent local_dirs、Run mode 透传
├── skills/loader.py                  # 修改: 新增本地双根扫描(项目 .agents/skills 覆盖 ~/.agents/skills)
├── tools/{read,write,edit,bash,builtin}.py  # 修改: 按 workspace.mode/root 适配描述文案与协议类型
├── tools/codemode/tool.py            # 修改: 改用 workspace.scratch_dir() 并在 finally 清理
├── agent/runner.py                   # 修改: start_run 按 session.mode 分流; Local 不写 binding、不回写 AGENTS.md
└── tests/
    ├── test_local_workspace.py       # 新建: LocalWorkspace 路径/外部访问/bash cwd/codemode 零残留
    ├── test_local_directories.py     # 新建: 绝对路径校验与列目录 API
    ├── test_skills.py                # 修改: 本地双根扫描及项目覆盖 ~/.agents/skills 用例
    ├── test_api_agents.py            # 修改: local_dirs 保存/去重/非绝对路径拒收
    ├── test_runner.py                # 修改: 同进程 Sandbox(含 Mock)与 Local 共存、AGENTS.md 只读、缺目录 503
    └── test_api_sessions.py          # 修改: mode/workspace_dir 创建、续聊锁定、越权/未配置目录报错
frontend/src/
├── components/layout/GlobalSidebar.tsx     # 修改: Skills → Sandbox Skills
├── features/agents/
│   ├── AgentFormPage.tsx                   # 修改: 拆 Sandbox 配置 / Local 配置 + 接入目录选择弹窗
│   └── LocalDirPickerDialog.tsx            # 新建: 绝对路径输入 + 后端列目录浏览弹窗
├── features/chat/
│   ├── ChatPage.tsx                        # 修改: 顶栏模式标识、透传环境栏与分组新建回调
│   ├── Composer.tsx                        # 修改: 底部模式切换 + Local 目录选择按钮 + 只读态
│   ├── ConversationSidebar.tsx             # 修改: Sandbox + 本地目录分组与组头 + 新建
│   └── useSessionManager.ts                # 修改: 草稿 mode/workspaceDir 状态、分组新建、发消息透传
└── lib/{api.ts,types.ts,chat-state.ts,agents-state.ts}  # 修改: 类型、接口、分组/校验纯函数(同步 .test.ts)
docs/harness-kit/specs/local-mode-2026-12-12/design.md   # 本文
```

## 8. 验收标准

- [ ] 同一后端进程内可同时跑 Sandbox Session（含 OpenSandbox 与本地 Mock）与 Local Session,互不干扰;Sandbox 现有回归全绿。
- [ ] 全局导航显示 `Sandbox Skills`,上传/编辑/版本功能与原来一致;Agent 表单拆为「Sandbox 配置」与「Local 配置」。
- [ ] Agent 添加 Local 目录拒绝相对路径、`~` 与不存在目录;可通过手输绝对路径或 `GET /api/v1/local/directories` 浏览添加。
- [ ] Local Session 的 `bash`/`read`/`write`/`edit` 以选定项目目录为 `cwd`,可读写项目外本机绝对路径;多 Session 可指向同一项目目录。
- [ ] Local Session 正确加载 `<cwd>/AGENTS.md`（不存在不报错）,运行中修改该文件后 run 结束不触发对象存储回写;不写 `sandbox_bindings` 与 `session_skill_states`。
- [ ] Local Session 同时发现 `<cwd>/.agents/skills` 与 `~/.agents/skills`,同名 Skill 项目目录生效,且 `skill` 工具可读取两处的 resource 文件。
- [ ] Local Session 执行 `codemode` 后项目目录内无 `.codemode` 残留,系统临时目录被清理。
- [ ] 前端全局新建默认 `Sandbox` 草稿可直发;Composer 下方切换 `Local` 后右侧显示目录选择按钮,未选目录禁用发送并提示;左侧分组头 `+` 新建自动带入对应模式与目录;首条消息后锁定为只读展示。
- [ ] 后端新增/修改测试按规范附意图注释,`pytest` 全绿;前端 `vitest` 与 `tsc`/`vite build` 全绿。

## 9. 风险点

| 风险 | 影响 | 对策 |
|---|---|---|
| Local 模式以宿主机进程权限执行任意命令与外部读写 | 误部署到多用户共享环境存在宿主机越权风险 | 明确为个人本机能力;后续若需公网部署再加服务级开关禁用 `local` |
| Session 创建后用户删除/重命名了本地项目目录 | 续聊时目录不存在导致工具异常 | `start_run` 每次校验目录存在,缺失直接 `RunSetupFailed`(503) 并提示 |
| 多 Local Session 并发操作同一项目目录 | 文件写冲突或 git 状态互相干扰 | 符合本机多会话预期（类多终端窗口）,不做目录级互斥锁 |
| `codemode` 异常中断遗留 `/tmp` 临时文件 | 长期积累少量脚本文件 | `finally` 尽力 `shutil.rmtree`,失败打 warning 不影响 run 终局 |
| Agent 移除某 `local_dir` 后已有历史 Local Session | 新建不可再选该目录,但旧会话仍需可见可续聊 | 仅新建 Session 校验 `∈ agent_local_dirs`;续聊只校验目录磁盘存在,前端仍为其保留分组 |
| 存量 MySQL 未执行 DDL | 启动或查询 `sessions`/`agent_local_dirs` 报列/表不存在 | 在 spec §3 给出完整向后兼容 DDL（`mode` 默认 `'sandbox'`）,无数据损毁 |
