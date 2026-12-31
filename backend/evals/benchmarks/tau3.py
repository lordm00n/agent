"""τ³ 文本任务：每题一个 worker，官方 runner 串行调度试验。"""

import asyncio
import json
import os
import subprocess
from pathlib import Path
from time import monotonic

from evals.agent import open_agent
from evals.cases import Case, ROOT, SELECTIONS, select
from server.tools.dispatcher import Tool, current_tool_call_id
from server.tools.registry import ToolRegistry


def load(profile):
    root = Path(os.environ["TAU2_DATA_DIR"]) / "tau2/domains"
    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()
    if revision != "fc0055dc4e0a316c3f83133267fbd6faaa770992" or subprocess.run(
        ["git", "diff", "--quiet", "HEAD", "--", "airline", "retail", "telecom"], cwd=root
    ).returncode:
        raise ValueError("expected unmodified tau2-bench v1.0.1 data")
    groups = {domain: json.loads((root / domain / "split_tasks.json").read_text())["base"]
              for domain in SELECTIONS["tau3"]["groups"]}
    return [Case("tau3", f"{domain}:{key}", domain) for domain, key in select("tau3", groups, profile)]


class ProxyTools(ToolRegistry):
    """不重跑模型。复用 loop 已组装的 assistant 消息，整批只向官方环境发一次。"""

    def __init__(self, tools, exchange, prefix=()):
        super().__init__()
        self.exchange = exchange
        self.prefix = prefix
        for tool in tools:
            self.register(Tool(tool["name"], tool["description"], tool["parameters"], self._result))

    def stream(self, messages, tools):
        self.messages = messages
        return self.model.stream([*self.prefix, *messages], tools)

    def begin_tool_batch(self):
        self.results = None
        self.calls = [{"id": t["id"], "name": t["function"]["name"],
                       "arguments": json.loads(t["function"]["arguments"])}
                      for t in self.messages[-1]["tool_calls"]]

    async def _result(self, args):
        result = self.results[current_tool_call_id.get()]
        if result["error"]:
            raise ValueError("domain tool error")
        return result["content"]

    async def execute(self, name, args, *, tool_call_id=None):
        if self.results is None:
            results = await self.exchange(self.calls)
            self.results = {r["id"]: r for r in results}
            if (len(results) != len(self.calls) or len(self.results) != len(results)
                    or set(self.results) != {c["id"] for c in self.calls}):
                raise ValueError("τ³ tool response mismatch")
        await self.dispatcher.dispatch(name, args, tool_call_id=tool_call_id)
        return self.results[tool_call_id]["content"] or ""


def history(ready):
    yield {"role": "system", "content": ready["policy"]}
    for msg in ready["history"]:
        item = {"role": msg["role"], "content": msg["content"]}
        if msg["role"] == "tool":
            item["tool_call_id"] = msg["id"]
        if msg.get("tool_calls"):
            item["tool_calls"] = [{"type": "function", "id": call["id"], "function": {
                "name": call["name"], "arguments": json.dumps(call["arguments"]),
            }} for call in msg["tool_calls"]]
        yield item


async def simulate(case, directory, settings, count, user_model, captured=None):
    env = {k: os.environ[k] for k in ("PATH", "HOME", "TMPDIR", "UV_CACHE_DIR") if k in os.environ}
    env.update(TAU2_DATA_DIR=str(Path(os.environ["TAU2_DATA_DIR"]).resolve()),
               OPENAI_API_KEY=os.environ["TAU3_API_KEY"], LITELLM_LOCAL_MODEL_COST_MAP="True",
               PYTHON_DOTENV_DISABLED="1")
    if os.getenv("TAU3_BASE_URL"):
        env["OPENAI_API_BASE"] = os.environ["TAU3_BASE_URL"]
    proc = await asyncio.create_subprocess_exec(
        "uv", "run", "--locked", "--script", str(ROOT / "benchmarks/tau3_worker.py"),
        cwd=directory, env=env, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL, limit=4 * 1024 * 1024,
    )

    async def send(**data):
        proc.stdin.write(json.dumps(data).encode() + b"\n")
        await proc.stdin.drain()

    async def receive():
        line = await proc.stdout.readline()
        if not line:
            raise RuntimeError("τ³ worker exited before finishing")
        msg = json.loads(line)
        if msg["type"] == "error":
            raise RuntimeError(f"τ³ worker: {msg['error']}")
        return msg

    async def exchange(batch):
        await send(trial=trial, calls=batch)
        msg = await receive()
        if msg["type"] != "results" or msg["trial"] != trial:
            raise ValueError("τ³ expected matching tool results")
        return msg["results"]

    completed = []
    try:
        await send(domain=case.group, task_id=case.id.split(":", 1)[1], trials=count,
                   user_model=user_model, model=settings.model)
        msg = await receive()
        while msg["type"] == "ready":
            trial = len(completed) + 1
            if trial > count or msg["trial"] != trial:
                raise ValueError("τ³ unexpected trial")
            path = directory / str(trial)
            path.mkdir()
            proxy = ProxyTools(msg["tools"], exchange, list(history(msg)))
            start = monotonic()
            async with open_agent(path, settings, registry=proxy) as agent:
                if captured is not None:
                    captured.append((agent, start))
                msg = await receive()
                while msg["type"] == "user" and msg["trial"] == trial:
                    turn = await agent.run(msg["content"])
                    await send(trial=trial, content=turn.output)
                    msg = await receive()
                if not agent.turns:
                    raise ValueError("τ³ missing agent turn")
            completed.append((agent, monotonic() - start))
        if msg["type"] != "finished" or len(completed) != count or len(msg["rewards"]) != count:
            raise ValueError("τ³ incomplete results")
        if await proc.wait() != 0:
            raise RuntimeError("τ³ worker failed")
        metrics = {f"pass^{k}": v for k, v in msg["pass_hat"].items()}
        return [(agent, elapsed, {"reward": reward, **metrics})
                for (agent, elapsed), reward in zip(completed, msg["rewards"], strict=True)]
    finally:
        proc.stdin.close()
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
