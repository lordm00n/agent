"""每个 pytest 参数是一道题。τ³ 自行展开 trials；本地结果先于平台上报和断言。"""

import asyncio
import json
import logging
import math
from time import monotonic

import pytest

from evals.agent import open_agent
from evals.benchmarks import gaia, tau3
from evals.cases import DATASETS, trials


async def execute(case, path, settings, count, user_model):
    if case.source == "tau3":
        return await tau3.simulate(case, path, settings, count, user_model)
    started = monotonic()
    async with open_agent(path, settings) as agent:
        if case.source == "gaia":
            scores = await gaia.evaluate(agent, case)
        else:
            await agent.prepare(case.data["files"])
            for message in case.data["messages"]:
                await agent.run(message)
            scores = await agent.check(case.data["expect"])
    return [(agent, monotonic() - started, scores)]


# 业务断言失败阻止通过；Benchmark 保留真实分数，执行或上报错误才使 pytest 失败。
async def test_case(case, tmp_path, evaluation, pytestconfig):
    settings, user_model, reporter = evaluation
    count = trials(case.source, pytestconfig.option.profile)
    base = dict(dataset=DATASETS[case.source], case_id=case.id, group=case.group,
                case_revision=case.index["case_revision"])

    def save(**fields):
        row = {**base, **fields}
        with (pytestconfig.eval_directory / "results.jsonl").open("a") as out:
            print(json.dumps(row, allow_nan=False), file=out)
        pytestconfig.eval_records.append(row)

    # 生产日志可能含 system prompt、工具参数或模型错误正文。
    disabled = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    error = None
    try:
        async with asyncio.timeout(600 * count):
            results = await execute(case, tmp_path, settings, count, user_model)
        if len(results) != count or any(not scores or not all(map(math.isfinite, scores.values()))
                                        for _, _, scores in results):
            raise ValueError("missing scores")
    except Exception as exc:
        error = f"execute:{type(exc).__name__}"
    finally:
        logging.disable(disabled)
    if error:
        for i in range(1, count + 1):
            save(trial=i, outcome="error", scores={}, error=error)
        pytest.fail(f"{case.id}: {error}", pytrace=False)

    failures = []
    for trial, (agent, elapsed, scores) in enumerate(results, 1):
        ok = scores["reward"] == 1 if case.source == "tau3" else all(scores.values())
        turns = agent.turns
        usage = [s.attributes.get("gen_ai.usage.total_tokens") for s in agent.memory.get_finished_spans()
                 if s.attributes.get("gen_ai.operation.name") == "chat"]
        total = sum(usage) if usage and None not in usage else None
        duration = round(elapsed * 1000)
        save(trial=trial, outcome="pass" if ok else "fail", scores=scores, session_id=agent.session_id,
             run_ids=[t.run_id for t in turns], duration_ms=duration, total_tokens=total,
             turns=[dict(status=t.status, duration_ms=t.duration_ms, total_tokens=t.total_tokens) for t in turns])
        if reporter:
            try:
                reporter.record(case, agent, scores, duration, total)
            except Exception as exc:
                failures.append(f"Opik trial {trial}: {type(exc).__name__}")
        if not ok and case.source == "regression":
            failures.extend(k for k, passed in scores.items() if not passed)
    if failures:
        pytest.fail(", ".join(failures), pytrace=False)
