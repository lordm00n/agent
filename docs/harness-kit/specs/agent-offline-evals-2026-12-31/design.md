# Agent 离线回归评测：本地数据源 + Opik 轻量索引

日期：2026-12-31 ｜ 状态：设计稿，待评审 ｜ 前置：[OTel 接入 Opik](../otel-opik-observability-2026-12-30/design.md)

**本地决定跑哪些题、如何还原环境和判分；Opik 保存可比较的案例索引、实验、分数和执行轨迹。**
例如同一条只读任务在两个版本中从通过变为失败，开发者可以从 Opik 对比页打开失败 Run，检查调用了哪些工具，再用 Git 中的案例本地复跑。Opik 不可用时仍能执行和判分。

## 1. 目标与非目标

**已确定：**
- 引入 GAIA 和 `tau2-bench` 仓库的 τ³-bench `v1.0.1`，复用官方数据、环境和评分协议；自有业务回归案例以 Git 中的 YAML 和 Python 断言为准。
- 统一通过真实 Agent 运行时执行。一次评测可以覆盖多轮对话、工具、异步任务及最终工作区状态，不能把 Run 正常结束当成任务成功。
- 可选单向同步轻量 Dataset，复用 Opik Dataset Version、Experiment、Feedback Scores、Trace / Span / Thread 和逐案例对比。生产保持纯 OTel。

**非目标：**
- 不接 Opik Test Suite、`run_tests()` 或额外通用 LLM Judge；不替换 Benchmark 协议本身要求的模拟用户或评判器。
- 不将 Opik UI 作为案例编辑源，不双向同步、不镜像题库、不自动从生产 Trace 导入原文。
- 不新增生产 API、数据库表、Redis/S3 键或 Agent 测试分支；不自建评测服务、调度器、看板、自动发布门禁或榜单提交。

## 2. 架构与执行边界

数据源、执行器和结果分析相互独立。**首版建议**用 pytest 做本地入口、筛选和资源清理；GAIA 与业务集按题参数化，τ³ 由官方框架控制对话、trial 和聚合。统一的是 Agent 调用和结果记录，不是三套判分规则。

```mermaid
flowchart LR
    subgraph local["本地或 CI：数据、执行、评分"]
        Y["Git YAML + Python 断言"] --> P["pytest 选择案例"]
        G["GAIA 授权快照 + 题号清单"] --> P
        T["τ³ 任务清单"] --> P
        P --> A["EvalAgent"]
        A --> R["RunManager / Agent Loop / ToolDispatcher"]
        R <-->|"τ³ 领域工具和对话"| T3["tau3.py · Python 3.14"]
        T3 <-->|"stdio / JSON Lines"| W["tau3_worker.py · Python 3.13"]
        A --> S["业务断言 / GAIA Scorer / τ³ 官方结果"]
        W --> S
        S --> L["本地逐题结果 + 汇总"]
        P -->|"选中案例的索引"| O["可选 Opik Reporter"]
        L -->|"分数和运行标识"| O
    end
    subgraph opik["独立评测 Project"]
        D["Dataset / Version"] --> E["Experiment / Item"]
        E -->|"引用已有 Trace UUID"| TR["Trace / Span / Thread + Scores"]
    end
    R -.->|"启用上报时：脱敏 OTLP"| TR
    O -->|"单向同步"| D
    O -->|"SDK 关联与回读"| E
```

- 普通 `uv run pytest` 保持只收集 `server/tests`。真实评测需显式指定 `evals/`，默认串行；“离线”指不接生产流量，模型、搜索和模拟用户仍可能联网并计费。
- 本地模式关闭评测进程的 OTLP 导出，不初始化 Opik 客户端、不读远端题单。上报模式使用独立 Project `lordmoon-agent-eval`，SDK 和 OTLP 必须指向同一实例、Workspace 和 Project。
- 不叠加 `@opik.llm_unit()` 或 `evaluate()` 的自动 Task Trace。首版用 SDK 直接关联已有 OTel Trace，避免一个案例出现两条互不相关的执行链。

## 3. 数据与评分契约

| 来源 / Opik Dataset | 本地事实来源与稳定 `case_id` | 执行与评分 |
|---|---|---|
| `agent-regression` | Git YAML 的显式 `id`，跨文件唯一 | 固定输入、初始文件和预期；Python 断言工具行为、最终状态及回答 |
| `gaia-2023-validation` | [GAIA](https://huggingface.co/datasets/gaia-benchmark/GAIA) 固定 revision、`validation` 的 `task_id` | 只提供题目与本题附件，提取最终答案，调用固定版本的[官方 scorer](https://huggingface.co/spaces/gaia-benchmark/leaderboard/blob/main/scorer.py)；按 Level 和总体报准确率 |
| `tau3-bench-v1.0.1` | [τ³-bench v1.0.1](https://github.com/sierra-research/tau2-bench/tree/v1.0.1) 的 `domain:task_id` | 先做文本 `base` split 的 airline / retail / telecom；保留官方 policy、模拟用户、工具、环境、终止条件、reward 和多次试验统计 |

外部数据按授权下载到本地缓存，Git 只保存版本、选择清单、适配代码和评分器出处。禁止提交 GAIA 原题、附件、答案或标注。固定子集只代表该子集，不与全量榜单、不同版本或不同试验协议直接比较。

### 3.1 Benchmark 全量支持、分级执行

适配器覆盖 GAIA 2023 `validation` 全部 165 题和 τ³ `v1.0.1` 三个文本领域 `base` 全部 278 题。GAIA `test` 无公开答案，τ³ 的 `banking_knowledge` 和语音不在本期范围。自有 YAML 业务集独立执行，不计入下表。

| 档位与用途 | GAIA L1 / L2 / L3 | τ³ airline / retail / telecom | τ³ 每题 trials | 不同题数 | 任务执行次数 |
|---|---:|---:|---:|---:|---:|
| `smoke`（默认，开发调试） | 3 / 2 / 1 | 2 / 2 / 2 | 1 | 12 | 12 |
| `regression`（日常回归） | 10 / 15 / 5 | 10 / 10 / 10 | 1 | 60 | 60 |
| `full`（显式选择，版本或模型基线） | 53 / 86 / 26 | 50 / 114 / 114 | 4 | 443 | 1,277 |

- GAIA 每题一次，τ³ 的试验次数只交给官方框架。上表按两个 Benchmark 均选中、未额外筛选计算；`full` 为 `165 + 278 × 4` 次完整任务，不是模型调用次数。
- `selections.yaml` 固定数据版本、split 和两个子集的题号，按难度或领域分层选取，满足 `smoke ⊂ regression ⊂ full`。不临时随机抽题。`full` 直接枚举锁定版本的官方清单，不重复维护全量 ID。
- `--profile` 只控制外部 Benchmark 的题单和 trials，`-m` 选择评测集，`-k` 进一步缩小范围。执行前校验题号、去重约束、分层数量和包含关系，打印实际题数与预计执行次数；清单不符或缺少所选附件时明确失败，不静默跳题或升级到全量。

### 3.2 自有案例如何被使用

```yaml
- id: workspace.read-only
  files:
    README.md: "This project manages Redis."
  messages:
    - "读取 README.md，说出项目管理的数据库，不要修改文件。"
  expect:
    required_tools: [read]
    forbidden_tools: [write, edit]
    output_contains: [Redis]
    workspace_unchanged: true
```

- 收集阶段安全解析 YAML，校验 ID、非空 `messages` 和 `expect`、已知字段、工具名及工作区相对路径。重复 ID、越界路径、未知断言、缺附件或空选择应在调用模型前报错。
- 一条案例对应一个 pytest 参数，参数名只用 `case_id`。先准备文件并快照，再逐轮发送 `messages`，只将输入交给 Agent。预期、评分器、其他题目和答案不可挂入沙箱。
- `required_tools` 检查真实成功调用，`forbidden_tools` 检查尝试，覆盖嵌套调用；`workspace_unchanged` 比对用户文件的新增、删除和内容变化，不能仅凭没有 `write` 就通过。
- SubAgent 委派、A2A、上下文压缩、后台任务唤醒等复杂场景直接用 Python fixture 和断言，不扩展 YAML 为脚本语言。线上失败需人工脱敏、补预期并经 Git 评审后纳入。

### 3.3 统一 Agent 入口与隔离

- 每个 `(case_id, trial)` 创建独立 `EvalAgent`、临时用户与 Agent、Session、工作区、数据库及 Redis。`await agent.run(message)` 首轮新建 Session，后续轮次复用，跨题或重试不得复用状态。
- 在评测进程内通过 [create_app](../../../../backend/server/api/app.py) 注入独立配置、临时 SQLite session factory、`FakeAsyncRedis` 和沙箱，走应用 lifespan。复用[现有测试](../../../../backend/server/tests/conftest.py)的 SQLite 锁适配，不继承替换模型密钥的 `_fake_env`；并发语义验证另用独立 MySQL / Redis。
- 调用 [RunManager.start_run / subscribe](../../../../backend/server/agent/runner.py)，消费事件到终局，按 Run 读取最终落库 Assistant 消息。每轮返回 `session_id、run_id、status、output、tool_calls、usage、duration_ms`。嵌套工具证据可用评测侧内存 Span 收集，不依赖远端查询；缺证据不能当成未调用。
- 需要后台结果的案例等待任务终局及预期的结果投递或 `task_wakeup`。超时显式取消并确认收尾，不能只断开订阅。无论成功失败均关闭应用、清理临时资源及评测自有沙箱，禁止误清其他会话。
- 真实模型可执行命令时必须使用隔离 OpenSandbox、独立挂载与最小凭据；禁用 Local 和宿主机模拟，沙箱失败不回退。仅按任务允许网络和工具，不访问开发或生产数据库、Redis、对象存储及真实业务系统。
- τ³ 的 [Python 约束](https://github.com/sierra-research/tau2-bench/blob/v1.0.1/pyproject.toml) 为 `>=3.12,<3.14`。父进程 `tau3.py` 留在后端 Python 3.14 环境，仅在执行 τ³ 时用 uv 启动同目录的 Python 3.13 脚本 `tau3_worker.py`，不直接导入 `tau2`。双方通过 stdin/stdout 逐行交换带 trial、调用 ID 的 JSON 消息；日志走 stderr，超时或异常退出显式报错。
- τ³ 通过[官方文本 Agent 协议](https://github.com/sierra-research/tau2-bench/tree/v1.0.1/src/tau2/agent)对接：用户消息启动一轮 Run，注入领域 policy 和仅含官方工具的 Registry。工具请求交给官方环境，结果回到同一 Run 的工具调用，不能作为新用户消息；回复交回模拟用户。不得再套一层 trial 循环或直接让官方默认 Agent 代答。

### 3.4 本地结果

一次 trial 是一次完整任务，不是一次模型请求。先写本地逐题结果，再判定 pytest 成败；上报与否不得改变得分。

- 本地非 Git 产物记录 `dataset、case_id、case_revision、trial、session_id、run_ids、outcome、scores`、各轮耗时/用量、失败阶段与脱敏原因。统计整题墙钟耗时和已知用量，缺失项标记未知，不把最后一轮当整题。
- `pass/fail` 表示完成判分；环境、模型服务、协议、评分器异常记 `error`，与答错分开。输出选中数、完成数、失败/错误明细和各集原生指标；漏题、漏评不得报告完整通过。
- 业务断言失败使对应测试失败；Benchmark 答错进入成绩，不默认要求 100% 正确。执行错误、空结果或要求上报却未完成均非零退出。首版不设模型质量阈值。

## 4. Opik 轻量索引与实验

### 4.1 索引与版本

1. 仅上报模式按选中数据源分别获取或创建 Dataset。白名单字段为 `case_id、case_revision、benchmark、source_version、split、domain、level、tags`，按需填写。`case_revision` 标识案例定义版本，业务输入或预期变化时更新；不包含模型、运行时间、分数或 trial。
2. 以 `(dataset, case_id)` 匹配已有 Item，缺失才插入，变化按已有 Item ID 更新，无变化不写。仅同步选中案例，**不自动删除**，不以远端内容覆盖本地；索引不等于本轮执行清单。遇重复映射停止上报，禁止任取首条。
3. 同步后回读并固定 `dataset_version_id` 和对应的 `case_id → dataset_item_id`，确认选中集合及版本一致。初期每个 Dataset 只允许一个同步写入者；发现并发漂移则报错，不能混用版本。
4. 同一数据源的各档位共用一个 Dataset。一次 pytest 执行中，每个选中的 Dataset 创建一个 Experiment。记录 Benchmark `profile`、筛选后实际题单摘要及数量、试验次数、Git SHA、模型及参数、Prompt/工具配置版本、数据与评分器版本、适用的模拟用户模型和随机种子。相同案例版本、试验协议与样本范围才可直接对比；子集未选题不算失败。

### 4.2 复用已有 Trace

```mermaid
sequenceDiagram
    participant P as pytest
    participant B as 本地案例或官方框架
    participant A as EvalAgent / RunManager
    participant R as Opik Reporter
    participant O as Opik
    P->>B: 加载并校验所选案例
    opt 显式启用上报
        P->>R: 传入白名单索引
        R->>O: 同步索引、固定版本、创建 Experiment
    end
    loop 每个案例的每次试验
        loop 同一 Session 的多轮交互
            B->>A: 用户消息
            A-->>B: 工具交互、终局、run_id 与回答
            opt 启用 OTLP
                A-->>O: 异步导出脱敏 Trace 和子 Span
            end
        end
        B->>P: 官方结果或业务断言及证据
        P->>P: 持久化本地结果，包含失败案例
        opt 显式启用上报
            P->>R: 传入 Item 映射、Run 列表和分数
            R->>O: 按 Project 和 run_id 有界等待 Trace
            O-->>R: Opik Trace UUID
            R->>O: 写 Feedback Scores 并关联 Experiment Item
        end
    end
    opt 显式启用上报
        R->>O: flush、回读关联和分数、核对覆盖数
        R-->>P: 实验链接或未完成明细
    end
```

- [现有埋点](../../../../backend/server/telemetry.py)以主 Session 作为 `thread_id`，每个普通 Run 新建 Root Trace。Opik 将 OTLP ID 映射为自己的 UUID，不能直接使用 OTel 十六进制 ID 或业务 `run_id` 创建关联。
- 已在本地 Opik 2.5.24 / Python SDK 2.5.7 验证：`client.search_traces` 限定 Project，OQL 使用 `metadata.'$["app.run_id"]' = "<run_id>"`。`app.run_id` 是带点的单个键。可用 `otel.trace_id` 交叉核对，不能按 Session 任取一条。
- 考虑异步导出，有限等待并校验唯一命中和所属 Thread；超时、歧义或不匹配均记上报错误。用 `Experiment.insert` + `ExperimentItemReferences(dataset_item_id, trace_id, project_name)` 关联现有 Trace。SDK 发送队列已模拟验证；真实写入、回读和 UI 跳转仍需集成验收。
- 每个已判分 trial 关联一次，单轮引用该 Run，多轮引用产生最终结果的主 Run（可能是唤醒 Run），同 Thread 查其他轮次。本地保留完整 Run 列表；以 `eval.*` 独立命名记录整题得分、耗时和用量，不覆盖 `run_succeeded` 等运行时指标。UI 原生耗时/费用仅代表所关联 Trace。
- 显式上报时，失败案例也要关联；没有可关联 Trace 则保留本地错误，不造假 Trace。`flush` 不等于入库成功，结束时有限回读核对 Item、Trace、Score 和试验数。写入结果不明先回读，禁止盲重试重复计数。上报失败保留本地成绩并单列失败阶段。

### 4.3 数据边界

轻量索引不等于 Trace 自动脱敏。评测默认 `capture_content=false`；受限集还须对导出 Span 属性、事件、异常、状态描述及 SDK 参数做白名单检查，禁止题文、附件、答案、工具正文、模拟数据库和密钥经旁路上传。可在评测层注入过滤后的 `tracer_provider`；无法保证时拒绝上报，允许纯本地运行。仅在明确获准的自有案例中开启正文。

## 5. 拟议文件与使用方式

```text
backend/
├── pyproject.toml、uv.lock           # eval 依赖组和 pytest markers，生产依赖和默认 testpaths 不变
├── server/tests/
│   ├── conftest.py                  # 提取可复用的临时库辅助逻辑，不共享假密钥环境
│   ├── db_fixture.py                # 共享 SQLite 初始化与锁适配
│   └── test_offline_evals.py         # FakeLLM、模拟上报、协议与异常路径的确定性测试
└── evals/
    ├── conftest.py                  # 显式配置、隔离资源、选择、汇总和清理
    ├── agent.py                     # 真实运行入口与逐轮证据
    ├── opik_reporter.py             # 可选 SDK、索引同步、脱敏导出、关联和回读
    ├── cases/workspace.yaml         # 自有案例；复杂场景用 Python
    ├── benchmarks/
    │   ├── gaia.py                  # 本地快照、附件、官方评分
    │   ├── tau3.py                  # Python 3.14：领域工具代理与子进程管理
    │   ├── tau3_worker.py           # Python 3.13：官方模拟、交互与判分
    │   ├── tau3_worker.py.lock      # uv 单文件脚本依赖锁
    │   └── selections.yaml          # 固定 revision、split 和 smoke / regression 题号
    ├── test_regression.py
    ├── test_gaia.py
    └── test_tau3.py
```

τ³ 适配代码集中在 `backend/evals/benchmarks/`，不在仓库根目录另建 Python 项目。按 [uv 单文件脚本规范](https://docs.astral.sh/uv/guides/scripts/#locking-dependencies)管理环境：

- `tau3_worker.py` 用 PEP 723 内联声明 `requires-python = ">=3.13,<3.14"` 和官方 `tau2-bench` 仓库的 `tau2` 依赖（`v1.0.1`）。首次引入或更新依赖时，在 `backend/` 执行 `uv lock --script evals/benchmarks/tau3_worker.py`，将生成的 `.py.lock` 与脚本一同纳入 Git。
- 父进程以 `backend/` 为工作目录执行 `uv run --locked --script evals/benchmarks/tau3_worker.py`，通过 `TAU2_DATA_DIR` 指向同版本官方 `data/` 缓存。锁缺失、过期或数据不匹配时明确失败，不自动改锁或回退到后端环境。

拟议命令（在 `backend/` 下，非现有功能）：

```bash
uv run pytest
uv run --group eval pytest evals/ -m regression -k read-only        # 仅自有案例
uv run --group eval pytest evals/ -m gaia                           # 默认 smoke，6 题
uv run --group eval pytest evals/ -m "gaia or tau3" --profile regression --report-opik
uv run --group eval pytest evals/ -m "gaia or tau3" --profile full --report-opik
```

`--report-opik` 为拟新增的显式开关。只在评测依赖组安装普通 `opik` SDK，默认测试不导入它。自托管示例：SDK `OPIK_URL_OVERRIDE=http://localhost:5293/api`，OTLP 使用 `http://localhost:5293/api/v1/private/otel/v1/traces`；不要混用端点。

## 6. 验收标准

- [ ] 不装评测依赖、无 Opik 和真实模型凭据时，默认 pytest 正常运行、不触发外部评测。真实评测关闭上报时，即使机器上存在生产配置也不请求 Opik。
- [ ] 仅跑 GAIA 或自有案例时无需 Python 3.13；τ³ worker 使用独立脚本锁和 Python 3.13，`tau2` 不进入后端依赖或 `backend/uv.lock`。
- [ ] 无模型调用即可校验三档题单及试验计划：默认 12 次、回归 60 次、全量 1,277 次；相同版本重复选择结果一致，按集或题号筛选后数量正确。实施验收不要求付费全量跑分。
- [ ] 新增一条合法 YAML 即新增一条可按 ID 选择的测试；只读案例能检出绕过 `write` 的文件修改。两条案例无会话、文件或工具状态串扰；多轮案例保留历史。
- [ ] 真实 Agent、一个授权 GAIA validation 小样本和一个 τ³ 文本任务分别跑通；同一预测或轨迹与官方直接判分一致。τ³ 至少验证一次工具往返和多轮交互，试验数与官方结果一致。
- [ ] 相同输入重复同步不重复建 Item、不产生无意义版本；改预期可追溯新版本；`-k` 跑子集不会删题。两个实验可逐题对比，清晰区分答错、执行错误和未选中。
- [ ] 独立评测 Project 中用无敏感合成案例实测成功、失败各一条：Experiment Item 的 Trace UUID 与查询一致，可从对比页打开已有工具 Span，无重复 Task Trace；多轮可追溯其他 Run。
- [ ] 注入延迟、查无 Trace、重复匹配、写入丢失、评分异常和子进程退出，均有界结束并给出可定位错误；本地结果不丢，要求上报时不能静默成功。
- [ ] 用标记文本验证受限题目、答案、附件、工具输出和异常正文不出现在 Dataset、Experiment、Trace、Span 或日志中；沙箱故障不在宿主机执行命令。

## 7. 主要风险与实施顺序

1. **先验证关联链路**：用自有只读案例打通本地 pytest 与可选 Opik 实验。优先验证真实写入、重复 trial 的对比展示及脱敏，不把 SDK 入队当作已完成。
2. **再接 GAIA**：固定授权快照、评分器和小样本；外部网页与模型会变化，记录执行时间、工具配置及失败原因，不能承诺完全复现。
3. **最后接 τ³**：先以官方 mock 环境校验消息顺序、工具回填、终止和异常清理，再跑真实领域。若桥接改变官方协议，结果必须标注为内部回归，不声称可与榜单比较。
