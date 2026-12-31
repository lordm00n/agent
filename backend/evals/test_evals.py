"""每个 pytest 参数是一道题。τ³ 自行展开 trials；本地结果先于平台上报和断言。"""

import asyncio
import json
import logging
import math
from time import monotonic

import pytest

from evals.agent import RunFailedError, open_agent
from evals.benchmarks import gaia, tau3
from evals.cases import DATASETS, trials


async def execute(case, path, settings, count, user_model, captured=None):
    if case.source == "tau3":
        return await tau3.simulate(case, path, settings, count, user_model, captured=captured)
    started = monotonic()
    async with open_agent(path, settings) as agent:
        if captured is not None:
            captured.append((agent, started))
        if case.source == "gaia":
            scores = await gaia.evaluate(agent, case)
        else:
            await agent.prepare(case.data["files"])
            for message in case.data["messages"]:
                await agent.run(message)
            scores = await agent.check(case.data["expect"])
    return [(agent, monotonic() - started, scores)]


def _usage_tokens(agent):
    usage = [
        tokens for s in agent.memory.get_finished_spans()
        if s.attributes.get("gen_ai.operation.name") == "chat"
        and (tokens := s.attributes.get("gen_ai.usage.total_tokens")) is not None
    ]
    return sum(usage) if usage else None


def _classify_error(exc, timeout_secs):
    if isinstance(exc, RunFailedError):
        return exc.code, exc.detail
    if isinstance(exc, TimeoutError):
        return "execute:TimeoutError", f"timeout after {timeout_secs}s"
    return f"execute:{type(exc).__name__}", str(exc) or type(exc).__name__


def _fail_reason(case, scores):
    if case.source == "gaia":
        return "answer_mismatch"
    if case.source == "tau3":
        return f"reward={scores['reward']}"
    failed = [k for k, passed in scores.items() if not passed]
    return "failed checks: " + ", ".join(failed)


# 业务断言失败阻止通过；Benchmark 保留真实分数，执行或上报错误才使 pytest 失败。
async def test_case(case, tmp_path, evaluation, pytestconfig):
    settings, user_model, reporter = evaluation
    count = trials(case.source, pytestconfig.option.profile)
    timeout_secs = 600 * count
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
    case_started = monotonic()
    captured = []
    caught = None
    try:
        async with asyncio.timeout(timeout_secs):
            results = await execute(case, tmp_path, settings, count, user_model, captured)
        if len(results) != count or any(not scores or not all(map(math.isfinite, scores.values()))
                                        for _, _, scores in results):
            raise ValueError("missing scores")
    except Exception as exc:
        caught = exc
    finally:
        logging.disable(disabled)
    if caught is not None:
        outer_code, outer_detail = _classify_error(caught, timeout_secs)
        failures = [outer_code]
        for trial in range(1, count + 1):
            agent, started = captured[trial - 1] if trial - 1 < len(captured) else (None, case_started)
            duration = round((monotonic() - started) * 1000)
            code, detail = outer_code, outer_detail
            if not isinstance(caught, TimeoutError) and agent and agent.turns and agent.turns[-1].status != "completed":
                run_err = RunFailedError(agent.turns[-1])
                code, detail = run_err.code, run_err.detail
            total = _usage_tokens(agent) if agent is not None else None
            extra = dict(duration_ms=duration)
            if agent is not None:
                turns = agent.turns
                extra.update(
                    session_id=agent.session_id,
                    run_ids=[t.run_id for t in turns],
                    total_tokens=total,
                    turns=[dict(status=t.status, duration_ms=t.duration_ms, total_tokens=t.total_tokens) for t in turns],
                )
            save(trial=trial, outcome="error", scores={}, error=code, **extra)
            if reporter:
                try:
                    reporter.record_error(case, code, detail, duration, agent=agent, total=total)
                except Exception as rep_exc:
                    failures.append(f"Opik trial {trial}: {type(rep_exc).__name__}")
        pytest.fail(f"{case.id}: {', '.join(failures)}", pytrace=False)

    failures = []
    for trial, (agent, elapsed, scores) in enumerate(results, 1):
        ok = scores["reward"] == 1 if case.source == "tau3" else all(scores.values())
        turns = agent.turns
        total = _usage_tokens(agent)
        duration = round(elapsed * 1000)
        reason = None if ok else _fail_reason(case, scores)
        extra = {"reason": reason} if reason else {}
        save(trial=trial, outcome="pass" if ok else "fail", scores=scores, session_id=agent.session_id,
             run_ids=[t.run_id for t in turns], duration_ms=duration, total_tokens=total,
             turns=[dict(status=t.status, duration_ms=t.duration_ms, total_tokens=t.total_tokens) for t in turns],
             **extra)
        if reporter:
            try:
                reporter.record(case, agent, scores, duration, total, reason=reason)
            except Exception as exc:
                failures.append(f"Opik trial {trial}: {type(exc).__name__}")
        if not ok and case.source == "regression":
            failures.extend(k for k, passed in scores.items() if not passed)
    if failures:
        pytest.fail(", ".join(failures), pytrace=False)
