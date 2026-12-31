"""只在显式收集 evals/ 时启用。收集和筛选结束后才创建实验。"""

import json
import os
import subprocess
from collections import defaultdict
from datetime import datetime, timezone
from statistics import mean

import pytest
from dotenv import load_dotenv

from evals.agent import eval_settings
from evals.benchmarks import gaia, tau3
from evals.cases import ROOT, SELECTIONS, business_cases, digest, trials


def pytest_addoption(parser):
    parser.addoption("--profile", choices=("smoke", "regression", "full"), default="smoke")
    parser.addoption("--report-opik", action="store_true", help="同步轻量索引并上报选中的评测")


def pytest_configure():
    # 题库路径在参数化阶段就会使用，不能等到 session fixture 才加载。
    load_dotenv(ROOT / ".env", override=False)


def pytest_generate_tests(metafunc):
    if "case" not in metafunc.fixturenames:
        return
    params = []
    for source, load in (("regression", lambda _: business_cases()), ("gaia", gaia.load), ("tau3", tau3.load)):
        mark = getattr(pytest.mark, source)
        try:
            cases = load(metafunc.config.option.profile)
        except Exception as exc:
            # -m 在参数化之后生效，未选中的题库不应要求安装或下载。
            reason = f"missing {exc}" if isinstance(exc, KeyError) else type(exc).__name__
            params.append(pytest.param(f"{source}: {reason}; check evals/README.md", id=source, marks=mark))
        else:
            params.extend(pytest.param(c, id=c.id, marks=mark) for c in cases)
    metafunc.parametrize("case", params)


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(config, items):
    selected = defaultdict(list)
    for item in items:
        if item.path.parent != ROOT:
            continue
        case = item.callspec.params["case"]
        if isinstance(case, str):
            raise pytest.UsageError(case)
        selected[case.source].append(case)
    if not selected:
        return
    profile = config.option.profile
    count = sum(len(rows) * trials(source, profile) for source, rows in selected.items())
    terminal = config.pluginmanager.get_plugin("terminalreporter")
    if terminal:
        terminal.write_line(
            f"eval: {profile}, {sum(map(len, selected.values()))} cases, {count} trials "
            "(pytest PASSED/FAILED 仅反映评测流程是否无异常; 题目实际成绩见末尾 Evaluation Summary)"
        )
    if "gaia" in selected:
        try:
            gaia.scorer()
            for case in selected["gaia"]:
                if name := case.data["file_name"]:
                    gaia.attachment(gaia.data_dir(), name)
        except Exception as exc:
            raise pytest.UsageError(f"check GAIA_SCORER and selected attachments: {type(exc).__name__}") from None
    config.eval_cases = selected


@pytest.fixture(scope="session")
def evaluation(request):
    config = request.config
    groups = config.eval_cases
    required = ["EVAL_MODEL", "EVAL_API_KEY"]
    if groups.keys() - {"tau3"}:
        required.append("EVAL_SANDBOX_DOMAIN")
    if "tau3" in groups:
        required.append("TAU3_API_KEY")
    missing = [name for name in required if not os.getenv(name)]
    if missing:
        pytest.fail("请在 evals/.env 或环境变量中设置：" + ", ".join(missing), pytrace=False)
    settings = eval_settings(simulated_tools=not (groups.keys() - {"tau3"}))
    profile = config.option.profile
    run = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
    directory = ROOT.parent / ".eval-results" / run
    directory.mkdir(parents=True)
    commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    user_model = os.getenv("TAU3_USER_MODEL", "gpt-4.1")
    plans = {}
    for source, cases in groups.items():
        plan = dict(model=settings.model, git_sha=commit, trials=trials(source, profile),
                    profile=profile if source != "regression" else "business",
                    count=len(cases), selection=digest(sorted(c.index["case_revision"] for c in cases)))
        if source in SELECTIONS:
            plan.update(source_version=SELECTIONS[source]["revision"], split=SELECTIONS[source]["split"])
        if source == "tau3":
            plan.update(user_model=user_model, seed=42)
        else:
            plan.update(sandbox_image=settings.sandbox_image, web_search=bool(settings.tavily_api_key))
        if source == "gaia":
            plan.update(scorer=gaia.SCORER_SHA256)
        plans[source] = plan
    (directory / "plan.json").write_text(json.dumps(plans, indent=2))
    config.eval_directory = directory
    config.eval_records = []
    config.eval_links = []
    reporter = None
    if config.option.report_opik:
        from evals.opik_reporter import Reporter

        reporter = Reporter()
        for source, cases in groups.items():
            config.eval_links.append(reporter.start(source, cases, plans[source], run))
        (directory / "experiments.json").write_text(json.dumps(config.eval_links, indent=2))
    yield settings, user_model, reporter
    if reporter:
        reporter.verify()
    if len(config.eval_records) != sum(p["count"] * p["trials"] for p in plans.values()):
        pytest.fail("Incomplete trial coverage", pytrace=False)


def pytest_terminal_summary(terminalreporter, config):
    if not hasattr(config, "eval_directory"):
        return
    terminalreporter.section("Evaluation Summary (评测实际结果)")
    write = terminalreporter.write_line
    write("Note: pytest PASSED/FAILED = 评测流程是否无异常（Benchmark 答错不标红 pytest）；以下为各题实际评测结果。")
    write(f"Local: {config.eval_directory}")
    for url in config.eval_links:
        write(f"Opik: {url}")
    groups = defaultdict(list)
    non_pass = []
    for row in config.eval_records:
        groups[row["dataset"]].append(row)
        if row["group"]:
            groups[row["dataset"] + "/" + row["group"]].append(row)
        if row["outcome"] != "pass":
            non_pass.append(row)
    for name, rows in groups.items():
        values = defaultdict(list)
        for row in rows:
            for key, value in row["scores"].items():
                values[key].append(value)
        passed = sum(r["outcome"] == "pass" for r in rows)
        failed = sum(r["outcome"] == "fail" for r in rows)
        errors = sum(r["outcome"] == "error" for r in rows)
        scored = passed + failed
        parts = [f"{name}: {passed}/{len(rows)} pass, {failed} fail, {errors} error"]
        if errors:
            parts.append(f"scored={scored}/{len(rows)}")
        if values:
            parts.append(" ".join(f"{k}={mean(v):.3f}" for k, v in values.items()))
        write("  ".join(parts))
    if non_pass:
        write("Non-pass cases:")
        for row in non_pass:
            detail = row.get("error") or row.get("reason") or ""
            write(f"  [{row['outcome']}] {row['case_id']} trial={row['trial']} {detail}".rstrip())
