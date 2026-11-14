# Agent AGENTS.md 设计

日期:2026-11-14 | 状态:已实现(backend pytest 270 绿、frontend vitest 50 绿、tsc/vite build 绿)

## 1. 目标与非目标

### 目标

- 每个 Agent 可拥有一份 AGENTS.md,在 Agent 详情页(新建/编辑)维护,替代原用户自设 system\_prompt。
- AGENTS.md 正文持久化到对象存储(经既有 `ObjectStorage` 协议,当前实现为七牛;后续换 TOS 只换实现),DB 只存内容哈希指针。
- 每次 run 启动时把该 Agent 的 AGENTS.md 注入当前 session 沙箱根目录 `/workspace/AGENTS.md`,并拼入 system prompt。
- 沙箱内的 AGENTS.md 可被 agent 本人经既有工具(write/edit/bash/codemode)修改;run 结束时改动回写对象存储,详情页与其他 session 下个 run 即见新版。
- 删除 `agents.system_prompt` 全链路(模型/API/前端/runner),system prompt 改由 AGENTS.md + skills 段拼装。

### 非目标

- 不做嵌套目录 AGENTS.md(子目录文件不读)、不读 `AGENTS.override.md`、`CLAUDE.md` 等同义文件,无 fallback;只认根目录一份。
- 不把整个 workspace 上传对象存储:普通工作文件维持现状,只活在 per-session 宿主机目录。
- 不做 AGENTS.md 版本历史/版本锁定(不同于 skills 的不可变版本模型);同一时刻只有一份当前版。
- 不新增工具、不拦截工具调用实现同步;不做 UI 实时推送(run 结束后详情页刷新可见)。
- 不引入迁移框架;存量库手工执行本文 DDL。

## 2. 核心决策


| 主题     | 决策                                                                                    |
| ------ | ------------------------------------------------------------------------------------- |
| 归属     | per-Agent 一份;Agent 决定内容,会话沙箱只是工作副本                                                    |
| 真源     | 对象存储是持久真源;DB `agents_md_hash` 是指针;沙箱文件是可改副本                                           |
| 对象 key | 哈希寻址:`agents/{agent_id}/{sha256}/AGENTS.md`(`full_key` 拼 `agent/` 前缀),先传对象后切指针,失败旧版无损 |
| 同步模型   | 双向受管:run 开始 `sync_down`、run 结束 `sync_up`,均按内容哈希比对;skills 维持原单向受管(只下行)不变               |
| 改动检测   | 不挂工具钩子;run 边界哈希结算覆盖 write/edit/bash/codemode 全部改法                                     |
| 冲突     | DB 指针 CAS(条件更新);落空不覆盖远端,本地版另存沙箱 `AGENTS.md.conflict`                                  |
| 上限     | 正文 32k 字符,UTF-8 严格解码;超限/坏编码在详情页保存时拒绝、在回写时不上传并留脏                                       |
| 凭证     | 对象存储 AK/SK 只在后端;沙箱不直连对象存储,注入/回写一律由后端 Runner 经 `SandboxWorkspace` 搬运                   |


## 3. 数据模型与 DDL

`Agent` 表删 `system_prompt`,加 `agents_md_hash`(空串 = 无 AGENTS.md)。不建新表;沙箱受管标记是文件,不落库。

存量库迁移(MySQL,`system_prompt` 删除不可逆,非空数据需先导出再删):

```sql
ALTER TABLE agents
    ADD COLUMN agents_md_hash VARCHAR(64) NOT NULL DEFAULT '' AFTER name;
ALTER TABLE agents
    DROP COLUMN system_prompt;
```

新建库完整表(与改后 ORM 一致):

```sql
CREATE TABLE agents (
    id             VARCHAR(36)  NOT NULL,
    name           VARCHAR(255) NOT NULL,
    agents_md_hash VARCHAR(64)  NOT NULL DEFAULT '',
    is_default     TINYINT(1)   NOT NULL DEFAULT 0,
    created_at     DATETIME     DEFAULT CURRENT_TIMESTAMP,
    updated_at     DATETIME     DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (id)
);
```

`agents_md_hash` 不建索引:详情查询与 CAS 更新均按主键 `id` 走。

## 4. 架构

```mermaid
graph LR
    subgraph fe ["前端"]
        form["AgentFormPage: AGENTS.md 编辑区"]
    end
    subgraph be ["后端"]
        api["api/routes/agents"]
        runner["agent/runner: RunManager"]
        amd["agents_md: publish / sync_down / sync_up"]
        store["db/agents: store + CAS 更新"]
        proto["storage: ObjectStorage 协议"]
    end
    subgraph ext ["外部"]
        obj[("对象存储 agent/ 前缀")]
        mysql[("MySQL agents")]
    end
    subgraph sbx ["Session 沙箱"]
        ws["/workspace/AGENTS.md + .agents/.managed-agents-md.json"]
    end
    form --> api --> amd --> proto --> obj
    api --> store --> mysql
    runner --> amd
    amd --> store
    amd --> ws
```

新模块 `server/agent/agents_md.py` 承载该概念的全部逻辑(key 推导、发布、双向同步、marker 读写),与 runner 同包,API 与 runner 分别 import 其发布与同步函数;不另建近名包,不设 `services/`;`api` 只做 parse → 调用 → 组装,`db/agents.py` 是唯一碰 SQL 的地方。

## 5. 时序

### 5.1 详情页保存

```mermaid
sequenceDiagram
    participant U as 用户(Agent 详情页)
    participant API as 后端 API
    participant OBJ as 对象存储
    participant DB as MySQL
    U->>API: PATCH /agents/{id} {agents_md}
    API->>API: 校验(≤32k 字符, UTF-8) + 算 sha256
    API->>OBJ: PUT agents/{id}/{hash}/AGENTS.md(已存在则跳过, put 内含 stat 复核)
    API->>DB: 更新 agents_md_hash = hash
    API-->>U: AgentOut(hash 已更新, 正文回填)
```

传空串 = 清空:DB hash 置空,尽力删旧对象。删除 Agent 时按当前 hash 推出 key 一并删对象。

### 5.2 run 生命周期:注入 → 执行 → 回写

```mermaid
sequenceDiagram
    participant R as RunManager.start_run
    participant S as 沙箱 workspace
    participant OBJ as 对象存储
    participant DB as MySQL
    participant L as agent_loop
    R->>S: ensure(session) + sync_skills(既有)
    R->>DB: 读 agent.agents_md_hash(remote_hash)
    R->>S: sync_down: 读本地文件与 marker, 按 §6 判定
    opt 需要下载
        R->>OBJ: GET agents/{id}/{remote_hash}/AGENTS.md, 校验哈希
        R->>S: 写 /workspace/AGENTS.md + marker
    end
    R->>R: 拼 system(AGENTS.md + skills 段) → 建 run, RunState 记 base_hash
    R->>L: agent_loop(agent 可经工具改 AGENTS.md)
    L-->>R: 终局事件(completed/failed/cancelled)
    R->>S: sync_up: 读本地文件算哈希, 与 base_hash 比
    opt 有改动
        R->>OBJ: PUT agents/{id}/{new_hash}/AGENTS.md
        R->>DB: CAS 更新 hash(base_hash → new_hash)
    end
    R->>R: _finish_and_publish 翻状态、发终局事件
```

拼装定稿(替代原 `system = agent.system_prompt` 起头的逻辑):

```python
sections = [s for s in (agents_md_text, render_skills_section(catalog)) if s]
system = "\n\n".join(sections)
prefix = [system_message(system)] if system else []
```

`prefix`/`seqs` 对齐、system 不落库、compaction 的 `prefix_len` 判定均不变。run 内改 AGENTS.md 当轮 prompt 不变,下个 run 生效。

## 6. 同步语义

标记文件:`/workspace/.agents/.managed-agents-md.json`(内容 `{agent_id, content_hash}`,沙箱本地状态,不上传)。`sync_down` 返回 `(prompt 正文, base_hash)`:


| 本地状态                         | sync\_down 行为                                         |
| ---------------------------- | ----------------------------------------------------- |
| 无本地文件,或本地哈希 == remote\_hash  | 按远端同步(必要时下载);`base_hash = remote_hash`                |
| 本地相对 marker 干净、远端被详情页改过      | 下载覆盖;`base_hash = remote_hash`                        |
| 本地是脏的(上个 run 回写失败遗留)         | 先尝试 sync\_up 补交,成功后以本地为基线                             |
| remote 为空、本地有未受管项目 AGENTS.md | 本地正文作 prompt,`base_hash = 本地哈希`,暂不上传;被 agent 改后于回写时采纳 |
| remote 非空、本地有未受管同名文件且内容不同    | 不覆盖、不删除;prompt 用远端正文,`logger.warning` 记录遮蔽            |


`sync_up` 挂在 `_finish_and_publish` 内、翻状态与摘注册表之前,三条终局路径共用:


| 情形                                      | sync\_up 行为                                                         |
| --------------------------------------- | ------------------------------------------------------------------- |
| 本地哈希 == base\_hash                      | 无操作,零存储请求(详情页在 run 期间的改版因此不会被冲掉)                                    |
| 有新内容                                    | PUT 新哈希对象 → CAS 切指针 → 更新 marker → 尽力删旧对象                            |
| 文件被删/清空                                 | CAS 把 hash 置空,删 marker 与旧对象                                         |
| 原先没有、run 中新建                            | CAS 从空指针命中,采纳为该 Agent 的 AGENTS.md                                   |
| CAS 落空(run 期间详情页或同 Agent 另一 session 先推) | 本地版存 `AGENTS.md.conflict`;下载远端胜出版覆盖本地并对齐 marker,避免下个 run 重复撞同一冲突    |
| PUT/CAS 抛错                              | run 照常终局,`logger.exception` 留痕,marker 不动;脏状态由下个 run 的 sync\_down 补交 |
| storage 未配置                             | 保存/注入按 §7 报错;回写打 error 日志并保留脏状态,不静默丢弃                               |


## 7. API 与前端

- `AgentCreate {name, agents_md?, skills}`、`AgentUpdate {name?, agents_md?, skills}`:`agents_md` 缺省 = 不改,空串 = 清除(沿用 `exclude_unset`)。
- `AgentOut` 只带 `agents_md_hash`;正文仅在单个 GET、创建、更新响应里回填(需一次对象存储 GET)。列表不回填正文,避免 N 个 agent N 次下载。
- 前端连带:`AgentFormPage` 的 system\_prompt 输入框换 AGENTS.md 编辑区(等宽字体,32k 上限校验);`AgentList` 以 hash 是否为空显示「已配置 AGENTS.md」标记;编辑页改为按既有 `GET /agents/{id}` 单查取正文(现为从列表查找,需改)。
- 存储未配置时:不带 `agents_md` 的创建/更新照常;带非空 `agents_md` 保存 → 503;run 时 DB 有 hash 但 Runner 无 storage → `RunSetupFailed`(与 skills 既有处理一致)。删除 Agent 时对象删除失败报可见错误,不留静默孤儿(尽力删旧对象等非关键清理除外)。

## 8. 拟定文件树

```text
backend/server/
├── agent/
│   ├── agents_md.py              # 新建:key 推导、publish_agents_md、sync_down/sync_up、marker
│   └── runner.py                 # 修改:RunState 加 agents_md_{workspace,agent_id,base_hash};start_run 调 sync_down 并改拼装;_finish_and_publish 调 sync_up
├── db/models.py                  # 修改:Agent 删 system_prompt,加 agents_md_hash
├── db/agents.py                  # 修改:create/seed 去 system_prompt 参数;新增 CAS 更新 agents_md_hash 的 store 函数
├── api/schemas/agents.py         # 修改:Create/Update/Out 字段替换
├── api/routes/agents.py          # 修改:create/patch/get/delete 接对象存储(保存/回填/清空/删对象)
└── tests/
    ├── test_agents_md.py         # 新建:发布/同步/回写/冲突/runner 集成
    ├── test_db_agents.py         # 修改:字段与 CAS 用例
    ├── test_api_agents.py        # 修改:agents_md 保存/读回/清空、未配置 503
    ├── test_api.py               # 修改:system 注入用例改设 AGENTS.md
    ├── test_runner.py            # 修改:_setup 去 system_prompt,加回写用例
    └── test_api_sessions.py      # 修改:_app 去 system_prompt 参数
frontend/src/
├── features/agents/AgentFormPage.tsx  # 修改:AGENTS.md 编辑区替代 prompt 输入
├── features/agents/AgentList.tsx      # 修改:展示列改已配置标记
├── features/agents/AgentsPage.tsx     # 修改:编辑页按 id 单查 Agent
└── lib/{api.ts,types.ts,agents-state.ts}  # 修改:字段与校验(各对应 .test.ts 同步)
docs/harness-kit/specs/agents-md-2026-11-14/design.md  # 本文
```

## 9. 验收标准

- [ ] 详情页新建/编辑 Agent 可填写 AGENTS.md 并保存;刷新后 GET 详情读回一致正文;清空后 hash 为空、对象删除。
- [ ] 对象落盘 key 为 `agent/agents/{agent_id}/{sha256}/AGENTS.md`,DB `agents_md_hash` 与正文 sha256 一致;`system_prompt` 字段在 API 响应与 DB 中均不存在。
- [ ] run 启动后沙箱 `/workspace/AGENTS.md` 内容与对象存储一致,marker 写入;假 LLM 收到的首条 system = AGENTS.md 正文 + skills 段(无其一时对应缺省,两者皆无时无 system 消息)。
- [ ] 无改动的 run 对对象存储 PUT 次数为 0;run 中经 edit/write 改 AGENTS.md,run 结束后 DB hash 更新、详情页读回新版;新建、删除文件分别被采纳、置空。
- [ ] run 期间详情页改版且 agent 也改文件:DB 保留先切指针者版本,沙箱留 `AGENTS.md.conflict`,run 仍 completed。
- [ ] 回写 PUT 人为失败:run 仍 completed 且有 error 日志;下个 run 启动时补交成功。
- [ ] 未受管的同名项目文件不被覆盖、不被删除;remote 为空时其正文作 prompt 且不自动上传。
- [ ] 存储未配置:带 `agents_md` 保存返回 503,不带则正常;DB 有 hash 的 run 返回 503 且不建 session/run 记录。
- [ ] 新增/修改测试按仓库规范带意图注释,`backend` 全量 pytest 绿;前端相关 vitest 绿。

## 10. 风险点


| 风险                                    | 影响                        | 对策                                               |
| ------------------------------------- | ------------------------- | ------------------------------------------------ |
| 同 Agent 多 session 并发改 AGENTS.md 必然分叉  | 后写者进冲突分支,需人工合并            | CAS + `AGENTS.md.conflict`;单用户场景可接受,不做三方自动合并     |
| 回写失败后 session 被删,脏改动随沙箱目录丢失           | agent 的修改未落对象存储           | 回写失败留 error 日志;窗口仅限「失败 + 补交前删 session」,可接受       |
| 删 `system_prompt` 列不可逆                | 存量 prompt 数据丢失            | DDL 执行前导出非空值,逐个转存 AGENTS.md                      |
| AGENTS.md 进入 system role 且可被 agent 自改 | agent 可改写自身下轮指令(自举)       | 这是需求本身;32k 上限与哈希留痕可审计,不做内容审查                     |
| 详情页编辑与 run 回写并发                       | 详情页保存无乐观锁,可能被随后的 CAS 基线误判 | 保存走无条件更新;agent 侧 CAS 以 base\_hash 拦截,冲突副本保留,不静默丢 |
| 对象存储 GET 进 run 启动关键路径                 | 存储慢直接拖慢每轮启动               | 单文件小体积;本地哈希命中时跳过下载;失败按既有 RunSetupFailed 收敛       |


