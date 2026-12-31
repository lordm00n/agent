# Agent 离线评测

在 `backend/` 执行以下命令。`uv run pytest` 仍然只跑 `server/tests`。显式指定 `evals/` 才会跑真实模型；“离线”指不用生产流量，模型、搜索、模拟用户和官方判分可能收费。

## 先跑一条业务案例

```bash
uv sync --locked --group eval
cp -n evals/.env.example evals/.env  # 首次配置，已有文件跳过
uv run --group eval pytest evals/ -m regression --collect-only -q
```

编辑 `evals/.env`，参考 [配置模板](.env.example)。先填 `EVAL_MODEL`、`EVAL_API_KEY`，使用兼容网关时还要填 `EVAL_BASE_URL`（含 `/v1`）。业务集和 GAIA 还需 `EVAL_SANDBOX_DOMAIN`（`host:port`），沙箱开启鉴权时填 `EVAL_SANDBOX_API_KEY`。

pytest 在收集题目前自动加载该文件，无需 `source`。优先级为 **已有 shell / CI 环境变量 > `evals/.env` > 代码默认值**。支持 `${HOME}` 和前面已定义的变量引用；不加载 `backend/.env` 或 `config.toml`。私有文件已被 Git 忽略，不要在模板中保存密钥。`--collect-only` 只检查题单，不调用模型、不创建 Opik 实验。

```bash
uv run --group eval pytest evals/ -m regression -k read-only -v
```

- 业务集与 GAIA 需要能创建临时容器的 OpenSandbox。容器无宿主机挂载，与生产一致开放外网访问，不可用时不回退本机执行。`EVAL_SANDBOX_IMAGE` 默认为 `python:3.13-slim`；涉及 PDF、表格、图片或音频时，请在镜像中预装所需工具。宿主侧 `web_fetch` 可直抓公开网页并转 Markdown；设置 `EVAL_TAVILY_API_KEY` 后额外提供 `web_search` 与 `web_extract`。
- 在 [cases/](cases/workspace.yaml) 增加业务案例，`id` 跨文件唯一。`messages` 按顺序复用同一会话，`output_contains` 检查最终回复，`required_tools` 看成功调用，`forbidden_tools` 看尝试，`workspace_unchanged` 比较文件路径和内容。每题/每次试验使用独立临时库与 FakeRedis。

## 准备外部题库（按需）

### GAIA 2023 validation

先在 [Hugging Face](https://huggingface.co/datasets/gaia-benchmark/GAIA) 接受访问条件。使用有权限的 HF 账号和 `hf` CLI 下载固定版本；保留 `--local-dir` 生成的 `.cache/huggingface` 版本记录。评分器单独下载，仅在 SHA-256 校验通过后执行。以下下载命令采用模板默认路径；如有调整，保持与 `evals/.env` 一致。

```bash
hf auth login
hf download gaia-benchmark/GAIA --repo-type dataset \
  --revision 682dd723ee1e1697e00360edccf2366dc8418dd9 \
  --include '2023/validation/*' --local-dir "$HOME/.cache/agent-evals/gaia"
curl -fL https://huggingface.co/spaces/gaia-benchmark/leaderboard/raw/8fb9957ff44a68d36354c689918182887f9af594/scorer.py \
  -o "$HOME/.cache/agent-evals/gaia/scorer.py"
uv run --group eval pytest evals/ -m gaia --collect-only -q
uv run --group eval pytest evals/ -m gaia -v
```

只把本题附件复制到工作区，标准答案留在本地评分器。不要将题库、参考答案、附件或标注提交、公开或复制到 Opik；确认所选模型和工具符合数据使用条件。

### τ³-bench v1.0.1

需要 `EVAL_MODEL`、`EVAL_API_KEY` 和独立的 `TAU3_API_KEY`（模拟用户及官方评判器）。默认模拟用户 `gpt-4.1`，可通过 `TAU3_USER_MODEL` 和 `TAU3_BASE_URL` 指定兼容服务。仅提供官方领域工具，不需要 OpenSandbox。

```bash
git clone --depth 1 --branch v1.0.1 https://github.com/sierra-research/tau2-bench.git \
  "$HOME/.cache/agent-evals/tau3"
uv run --env-file evals/.env --locked --script evals/benchmarks/tau3_worker.py --help
uv run --group eval pytest evals/ -m tau3 --collect-only -q
uv run --group eval pytest evals/ -m tau3 -k 'airline:0' -v
```

保留干净的官方 Git checkout。`tau3.py` 在后端 Python 3.14 中运行，启动独立的 Python 3.13 [worker](benchmarks/tau3_worker.py)，通过 stdio JSON Lines 交换消息和工具结果。uv 首次运行会安装解释器和依赖；只在改动脚本依赖时执行 `uv lock --script evals/benchmarks/tau3_worker.py` 并提交脚本锁。

## 选规模

`-m regression` 是自有业务集，`--profile regression` 是外部基准的执行规模。两个 Benchmark 都准备好后：

```bash
uv run --group eval pytest evals/ -m 'gaia or tau3' --profile smoke
uv run --group eval pytest evals/ -m 'gaia or tau3' --profile regression
uv run --group eval pytest evals/ -m 'gaia or tau3' --profile full --collect-only -qq
```

| 档位 | GAIA | τ³ 文本三领域 | 任务执行次数 |
|---|---:|---:|---:|
| `smoke`（默认） | 6 | 6 × 1 | 12 |
| `regression` | 30 | 30 × 1 | 60 |
| `full` | 165 | 278 × 4 | 1,277 |

[固定题号](benchmarks/selections.yaml)按锁定数据版本内的官方 ID 排序后分层选取，非每次随机抽样。`full` 去掉 `--collect-only` 才会执行；建议先核对用量。一次任务可能调用多轮模型。不要用 pytest-xdist 并发启动多个索引写入者。

## 上传和查看

不加 `--report-opik` 时不连接 Opik。加上后，**执行时**自动同步选中的案例索引并创建实验，无需手工导入 YAML 或上传题库。这不是历史结果补传命令，重跑会再次调用模型。

```bash
uv run --group eval pytest evals/ -m regression --report-opik -v
uv run --group eval pytest evals/ -m 'gaia or tau3' --profile regression --report-opik
```

- 自托管默认 `localhost:5293/api`、Workspace `default`、Project `lordmoon-agent-eval`，按需在 `evals/.env` 设置 `OPIK_WORKSPACE`、`OPIK_PROJECT_NAME` 和 `OPIK_API_KEY`。不要把 `/v1/private/otel/v1/traces` 填进 SDK 地址；评测 Project 建议与生产保持独立，不依赖生产遥测开关。
- 终端 `Local:` 指向 `backend/.eval-results/<UTC 时间>/`。`plan.json` 记录配置与题单摘要，`results.jsonl` 每行一条 trial，`experiments.json` 仅在启用上报时保存链接。`fail` 表示已判分但答错，`error` 表示没有可靠成绩。业务断言、执行或上报失败使 pytest 非零退出；**Benchmark 的 pytest 通过只表示执行和判分完成**，准确率、reward、pass^k 看终端汇总或结果文件。
- 点击终端 `Opik:` 链接，或在 [本地 Opik](http://localhost:5293) 打开评测项目。Datasets 查看索引，Experiments 按相同版本、题单摘要、trial 数选择两次实验对比；展开案例查看 Trace 和工具 Span。每次 trial 关联最终主 Run，从 Thread 查看同一会话的其他轮次。`eval.duration_ms` 和可用时的 `eval.tokens` 是整题指标，平台原生 Trace 用量仅属于该 Run。
- 默认只传白名单索引、脱敏后的 Span 和分数，不传题文、回复、附件、参数、工具结果或异常正文；本地自托管调试如需在 Opik 查看 `chat` 正文与工具入参/结果，可在 `evals/.env` 设置 `EVAL_CAPTURE_CONTENT=true`（注意不要将受限题库上报到外部平台）。保留同名稳定案例 ID；只同步选中项，不删除其他题。上报后校验实验项和得分，若失败先查看本地结果与 Opik，避免盲目重复付费。
