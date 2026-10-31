# OpenSandbox 沙箱与 Skills 库接入设计

日期:2026-10-31 | 状态:已对齐(harness-brainstorm 产出,含 Pencil 设计稿 `frontend/designs/agent-website.pen`)

## 1. 目标与非目标

### 目标
- 后端连接自部署 OpenSandbox;`read/write/edit/bash/skill` 全部在当前 session 的沙箱内执行,宿主机不再直接读写工作区。
- 每个 ChatSession(用户与某个 Agent 的一段对话)绑定一个长期保留的工作区;沙箱计算实例可销毁重建,文件不丢。
- Skills 成为可管理资产:中央库上传 → 版本化存对象存储 → Agent 绑定具体版本 → 每次 run 前注入 session 沙箱 → system prompt、`/skill:` 展开与 `skill` 工具同源消费。
- Skill 详情支持查看文件、编辑草稿、保存、校验、发布新版本与查看绑定 Agents;已发布版本不可变,发布不自动升级任何 Agent。
- 工具执行收敛到 per-run `ToolDispatcher`,为后续 codemode 的嵌套调用预留同一分发路径(本期不实现 codemode)。
- 前端落地设计稿:全局侧边栏新增 Skills tab(`G2Rrw6`)、Skills 管理页(`y2M9z`)、Skill 详情页(`l4L0E`)、Agent 详情页绑定区(`w7SfV` 内 `wNbzE`)。

### 非目标
- 不做 codemode 工具、不做 deferred/tool_search、不做 `only` 模式。
- 不按 Agent 区分镜像/资源/网络:全局固定一个沙箱镜像,Agent 之间只差 `system_prompt`、绑定的 skills 与各自 session 的文件。
- 不改存量表结构、不引入 Alembic;新能力全部用侧表承载(见 §5)。
- 沙箱不直连对象存储、不持有七牛 AK/SK 或下载 URL;对象存储只由后端访问。
- 不做多沙箱宿主机调度、预热池、GPU、浏览器/桌面沙箱。

## 2. 核心决策

| 主题 | 决策 |
|---|---|
| 沙箱身份 | `session_id` 是稳定身份;OpenSandbox 返回的 `provider_sandbox_id` 只是可变句柄 |
| 工作区 | 宿主机 `/data/opensandbox/sessions/<session_id>/` 长期保留,只把该子目录挂到沙箱 `/workspace`;严禁挂整个 `/data/opensandbox` |
| 生命周期 | 同 session 复用存活沙箱;空闲超时销毁计算实例;目录与绑定记录保留,下次 run 重挂恢复 |
| 执行入口 | LLM 的直接工具调用一律 `ToolRegistry.execute()`(JSON 包装)→ `ToolDispatcher.dispatch()`(结构化)→ `Tool.fn` → `SandboxWorkspace` |
| Skills 来源 | 运行时只认沙箱内 `/workspace/.agents/skills`;后端本地 `~/.agents/skills` 不再扫描 |
| Skills 权威源 | DB 管元数据/关系,七牛对象存储管文件本体,session 目录是运行时物化副本 |
| 版本模型 | 已发布版本不可变;编辑只改草稿;发布生成下一版本;Agent 绑定锁定版本、显式升级,下个 run 生效 |
| 失败策略 | 沙箱创建或 skill 同步失败 → run 在建正式记录与调模型前失败;禁止回退宿主机本地执行 |

## 3. 架构

```mermaid
graph LR
    subgraph ctrl ["后端控制面(宿主)"]
        api["api routes / schemas"]
        runner["agent/runner: RunManager"]
        disp["tools/dispatcher: per-run 分发"]
        reg["tools/registry: schema + JSON 包装"]
        sm["sandbox/manager: 沙箱生命周期"]
        ws["sandbox/workspace: 窄接口"]
        sk["skills: 解析/展开/工具"]
        lib["skills/library + sync: 库与注入"]
        store["storage: ObjectStorage 接口"]
        db["db stores(唯一碰 SQL)"]
    end
    subgraph ext ["外部服务"]
        osb["OpenSandbox Server"]
        qiniu["七牛 lordmoon-space / agent/"]
        mysql[("MySQL")]
    end
    subgraph sbx ["Session 沙箱(固定镜像)"]
        execd["execd: commands / files"]
        work["/workspace = 宿主 session 子目录"]
    end
    api --> runner --> reg --> disp --> ws --> osb --> execd --> work
    runner --> lib --> store --> qiniu
    lib --> db --> mysql
    runner --> sk --> ws
```

要点:
- 新增领域包 `server/sandbox/` 与 `server/storage/`,不设 `services/`(守 `backend-logic-placement`);OpenSandbox 与七牛 SDK 类型只许出现在各自适配层。
- `ToolDispatcher` 持有工具定义表与 `ExecutionContext{user_id, agent_id, session_id, run_id, workspace, source}`;负责查工具、参数校验、授权、sequential 串行锁、异常收敛为结构化 `ToolOutcome{ok, value, error}`。具体业务仍在各 `Tool.fn`(如 read 分页、edit 唯一性校验)。
- `ToolRegistry` 变薄:按上下文生成 LLM schemas,`execute()` 调 dispatcher 后序列化为既有 `{result}`/`{error}` JSON 字符串;`agent/loop.py` 接口与消息落库契约不变。`RunState` 持有本 run 的 registry,`_before_request` 的 token 估算改用它。
- `get_current_time` 仍是宿主无状态工具;其余五个工具绑 `SandboxWorkspace`。文件工具路径以 `/workspace` 为根并拒绝规范化后逃逸;`bash` 在沙箱内执行,保留 30s 默认超时与 64KB 输出截断。

## 4. 时序

### 4.1 上传 → 绑定 → run 前注入

```mermaid
sequenceDiagram
    participant U as 管理员/用户
    participant API as 后端 API
    participant OBJ as 七牛对象存储
    participant DB as MySQL
    participant R as RunManager
    participant S as OpenSandbox/沙箱
    U->>API: 上传 ZIP(可含多个 SKILL.md)
    API->>API: 安全解压 + 严格校验 + 算 SHA-256/manifest
    API->>OBJ: 上传不可变 artifact.tar.gz
    API->>DB: stat 复核后写 skills + skill_versions(同名新版本,同 hash 幂等)
    U->>API: Agent 保存 skills 绑定(锁定 version_id)
    API->>DB: 事务替换 agent_skills
    U->>R: 发起 run
    R->>S: ensure(session):重连或新建,挂 session 子目录到 /workspace
    R->>DB: 读绑定 → 期望 manifest
    R->>OBJ: 仅下载新增/变更版本 artifact
    R->>S: 校验后写 staging,替换 .agents/skills/<name>,最后写 .managed-skills.json
    R->>DB: 回写 session_skill_states
    R->>S: 扫描沙箱 skills → 本 run catalog 快照
    R->>R: 拼 system prompt + /skill: 展开 → 建 run → agent_loop(全量经 Dispatcher)
```

- 顺序调整:现有 `start_run` 先扫本地 catalog 再建 session/run;新流程对已有 session 先验归属,对新 session 先生成 `session_id`(store 建行函数接受外部 id),ensure 与同步成功后才展开消息并落库。
- 同步语义:期望清单来自 `agent_skills`;沙箱内 `.agents/skills/.managed-skills.json` 是实际状态真源,DB 记录是镜像。只删除上次受管且已解绑的目录;未受管的手工文件保留(可直接往 session 挂载目录放 `SKILL.md` 测试),同名时受管版本优先。manifest 无变化则跳过下载与写入。
- 同 session 同时只有一个 run(既有约束),同步与工具调用不会并发写同一工作区。沙箱句柄失效时按绑定重建并重挂同目录;沙箱上打 `agent.session_id` 等 metadata 便于对账找回。

### 4.2 草稿编辑与发布

```mermaid
sequenceDiagram
    participant U as 用户(Skill 详情页)
    participant API as 后端 API
    participant OBJ as 七牛对象存储
    participant DB as MySQL
    U->>API: 打开详情(文件树来自 manifest)
    API->>OBJ: 无草稿时按需取已发布 artifact 文件;有草稿取 draft 文件
    U->>API: 首次保存 → 创建草稿(物化 base 版本文件到 draft 前缀)
    U->>API: 保存文件(revision 乐观锁)
    API->>OBJ: 写 draft 单文件 → 更新 draft manifest/content_hash
    U->>API: 发布
    API->>API: 行锁 skill;校验草稿;与 base 相同或 base 已非最新 → 拒绝
    API->>OBJ: 打包规范化 artifact 并上传 + stat 复核
    API->>DB: 事务插入下一版本 + 更新 skills 快照 + 删除草稿行
    API->>OBJ: 异步清理 draft 对象(失败成孤儿,可再清理)
```

- 「编辑信息」即编辑草稿 `SKILL.md` 的 frontmatter,不直改 `skills` 表;发布时才同步 name/description 快照。文本文件可编辑,二进制文件只查看元信息与重新上传。
- 对象先落稳、DB 后记账:DB 失败只留孤儿对象;DB 已记账则对象必已复核存在。发布后已绑定 Agent 不自动升级,详情页提示去 Agent 详情改绑。

## 5. 数据模型(只加侧表,存量表零改动)

| 新表 | 关键字段/约束 |
|---|---|
| `skills` | `id` PK、`name` 唯一、`description` 快照、`status(active/archived)`、`created_by`、时间戳 |
| `skill_versions` | `skill_id`+`version_no` 唯一、`skill_id`+`content_hash` 唯一、`artifact_key`、`manifest` JSON、`file_count`、`size_bytes`、`published_by/at`;只存已发布版本,存在即 Ready |
| `skill_drafts` | `skill_id` 唯一(同时至多一份草稿)、`base_version_id`(复合 FK 到版本)、`storage_prefix` 唯一、`manifest`、`content_hash`、`revision` 乐观锁 |
| `agent_skills` | PK(`agent_id`,`skill_id`)、复合 FK(`skill_id`,`skill_version_id`)保证版本归属、`position` 唯一于 Agent 内 |
| `session_skill_states` | `session_id` PK、已注入 `manifest`/`manifest_hash`、`applied_at` |
| `sandbox_bindings` | `session_id` PK、`user_id`、`agent_id`、`provider_sandbox_id` 唯一可空、`host_path` 唯一、`workspace_path=/workspace`、`status`、`last_used_at` |

- 当前发布版本 = 该 skill 最大 `version_no`,不在 `skills` 冗余存指针。删除 session 时 store 顺带清理两张 session 侧表;宿主机目录按长期保留不删。
- 建表沿用启动时 `create_all`:只建新表,不给存量表加列,现网零迁移。完整 DDL 以实现 PR 为准,字段与约束以本表为契约。

## 6. 对象存储(七牛,公共空间)

- 依赖:`cd backend && uv add qiniu`(改 `pyproject.toml`/`uv.lock`)。配置走 `.env`:`QINIU_ACCESS_KEY`、`QINIU_SECRET_KEY`;`QINIU_BUCKET=lordmoon-space`、`QINIU_PREFIX=agent/`、`QINIU_DOWNLOAD_DOMAIN=tnrg7ilv7.hn-bkt.clouddn.com`(http) 写 `.env.example` 占位/默认值,AK/SK 不进仓库。
- Key 布局(存储层强制拼 `agent/` 并拒绝 `..`/绝对路径):已发布 `agent/skills/<skill_id>/versions/<version_id>/artifact.tar.gz`;草稿 `agent/skills/<skill_id>/drafts/<draft_id>/files/<相对路径>`。DB 只存完整 key,不存 URL。
- 上传:后端用 AK/SK 生成限定单 key 的 upload token,`put_data`/`put_file_v2` 上传后 `BucketManager.stat` 复核;内容哈希用自算 SHA-256,不用七牛 etag。下载:公共空间直拼 `http://<domain>/<key>` GET,不做私有签名。七牛 SDK 同步调用统一 `asyncio.to_thread` 包装。
- 安全前提:公共空间下任何拿到完整 URL 的人可下载,Skill 包内禁止放密钥/`.env`/凭证;AK/SK 只在后端,不下发前端与沙箱。测试域名仅联调用,不承诺生产 SLA 与流量。
- `server/storage/` 提供 `ObjectStorage` 接口(`put/get/exists/delete/list`)+ 七牛实现 + 本地实现;`skills` 业务只依赖接口,便于测试注入 fake。

## 7. 后端接口与规则

| 接口 | 行为 |
|---|---|
| `POST /api/v1/skills/uploads` | multipart ZIP 导入;任一 skill 校验失败整批拒绝并指明路径;不执行包内脚本 |
| `GET /api/v1/skills`、`GET /api/v1/skills/{id}` | 列表/详情聚合:元数据、最新版本、版本历史、绑定 Agents、草稿摘要 |
| `GET /api/v1/skills/{id}/files` | 按 `version_id` 或 `draft` 返回文件树与文本内容(来自 manifest + 对象存储) |
| `POST /api/v1/skills/{id}/draft`、`PUT/DELETE /api/v1/skills/{id}/draft/files/{path}` | 建草稿、保存/删除草稿文件;`revision` 不符返回 409 |
| `POST /api/v1/skills/{id}/publish` | 校验并发布下一版本;无变更或 base 冲突返回 4xx |
| Agent 创建/更新/详情 | schema 增 `skills:[{skill_id, version_id}]`;保存时校验版本 Ready 并事务替换绑定 |

- 导入/草稿校验复用 `skills/loader.py` 的 frontmatter 与 name 纯函数;运行时扫描宽容跳过坏 skill,导入则严格整批失败,两者不混用。
- `skill` 工具:正文取本 run catalog 快照,`resource` 经 workspace 读且必须落在该 skill 目录内;返回 `skill_root` 用逻辑路径 `/workspace/.agents/skills/<name>`,不暴露宿主机路径。
- OpenSandbox 服务端前置(部署侧,非本项目代码):设 `server.api_key`、`storage.allowed_host_paths=["/data/opensandbox"]`;后端 settings 增 `OPEN_SANDBOX_DOMAIN`、`OPEN_SANDBOX_API_KEY`、`SANDBOX_IMAGE`(固定镜像)、`SANDBOX_HOST_ROOT=/data/opensandbox`、`SANDBOX_WORKSPACE_ROOT=/workspace`、`SANDBOX_IDLE_TIMEOUT_SECONDS=1800`。生产建议 secure runtime 用 gVisor(`runsc`)。

## 8. 前端(按 Pencil 设计稿实现)

- 全局侧边栏加 Skills tab(`G2Rrw6`,顺序 对话 → Agents → Skills → 设置),新增路由 `/skills` 与 `/skills/:id`;`App.tsx` 的页面常驻/隐藏策略纳入 Skills 页。
- Skills 管理页(`y2M9z`):标题、上传 ZIP 区、搜索、表格(Skill 名称/描述/最新版本+hash/绑定 Agents/更新/Ready 状态)。
- Skill 详情页(`l4L0E`):返回、元信息 chips、文件树 + 文本编辑器(预览/编辑、未保存标记、保存草稿、校验条)、发布与版本区、绑定 Agents 区(只读概览 + 跳 Agent 详情改绑)。
- Agent 表单页(`AgentFormPage`,对应 `w7SfV/wNbzE`):名称与系统提示词之下加「绑定 Skills」:已选计数、已绑列表(名称/描述/版本选择/移除)、从库添加;随 Agent 保存一并提交,副标题去掉「立即生效」表述。

## 9. 文件树(新增/修改)

```
backend/pyproject.toml, backend/uv.lock        # 改:uv add qiniu;另加 opensandbox SDK
backend/.env.example                           # 改:OPEN_SANDBOX_* / SANDBOX_* / QINIU_* 占位
backend/server/settings.py                     # 改:沙箱与七牛配置字段
backend/server/storage/{__init__,base,qiniu,local}.py  # 新增:ObjectStorage 接口与实现
backend/server/sandbox/{__init__,manager,workspace}.py # 新增:连接/生命周期/工作区窄接口
backend/server/tools/dispatcher.py             # 新增:ToolDispatcher/ExecutionContext/ToolOutcome
backend/server/tools/registry.py               # 改:变薄为 schema + JSON 适配,委托 dispatcher
backend/server/tools/builtin.py                # 改:组装函数改绑 workspace/dispatcher
backend/server/tools/{read,write,edit,bash}.py # 改:底层本地文件/subprocess → SandboxWorkspace
backend/server/skills/loader.py                # 改:解析纯函数复用 + 沙箱异步扫描入口
backend/server/skills/{library,sync}.py        # 新增:导入/草稿/发布 与 run 前注入同步
backend/server/skills/tool.py                  # 改:绑 catalog 快照 + workspace,resource 围栏保留
backend/server/skills/expand.py, prompt.py     # 不变(消费同一 catalog 快照)
backend/server/db/models.py                    # 改:只新增 6 张侧表模型
backend/server/db/{skills,sandboxes}.py        # 新增:对应 store(唯一碰 SQL)
backend/server/db/sessions.py                  # 改:建 session 接受外部 id;删 session 清侧表
backend/server/api/schemas/{agents,skills}.py  # 改 agents 绑定字段;新增 skills schema
backend/server/api/routes/{agents,skills}.py   # agents 透传绑定;新增 skills 路由
backend/server/api/app.py                      # 改:装配 storage/sandbox manager 与 routes
backend/server/agent/runner.py                 # 改:ensure→同步→扫描→展开→建 run;per-run registry 进 RunState
backend/server/tests/test_{storage,sandbox,dispatcher,skills_library,skills_sync}.py # 新增(每用例带意图注释)
backend/server/tests/test_{tools,skills,runner,api_agents}.py # 改:既有契约回归
frontend/src/lib/{routes,types,api}.ts         # 改:skills 路由/类型/接口函数
frontend/src/components/layout/GlobalSidebar.tsx # 改:Skills tab
frontend/src/features/skills/{SkillsPage,SkillDetailPage}.tsx # 新增:管理页与详情页
frontend/src/features/agents/AgentFormPage.tsx # 改:绑定 Skills 区块
frontend/src/features/agents/AgentsPage.tsx, frontend/src/App.tsx # 改:skills 路由接入
frontend/src/lib/skills-state.ts(+test)        # 新增:绑定选择/草稿状态纯函数(按需)
```

## 10. 验收标准

- [ ] **沙箱执行**:`read/write/edit/bash` 均作用于沙箱 `/workspace`;后端本地同名目录不变;沙箱销毁重建后文件仍在;两 session 文件互不可见。
- [ ] **Dispatcher 单入口**:直接调用经 registry→dispatcher;未知工具/缺参/类型错/工具异常均为既有 `{error}` JSON,loop 不中断;sequential 工具不并发冲突。
- [ ] **Skills 注入**:绑定后首个 run 同步文件到 `.agents/skills`,system prompt 含 name/description、`/skill:` 可展开、`skill` 工具可读正文与围栏内 resource;解绑后下个 run 受管目录被删,手工文件保留。
- [ ] **上传与版本**:多 skill ZIP 导入生成版本;同内容再传幂等;坏包整批拒绝且指出文件;发布生成下一版本且旧版本内容/hash 不变;已绑定 Agent 不自动升级。
- [ ] **草稿隔离**:草稿编辑不影响已发布版本与正在运行的 run;`revision` 冲突返回 409;发布无变更被拒。
- [ ] **对象存储**:所有 key 以 `agent/skills/` 开头;越界 key 被拒;AK/SK 缺失时明确报未配置;DB 中无签名 URL。
- [ ] **失败收敛**:OpenSandbox 不可达或同步失败时 run 不产生正式消息、不调模型、不回退本地;下个 run 重试成功。
- [ ] **前端**:侧边栏 Skills 入口三页一致;管理页可搜索/上传;详情页可看文件、存草稿、发布;Agent 表单可增删改绑版本并保存回显。
- [ ] **测试纪律**:行为改动附 pytest/vitest 测试且每用例带意图注释(守 `general-test-required`);既有测试全绿。

## 11. 风险点

| 风险 | 缓解 |
|---|---|
| 挂载整个 `/data/opensandbox` 致跨 session 泄漏(#750 类问题) | 服务端白名单只给该根,后端只挂 `sessions/<session_id>` 子目录;API key 必设且仅后端持有 |
| 公共空间 URL 可被猜测/转发下载 | key 含 UUID 且只存后端;Skill 禁放敏感内容;将来可切私有空间 + 自定义域名,只改 storage 实现 |
| 同步半成品被当正式 catalog | staging 写入 + 最后更新 `.managed-skills.json`;失败不建 run,下个 run 幂等重试 |
| 已发布 artifact 与 DB 不一致 | 对象先上传并 stat 复核、DB 后记账;孤儿对象可清理;注入前再验 SHA-256 |
| 运行时手改受管 skill 文件 | 下个 run 同步按 manifest 检出并恢复;草稿/发布只认对象存储与 DB |
| OpenSandbox SDK 同步阻塞事件循环 | storage 与沙箱客户端的阻塞调用走线程/异步 SDK;bash 超时与取消语义在 workspace 接口层定死 |
| 无迁移工具下误改存量表 | 本期只加侧表;任何给存量表加列的想法需另行立项并写 ALTER 方案 |

## 12. 实现顺序建议

1. `storage/`(七牛+本地 fake)与 settings → 2. `sandbox/` manager/workspace + 手工冒烟 → 3. Dispatcher 拆分与四工具迁移(保既有测试契约)→ 4. skills 沙箱扫描 + runner 时序改造 → 5. DB 侧表 + library(上传/草稿/发布)→ 6. sync 注入 → 7. API → 8. 前端三页一区。每步按 TDD:先写带注释的失败测试,再实现。
