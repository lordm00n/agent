"""codemode 工具:宿主侧执行器。

把 runner.py/script.py/tools.json 注入沙箱,后台启动 runner,经 workspace.endpoint
连入其 WebSocket,逐帧把嵌套调用并发分发回 ToolDispatcher,回收结果信封。
脚本层结局(completed/script_error/timeout)不抛异常;基础设施失败抛给 dispatcher
按既有 {error} 契约收敛,且不回退宿主机执行模型代码。
"""

import asyncio
import json
import logging
import secrets
import shlex
import time
from pathlib import Path

from websockets.asyncio.client import connect as ws_connect

from server.sandbox.workspace import Workspace
from server.tools.dispatcher import Tool, ToolDispatcher
from server.tools.file_versions import FileVersionTracker, current_file_tracker

from .declarations import render_declarations, tool_specs

logger = logging.getLogger(__name__)

MAX_OUTPUT = 64 * 1024
MAX_FRAME = 16 * 1024 * 1024
RUNNER_SOURCE = Path(__file__).with_name("runner.py").read_text(encoding="utf-8")

_DESCRIPTION_BODY = """The code is the body of an async function: top-level `await` and `return` work; do not define an entry point or call asyncio.run().
- `await tools.<name>(...)` calls a tool asynchronously; use asyncio.gather(tools.<name>(...), ...) for concurrent calls.
- `tools_sync.<name>(...)` has the same signature and return value but blocks; use it for sequential steps and plain helper functions.
- Tool failures raise ToolError (catchable with try/except). print() output is collected; `return` a JSON-serializable value as the result.
- Output and return values are each capped at 64KB; write large data with tools.write and return a path or summary.
- Prefer tools/tools_sync over direct file or process access: they go through the same validation as direct tool calls.

Available tools (Python declarations):
"""


class _StartupError(RuntimeError):
    """runner 在 ready 之前失败:可换端口有限重试。"""


def _accumulate(state: dict, text: str) -> None:
    room = MAX_OUTPUT - state["output_len"]
    if room <= 0:
        state["truncated"] = True
        return
    state["output"].append(text[:room])
    state["output_len"] += min(len(text), room)
    if len(text) > room:
        state["truncated"] = True


def _output_text(state: dict) -> str:
    text = "".join(state["output"])
    return text + "\n[output truncated]" if state["truncated"] else text


def make_codemode_tool(workspace: Workspace, dispatcher: ToolDispatcher, callable_tools: list[Tool]) -> Tool:
    specs = tool_specs(callable_tools)
    allowed_names = frozenset(t.name for t in callable_tools)
    head = (
        f"Run Python code that orchestrates the other tools locally in {workspace.root}.\n"
        if workspace.mode == "local"
        else "Run Python code that orchestrates the other tools inside the sandbox workspace.\n"
    )
    description = head + _DESCRIPTION_BODY + "\n```python\n" + render_declarations(callable_tools) + "\n```"
    run_lock = asyncio.Lock()  # per-run 一把:同 run 同时只跑一个脚本

    async def fn(args: dict) -> dict:
        timeout = args.get("timeout_seconds", 60)
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not 1 <= timeout <= 300:
            raise ValueError("timeout_seconds must be a number between 1 and 300")
        state: dict = {"output": [], "output_len": 0, "truncated": False, "calls": []}
        parent_tracker = dispatcher.context.file_tracker
        script_tracker = parent_tracker.fork() if isinstance(parent_tracker, FileVersionTracker) else None
        async with run_lock:
            token = current_file_tracker.set(script_tracker) if script_tracker is not None else None
            try:
                return await asyncio.wait_for(
                    _execute(workspace, dispatcher, specs, allowed_names, args["code"], state), timeout
                )
            except TimeoutError:
                return {"status": "timeout", "output": _output_text(state), "return_value": None, "calls": state["calls"]}
            finally:
                if token is not None:
                    current_file_tracker.reset(token)

    return Tool(
        name="codemode",
        description=description,
        parameters={
            "type": "object",
            "properties": {
                "code": {"type": "string", "description": "Python code (async function body) orchestrating tools via tools/tools_sync"},
                "timeout_seconds": {"type": "number", "description": "Hard timeout for the whole script, seconds (default 60, 1-300)"},
            },
            "required": ["code"],
        },
        fn=fn,
        execution_mode="parallel",  # 不能 sequential:脚本全程持有会让嵌套 sequential 工具自锁
        backgroundable=True,
    )


async def _execute(workspace, dispatcher, specs, allowed_names: frozenset[str], code: str, state: dict) -> dict:
    last: _StartupError | None = None
    for _ in range(3):
        state["calls"] = []
        try:
            return await _attempt(workspace, dispatcher, specs, allowed_names, code, state)
        except _StartupError as e:
            last = e
    raise RuntimeError(str(last))


async def _dispatch_and_reply(
    conn, dispatcher, allowed_names: frozenset[str], state: dict, msg: dict, send_lock: asyncio.Lock
) -> None:
    started = time.monotonic()
    name = msg.get("name", "")
    if name not in allowed_names:
        from server.tools.dispatcher import ToolOutcome
        outcome = ToolOutcome(ok=False, error=f"tool {name!r} is not allowed inside codemode")
    else:
        outcome = await dispatcher.dispatch(name, msg.get("args") or {}, source="codemode")
    state["calls"].append({
        "name": name,
        "status": "ok" if outcome.ok else "error",
        "duration_ms": int((time.monotonic() - started) * 1000),
    })
    payload = {"v": 1, "type": "result", "id": msg.get("id"), "ok": outcome.ok}
    if outcome.ok:
        payload["value"] = outcome.value
    else:
        payload["error"] = outcome.error or "tool call failed"
    try:
        async with send_lock:
            await conn.send(json.dumps(payload, ensure_ascii=False))
    except Exception:
        pass  # 脚本已结束/连接已关:回复无处可去,记录已保留


async def _attempt(workspace, dispatcher, specs, allowed_names: frozenset[str], code: str, state: dict) -> dict:
    exec_id = secrets.token_hex(6)
    token = secrets.token_urlsafe(24)
    port = 20000 + secrets.randbelow(20000)
    base = workspace.scratch_dir(exec_id)
    runner_path = f"{base}/runner.py"
    handle = None
    conn = None
    tasks: set[asyncio.Task] = set()
    send_lock = asyncio.Lock()
    try:
        await workspace.write_text(runner_path, RUNNER_SOURCE)
        await workspace.write_text(f"{base}/script.py", code)
        await workspace.write_text(f"{base}/tools.json", json.dumps({"tools": specs}, ensure_ascii=False))
        handle = await workspace.start_background(f"python3 {shlex.quote(runner_path)} --port {port} --token {token}")
        endpoint = await workspace.endpoint(port)
        conn = await _connect(workspace, handle, endpoint)
        await conn.send(json.dumps({"v": 1, "type": "hello", "token": token}))
        ready = json.loads(await conn.recv())
        if ready.get("type") != "ready":
            raise _StartupError(f"codemode runner protocol error: expected ready, got {ready.get('type')!r}")
        done = None
        async for raw in conn:
            msg = json.loads(raw)
            kind = msg.get("type")
            if kind == "output":
                _accumulate(state, msg.get("text", ""))
            elif kind == "call":
                task = asyncio.create_task(_dispatch_and_reply(conn, dispatcher, allowed_names, state, msg, send_lock))
                tasks.add(task)
                task.add_done_callback(tasks.discard)
            elif kind == "done":
                done = msg
                break
        if done is None:
            raise RuntimeError("codemode bridge closed before the script finished")
        if done.get("ok"):
            return {"status": "completed", "output": _output_text(state), "return_value": done.get("value"), "calls": state["calls"]}
        return {
            "status": "script_error", "output": _output_text(state), "return_value": None,
            "error": done.get("error") or {"name": "Error", "message": "script failed", "traceback": ""},
            "calls": state["calls"],
        }
    finally:
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if conn is not None:
            try:
                await conn.close()
            except Exception:
                pass
        if handle is not None:
            try:
                for _ in range(20):  # 给 runner 收到断开后自行退出的宽限,超时才 interrupt
                    if not (await workspace.background_status(handle))["running"]:
                        break
                    await asyncio.sleep(0.025)
                else:
                    await workspace.interrupt_background(handle)
            except Exception:
                pass
        try:
            await workspace.delete_dir(base)
        except Exception:
            logger.warning("failed to clean up codemode scratch dir %s", base, exc_info=True)


async def _connect(workspace, handle, endpoint):
    started = time.monotonic()
    while True:
        status = await workspace.background_status(handle)
        if not status["running"]:
            tail = await workspace.background_output_tail(handle)
            raise _StartupError(f"codemode runner exited before ready (exit_code={status['exit_code']}): {tail.strip()[-500:]}")
        try:
            return await ws_connect(endpoint.url, additional_headers=endpoint.headers or None, max_size=MAX_FRAME, close_timeout=1)
        except Exception as e:
            if time.monotonic() - started > 5:
                raise _StartupError(f"cannot connect to codemode runner: {e}") from e
            await asyncio.sleep(0.05)
