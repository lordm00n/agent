"""只读取授权的 GAIA 2023 validation 本地快照。"""

import hashlib
import os
from collections import defaultdict
from functools import cache
from pathlib import Path

from evals.cases import Case, SELECTIONS, select

SCORER_SHA256 = "0d44c07f3046eec521697c22e3eaca8719cc81e422a8eaf32695c5f22bdac6e2"


@cache
def scorer():
    # 只执行经校验的官方版本，不从题库或工作区加载任意模块。
    path = Path(os.environ["GAIA_SCORER"])
    code = path.read_bytes()
    if hashlib.sha256(code).hexdigest() != SCORER_SHA256:
        raise ValueError("GAIA scorer.py checksum mismatch")
    namespace = {"__name__": "gaia_scorer"}
    exec(compile(code, "gaia_scorer.py", "exec"), namespace)
    return namespace["question_scorer"]


def attachment(root, name):
    path = root / name
    if (not name or Path(name).name != name or name.startswith("metadata.") or "\\" in name
            or path.is_symlink() or not path.is_file()):
        raise ValueError("missing or invalid GAIA attachment")
    return path


def data_dir():
    return Path(os.environ["GAIA_DIR"]) / "2023/validation"


def load(profile):
    root = data_dir()
    import pyarrow.parquet as pq

    # hf download --local-dir 会在旁路元数据第一行写入实际 commit。
    receipt = root.parents[1] / ".cache/huggingface/download/2023/validation/metadata.parquet.metadata"
    if receipt.read_text().splitlines()[0] != SELECTIONS["gaia"]["revision"]:
        raise ValueError("GAIA snapshot revision mismatch")
    rows = pq.read_table(root / "metadata.parquet", columns=[
        "task_id", "Level", "Question", "Final answer", "file_name",
    ]).to_pylist()
    groups = defaultdict(list)
    data = {}
    for row in rows:
        key = row["task_id"]
        if key in data or not row["Question"] or not row["Final answer"] or row["Final answer"] == "?":
            raise ValueError("invalid GAIA validation snapshot")
        groups[str(row["Level"])].append(key)
        data[key] = row
    return [Case("gaia", key, level, data[key]) for level, key in select("gaia", groups, profile)]


def answer(text):
    return text.rsplit("FINAL ANSWER:", 1)[-1].strip()


async def evaluate(agent, case):
    row = case.data
    prompt = row["Question"]
    if name := row["file_name"]:
        path = attachment(data_dir(), name)
        await agent.workspace.write_bytes(name, path.read_bytes())
        prompt += f"\nAttachment: /workspace/{name}"
    result = await agent.run(prompt + "\nFinish with FINAL ANSWER: followed only by the answer, "
                             "a number, a few words or a comma-separated list, without extra units.")
    return {"accuracy": float(scorer()(answer(result.output), row["Final answer"]))}
