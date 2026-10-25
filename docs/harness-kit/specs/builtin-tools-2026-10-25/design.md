# 内置工具实现设计:read / bash / edit / write

日期:2026-10-25 | 状态:已批准(harness-brainstorm 流程产出)

## 1. 目标与非目标

### 目标
- 为 agent 增加 4 个内置工具:`read`、`bash`、`edit`、`write`,构成最小可用的编码 agent 闭环(读 → 改 → 写 → 执行验证)。
- 沿用既有架构:`ToolRegistry` 围栏(所有失败降级为 `{"error": ...}` 回给模型)、流式 agent loop 不动。
- 参照 pi 的目录组织:一个工具一个模块 + 工厂函数闭包绑定 cwd。

### 非目标
- **不做任何路径拦截/逃逸检查**(`..` 逃逸、cwd 子树限制均不做)。理由:有 bash 存在时 Python 层路径检查形同虚设(一行 `cat ../../x` 即绕过),且会拦死合理操作(monorepo 跨目录读、读 `~/.config`)。真正的安全边界在未来做进程级沙箱(codex 模式),v1 不做。
- 不做审批/白名单机制(无 UI 确认回路,审批会阻塞 loop)。
- 不做 grep/find/ls(第二批;bash 可临时覆盖这些场景)。
- 不修改 `registry.py` 与 `loop.py`。

## 2. 架构

```mermaid
graph LR
    subgraph existing ["既有代码 · 不动"]
        loop["agent/loop.py<br/>流式工具调用循环"]
        reg["tools/registry.py<br/>ToolRegistry 围栏"]
    end
    subgraph new ["新增"]
        pu["path_utils.py<br/>resolve: ~ 展开 + 相对路径解析, 无拦截"]
        r["read.py"] --> pu
        b["bash.py"] --> pu
        e["edit.py"] --> pu
        w["write.py"] --> pu
        bi["builtin.py<br/>default_registry(cwd) 组装"]
    end
    loop -->|"schemas() / execute()"| reg
    reg --> bi
    bi --> r & b & e & w
    settings[settings.py<br/>新增 WORKSPACE_ROOT] --> bi
```

要点:
- **工厂闭包绑定 cwd**:每个工具模块导出 `make_xxx_tool(cwd) -> Tool`,cwd 不进 Tool 签名,registry/loop 零改动。
- **统一路径入口**:四个工具全部经 `path_utils.resolve(cwd, path)` 解析(`~` 展开、相对路径相对 cwd),无任何拦截逻辑。
- **安全模型文档化**:agent 以服务进程权限运行,v1 明确写入代码注释。

## 3. 执行时序(bash 工具)

```mermaid
sequenceDiagram
    participant M as 模型
    participant L as agent loop
    participant R as registry
    participant B as bash.py
    participant P as 子进程
    M->>L: tool_call(bash, {command, timeout_seconds?})
    L->>R: execute(name, args)
    R->>B: fn(args) — 校验后调用
    B->>P: asyncio.create_subprocess_shell(cwd 绑定)
    P-->>B: stdout+stderr 合并流
    alt 超时(默认 30s, 可指定)
        B->>P: kill
        B-->>R: {"result": {"exit_code": -1, "output": "...command timed out after Ns"}}
    else 输出 > 64KB
        B-->>R: 截断后返回
    end
    R-->>L: {"result": {"exit_code", "output"}} / {"error": ...}
    L-->>M: tool 消息回填历史
```

## 4. 文件树

```
backend/server/tools/
├── __init__.py       # 仅模块声明
├── registry.py       # 机制:Tool / ToolRegistry / 围栏(不认识任何具体工具)
├── builtin.py        # 组装根:default_registry(cwd) + get_current_time
├── read.py           # make_read_tool(cwd)
├── bash.py           # make_bash_tool(cwd)
├── edit.py           # make_edit_tool(cwd)
├── write.py          # make_write_tool(cwd)
└── utils/            # 工具模块的共享辅助(一文件一工具,辅助归 utils)
    ├── __init__.py
    └── path.py       # resolve(cwd, path):~ 展开 + 相对路径解析,无拦截

backend/server/settings.py        # 新增 WORKSPACE_ROOT 配置项(环境变量可覆盖)
backend/server/tests/test_tools.py # 各工具测试用例
```

注:builtin.py 不并入 registry.py —— 循环 import 硬伤(registry import 工具工厂,工具又 import registry 的 Tool 类型),且机制与策略分离是 pi(index.ts 组装根)与 codex(spec_plan 组装)的共同模式。

## 5. 工具规格

| 工具 | 参数 | 行为 | 失败模式(→ {"error"}) |
|---|---|---|---|
| read | `{path, offset?, limit?}` | 按行读;默认全文件;上限 2000 行,超出提示截断 | 文件不存在 / 不是文件 / 编码错误 |
| bash | `{command, timeout_seconds?}` | 子进程执行,cwd 绑定工作目录;合并 stdout+stderr;返回 `{exit_code, output}`;输出 64KB 截断;默认超时 30s | 超时:杀进程返回超时错误(非抛异常,带部分输出) |
| edit | `{path, old_text, new_text}` | 精确字符串替换;`old_text` 须在文件中恰好出现一次 | 文件不存在 / old_text 出现 0 次 / 出现多次(提示加上下文) |
| write | `{path, content}` | 整文件覆盖写;自动创建父目录 | 父目录创建失败 / 写入失败 |

约定:
- `offset` 1-based 行号,与 limit 语义同 pi read 工具。
- 超时/截断均返回结果而非 error(模型可看到部分输出后决策);其余失败走 registry 围栏返回 error。

## 6. 验收标准

- [x] `default_registry(cwd)` 注册 5 个工具(get_current_time + 4 个新工具),schemas 符合 OpenAI tools 格式
- [x] read:正常读取 / offset+limit 分页 / 超过 2000 行截断提示 / 文件不存在返回 error
- [x] bash:正常执行返回 exit_code+output / 超时杀进程并返回超时错误与部分输出 / 输出超 64KB 截断
- [x] edit:替换成功 / old_text 多次出现返回 error 且提示补充上下文 / old_text 不存在返回 error
- [x] write:新建文件含父目录 / 覆盖已有文件 / 路径含 `..` 可正常读写(验证无拦截)
- [x] 全部失败路径不抛异常,以 `{"error": ...}` JSON 字符串回给模型,agent loop 不中断
- [x] 既有测试全部通过,新工具各有 3-5 个测试用例(正常 + error + 边界)

## 7. 风险点

| 风险 | 缓解 |
|---|---|
| bash 无审批,进程权限=服务权限 | v1 接受并文档化;未来做进程级沙箱(seatbelt/landlock, codex 模式)作为唯一有效边界 |
| 无路径拦截,模型可写任意可写路径 | 同上;write/edit 整文件覆盖有手滑风险,接受 —— 无审批 UI 时拒绝只会浪费轮次,模型无出路 |
| bash 输出过大占满上下文 | 64KB 截断 + 2000 行 read 截断 |
| 子进程僵尸/超时杀不干净 | `asyncio.wait_for` + kill;超时返回部分输出 |
| 相对路径歧义 | 统一走 resolve(cwd, path),工厂闭包绑定,不依赖进程 cwd |

## 8. 实现顺序建议(TDD)

1. `path_utils.py` + 测试 → 2. `read.py` + 测试 → 3. `write.py` + `edit.py` + 测试 → 4. `bash.py` + 测试 → 5. `builtin.py` 组装 + settings 接线 → 6. 端到端冒烟(agent loop 内跑通一轮工具调用)
