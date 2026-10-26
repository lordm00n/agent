# Agent Skill 能力设计(后端 agent 层)

日期:2026-10-26 | 状态:已批准(harness-brainstorm 流程产出)

参照系:pi 的 skills 机制(元数据进 system prompt + 按需加载全文)、codex 的 skills extension(专用 skill tool)。本项目取两者并集:pi 式 prompt 注入做隐式路由,专用 skill tool 做内容加载(沙箱就绪),外加服务端 `/skill:name` 预处理做显式调用。

## 1. 目标与非目标

### 目标
- **隐式通道**:启动时扫描 skill 目录,把 name + description 注入 system prompt(`<skills>` 段);模型判断任务匹配后调 `skill` 工具加载 SKILL.md 全文(progressive disclosure)。
- **skill tool**:`skill(name, args?, resource?)`,name 寻址,服务端解析路径;读 SKILL.md 正文及 skill 目录内的引用文件。
- **$ARGUMENTS 模板替换**:SKILL.md 中的 `$ARGUMENTS` 占位符由 `args` 参数替换(唯一占位符,不做 `$@`)。
- **显式通道**:聊天请求中识别 `/skill:name args`(任意位置),服务端预处理展开为 `<loaded_skill>` 块,不依赖模型自觉。
- 沙箱就绪:工具契约用 name 寻址、路径解析收敛在服务端 loader;未来换沙箱 root 只动 loader,契约不变。

### 非目标
- 不做前端交互(本次纯后端)。
- 不做 `disable-model-invocation`(所有 skill 对模型可见)。
- 不做远程/cloud skill 来源、分页、`skills.list`(codex 需要这些是因为有 executor/cloud 来源;本地文件场景是 YAGNI)。
- 不做 `$@` 占位符。
- 不做 skill 内容缓存(每次请求实时扫描,目录小,成本可忽略)。

## 2. 架构

```mermaid
graph LR
    subgraph req ["chat 路由 · 每次请求"]
        scan["loader: 扫描 roots → SkillCatalog"]
        pr["prompt: 渲染 skills 段,追加到 system prompt"]
        ex["expand: /skill:name 展开,处理最后一条 user 消息"]
    end
    subgraph tools ["tools 既有代码"]
        reg["registry 围栏"]
        st["skills/tool.py: skill 工具"]
    end
    subgraph roots ["skill roots"]
        u["~/.agents/skills/"]
        p["cwd 下的 .agents/skills/"]
    end
    u & p --> scan
    scan --> pr & ex
    pr --> sys["system prompt"]
    ex --> msgs["user 消息"]
    sys & msgs --> loop["agent loop"]
    loop --> reg --> st
    st -->|"执行时实时解析 name→路径"| scan
```

要点:
- **独立领域包 `backend/server/skills/`**,不放 `tools/` 下:loader 被 chat 路由(prompt 注入)和 skill tool(name 解析)双端共用,是 skills 领域的共享内核;`tools/` 的边界是"模型可调用的工具",把 loader/prompt 放进去会让 chat.py 从工具包 import 非工具的东西。
- **registry 是 app 级单例**(工具工厂闭包绑定 cwd,启动时组装),skill tool 执行时实时调 loader 解析,不持启动时快照 —— skill 目录在会话中可以变化。
- **name 寻址是沙箱就绪的关键**:模型从不接触绝对路径;将来 root 换成沙箱挂载点,只改 loader 的 roots 解析。

## 3. 时序:一次聊天请求的双通道

```mermaid
sequenceDiagram
    participant C as 客户端
    participant A as chat 路由
    participant L as skills/loader
    participant M as 模型
    C->>A: messages(最后一条 user 含 /skill:foo bar)
    A->>L: 扫描 roots → catalog
    A->>A: expand(最后一条 user 消息):移除命令子串,尾部追加 loaded_skill 块
    A->>A: system prompt + skills 段(name/description)
    A->>M: 流式请求
    alt 任务匹配某个 skill 的 description
        M->>A: tool_call skill(name, args?, resource?)
        A->>L: catalog 按 name 解析路径
        L-->>A: SKILL.md 内容($ARGUMENTS 替换) / resource 文件
        A-->>M: {content, skill_root}
    else 显式块已含全文
        M-->>C: 直接按 skill 指令行事(省一轮工具调用)
    end
```

## 4. 文件树

```
backend/server/skills/            # 新增:skills 领域包
├── __init__.py
├── loader.py                     # 扫描 + frontmatter 解析 + name 校验 → SkillCatalog
├── prompt.py                     # skills 段渲染(隐式通道)
├── expand.py                     # /skill:name 展开(显式通道)+ $ARGUMENTS 替换
└── tool.py                       # make_skill_tool(cwd) → Tool,注册进 registry

backend/server/api/routes/chat.py # 修改:注入 skills 段 + expand 最后一条 user 消息
backend/server/tools/builtin.py   # 修改:default_registry 注册 skill 工具
backend/server/tests/test_skills.py # 新增:测试(见 §6)
```

## 5. 关键契约

### 5.1 Discovery(loader)
- roots:`~/.agents/skills/`(用户级)+ `<cwd>/.agents/skills/`(项目级),用户级先扫描、同 name 先到先得。
- 递归发现;含 `SKILL.md` 的目录即 skill root,不再深入;跳过隐藏目录。
- frontmatter 只认 `name` + `description`(YAML 子集:`---` 包裹的 `key: value`);`name` 缺省回退目录名。description 缺失 → 不加载。
- name 校验(Agent Skills spec):`^[a-z0-9-]+$`,不以 `-` 开头/结尾,无连续 `-`,≤64 字符;不合法 → 不加载(本次仅日志,不做诊断通道)。

### 5.2 skill tool
```python
skill(name="github-work", args="#1234", resource=None)
```
- 返回 `{content, skill_root}`;`skill_root` 供模型解析 skill 内脚本/资源的绝对路径(bash 执行脚本需要)。
- `resource` 是相对 skill 目录的路径,`os.path.realpath` 约束在 skill 目录内,越界 → error;内容带行数上限(对齐 read 工具截断风格)。
- `args` 触发 $ARGUMENTS 替换(见 5.4);`resource` 文件原样返回(引用文件是静态资料,不做模板化)。
- 失败全走 registry 围栏:`{"error": ...}`。

### 5.3 /skill:name 展开(expand,服务端预处理)
- 识别正则:`(?:^|\s)/skill:([a-z0-9-]+)`,命令前必须是行首或空白(避免误吃 URL);只处理**最后一条 user 消息**(历史消息里的既有块原样保留,天然幂等)。
- **args = 命令名之后到行尾的文本;换行即边界**。句中命令会吞掉同行剩余文本 —— 这是明确契约:被吞文本经 $ARGUMENTS 替换或 `User request:` 附加保底不丢;新行内容不受影响。
- 展开动作:从原文移除命令子串,消息尾部按出现顺序追加块:
  ```
  <loaded_skill name="foo" args="bar">
  ...SKILL.md 全文($ARGUMENTS 已替换)...
  </loaded_skill>
  ```
- 未知 name:原文不动,尾部追加 `<skill_error name="foo">skill not found</skill_error>`(确定性反馈,模型据此向用户澄清)。
- 同一消息多个命令 → 多个块;不经过 tool 调用(省一轮)。

### 5.4 $ARGUMENTS 替换语义(expand 与 tool 共用同一函数)

| SKILL.md 含 $ARGUMENTS | 调用时传 args | 行为 |
|---|---|---|
| 有 | 有 | 全部替换 |
| 有 | 无 | 替换为空串 |
| 无 | 有 | 尾部附加 `\n\nUser request: <args>` |
| 无 | 无 | 原样返回 |

替换只作用于 SKILL.md 本体。

### 5.5 prompt 注入(prompt)
- skills 段:每个 skill 一行 name + description + 触发说明("任务匹配 description 时调 skill 工具加载全文")。
- 只含元数据,不含正文;无 skills 时不注入任何内容。

## 6. 验收标准(测试场景,均带意图注释,风格随 test_loop.py)

- [ ] **prompt 注入可见**:tmp_path 造两个假 skill 目录(其一含 $ARGUMENTS 模板),断言 system prompt 尾部含 skills 段、段内只有 name/description 无正文、无 skill 时零注入。
- [ ] **$ARGUMENTS 四象限**:替换 / 空串 / User request 附加 / 原样,tool 与 expand 双通道各测(同一契约两个入口)。
- [ ] **任意位置识别**:命令分别在消息开头 / 句中(验证行尾截断:同行剩余进 args,新行散文保留)/ 行尾后接新行 / 同一行两个命令;断言命令子串移除、散文原样、块按序追加。
- [ ] **loader 边界**:缺 description 不加载;name 不合法不加载;同名先到先得;SKILL.md 目录不递归、无 SKILL.md 目录递归。
- [ ] **未知名字**:追加 skill_error 块,原文不动。
- [ ] **resource 围栏**:`../` 越界 error;合法相对路径正常读。
- [ ] **幂等**:历史消息含既有块 + 最后一条 user 无命令 → 不再展开。
- [ ] **注册集成**:skill tool 可按名执行,失败降级 `{"error": ...}`,loop 不中断。

## 7. 风险点

| 风险 | 缓解 |
|---|---|
| 正则误吃 URL 里的 `/skill:` | 边界要求(行首或空白前缀)锁进测试 |
| 句中命令吞行被用户误解 | 契约文档化(§5.3):换行即边界,被吞文本保底不丢 |
| skill 数量多撑大 prompt | 只注入 name+description 元数据;无 skills 零注入;后续需要时再加数量上限 |
| 每次请求扫描 roots 的开销 | 本地小目录,实测可忽略;不做缓存(会话中 skill 可变)|
| skill 文件是磁盘上的指令(prompt 注入面) | 信任模型同 AGENTS.md 项目上下文;未知项目 skill 的审查留给项目信任机制(未来)|
| frontmatter 解析器过度设计 | 只支持平铺 `key: value`,遇到复杂 YAML 视为无该字段 |

## 8. 实现顺序建议(TDD)

1. `loader.py` + 测试(发现/校验/先到先得)→ 2. `prompt.py` + 测试(渲染/零注入)→ 3. `expand.py`($ARGUMENTS 替换 + 位置识别)+ 测试 → 4. `tool.py` + 测试(resource 围栏/注册)→ 5. `chat.py` 接线(prompt 注入 + expand)+ `builtin.py` 注册 → 6. 端到端冒烟
