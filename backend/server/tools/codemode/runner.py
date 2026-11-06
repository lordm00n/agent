"""codemode 沙箱侧 runner:后端按文本注入,仅依赖标准库,宿主不 import 本文件。

职责:起最小 WebSocket server,校验宿主 hello 后把 script.py 按异步函数体执行,
tools/tools_sync 双桩经桥把调用发回宿主、按 call id 等结果;回收 print/return/异常。
"""

import argparse
import ast
import asyncio
import base64
import concurrent.futures
import gc
import hashlib
import inspect
import json
import re
import socket
import threading
import traceback
import warnings
from pathlib import Path

MAX_FRAME = 16 * 1024 * 1024
MAX_RETURN_BYTES = 64 * 1024
WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


class ToolError(Exception):
    """嵌套 tool 失败:脚本可 try/except 捕获。"""


# --- 最小 RFC 6455 服务端(只服务宿主一个客户端:文本帧 + ping/close) ---

def _recv_exact(conn, n: int) -> bytes:
    buf = b""
    while len(buf) < n:
        chunk = conn.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("websocket closed")
        buf += chunk
    return buf


def _read_frame(conn):
    payload = b""
    while True:
        head = _recv_exact(conn, 2)
        fin, opcode = head[0] & 0x80, head[0] & 0x0F
        masked, length = head[1] & 0x80, head[1] & 0x7F
        if length == 126:
            length = int.from_bytes(_recv_exact(conn, 2), "big")
        elif length == 127:
            length = int.from_bytes(_recv_exact(conn, 8), "big")
        if length > MAX_FRAME:
            raise ConnectionError("websocket frame too large")
        mask = _recv_exact(conn, 4) if masked else b""
        data = _recv_exact(conn, length) if length else b""
        if masked:
            data = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
        if opcode in (1, 2, 0):
            payload += data
            if fin:
                return 1, payload
        elif opcode == 9:
            _send_frame(conn, 10, data)
        elif opcode == 8:
            try:
                _send_frame(conn, 8, b"")  # 回 close 帧,宿主 close() 才不干等超时
            except OSError:
                pass
            raise ConnectionError("websocket closed by host")


def _send_frame(conn, opcode: int, payload: bytes) -> None:
    head = bytes([0x80 | opcode])
    if len(payload) < 126:
        head += bytes([len(payload)])
    elif len(payload) < 65536:
        head += bytes([126]) + len(payload).to_bytes(2, "big")
    else:
        head += bytes([127]) + len(payload).to_bytes(8, "big")
    conn.sendall(head + payload)


def _handshake(conn) -> None:
    raw = b""
    while b"\r\n\r\n" not in raw:
        chunk = conn.recv(1)
        if not chunk:
            raise ConnectionError("websocket handshake aborted")
        raw += chunk
    match = re.search(rb"Sec-WebSocket-Key:\s*(\S+)", raw, re.IGNORECASE)
    if not match:
        raise ConnectionError("missing Sec-WebSocket-Key")
    accept = base64.b64encode(hashlib.sha1(match.group(1) + WS_GUID.encode()).digest()).decode()
    conn.sendall((
        "HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"
        f"Connection: Upgrade\r\nSec-WebSocket-Accept: {accept}\r\n\r\n"
    ).encode())


# --- 桥:call/result 按 id 配对,bridge 线程独立于脚本事件循环 ---

class Bridge:
    def __init__(self, conn):
        self._conn = conn
        self._send_lock = threading.Lock()
        self._lock = threading.Lock()
        self._pending: dict[int, tuple] = {}
        self._next_id = 0

    def send(self, obj: dict) -> None:
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        with self._send_lock:
            _send_frame(self._conn, 1, data)

    def _register(self, entry) -> int:
        with self._lock:
            self._next_id += 1
            self._pending[self._next_id] = entry
            return self._next_id

    def call_sync(self, name: str, args: dict):
        fut: concurrent.futures.Future = concurrent.futures.Future()
        call_id = self._register(("sync", fut))
        self.send({"v": 1, "type": "call", "id": call_id, "name": name, "args": args})
        return fut.result()

    async def call_async(self, name: str, args: dict):
        loop = asyncio.get_running_loop()
        fut = loop.create_future()
        call_id = self._register(("async", loop, fut))
        self.send({"v": 1, "type": "call", "id": call_id, "name": name, "args": args})
        return await fut

    def deliver(self, msg: dict) -> None:
        with self._lock:
            entry = self._pending.pop(msg.get("id"), None)
        if entry is None:
            return
        if msg.get("ok"):
            kind, value = "value", msg.get("value")
        else:
            kind, value = "error", ToolError(msg.get("error") or "tool call failed")
        if entry[0] == "sync":
            fut = entry[1]
            if not fut.done():
                (fut.set_result if kind == "value" else fut.set_exception)(value)
        else:
            _, loop, fut = entry

            def _settle():
                if not fut.done():
                    (fut.set_result if kind == "value" else fut.set_exception)(value)

            loop.call_soon_threadsafe(_settle)

    def fail_all(self, error: Exception) -> None:
        with self._lock:
            pending = list(self._pending.values())
            self._pending.clear()
        for entry in pending:
            if entry[0] == "sync":
                if not entry[1].done():
                    entry[1].set_exception(error)
            else:
                _, loop, fut = entry
                loop.call_soon_threadsafe(lambda f=fut: f.done() or f.set_exception(error))


def _receive_loop(bridge: Bridge, conn) -> None:
    try:
        while True:
            _, payload = _read_frame(conn)
            msg = json.loads(payload.decode("utf-8"))
            if msg.get("type") == "result":
                bridge.deliver(msg)
    except Exception:
        bridge.fail_all(ToolError("codemode bridge closed"))


# --- tools/tools_sync 双桩:从 tools.json 动态构造带显式参数名的函数 ---

def _nullable(schema) -> bool:
    if not isinstance(schema, dict):
        return False
    if isinstance(schema.get("type"), list) and "null" in schema["type"]:
        return True
    return any(isinstance(s, dict) and s.get("type") == "null" for key in ("anyOf", "oneOf") for s in schema.get(key) or [])


def _make_stub(bridge: Bridge, name: str, parameters: dict, *, is_async: bool):
    props = parameters.get("properties") or {}
    required = set(parameters.get("required") or [])

    def clean(kwargs: dict) -> dict:
        # 可选参数未显式传时签名默认 None,转发时丢弃(schema 本身可空的除外)
        return {k: v for k, v in kwargs.items() if v is not None or k in required or _nullable(props.get(k))}

    if is_async:
        async def stub(**kwargs):
            return await bridge.call_async(name, clean(kwargs))
    else:
        def stub(**kwargs):
            return bridge.call_sync(name, clean(kwargs))

    stub.__signature__ = inspect.Signature([
        inspect.Parameter(k, inspect.Parameter.KEYWORD_ONLY, default=inspect.Parameter.empty if k in required else None)
        for k in props
    ])
    return stub


def _build_tools(bridge: Bridge, specs: list):
    async_tools, sync_tools = type("Tools", (), {})(), type("Tools", (), {})()
    for spec in specs:
        attr = re.sub(r"[^0-9a-zA-Z_]", "_", spec["name"])
        setattr(async_tools, attr, _make_stub(bridge, spec["name"], spec.get("parameters") or {}, is_async=True))
        setattr(sync_tools, attr, _make_stub(bridge, spec["name"], spec.get("parameters") or {}, is_async=False))
    return async_tools, sync_tools


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--token", required=True)
    args = parser.parse_args()
    base = Path(__file__).resolve().parent
    specs = json.loads((base / "tools.json").read_text(encoding="utf-8"))["tools"]
    script_src = (base / "script.py").read_text(encoding="utf-8")

    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind(("127.0.0.1", args.port))
    server.listen(1)
    conn, _ = server.accept()
    try:
        _handshake(conn)
        _, payload = _read_frame(conn)
        hello = json.loads(payload.decode("utf-8"))
        if hello.get("type") != "hello" or hello.get("token") != args.token:
            return 2
        bridge = Bridge(conn)
        bridge.send({"v": 1, "type": "ready"})
        threading.Thread(target=_receive_loop, args=(bridge, conn), daemon=True).start()
        tools_obj, tools_sync_obj = _build_tools(bridge, specs)

        def script_print(*values, sep=" ", end="\n", **_ignored):
            text = sep.join(str(v) for v in values) + (end or "")
            if text:
                bridge.send({"v": 1, "type": "output", "text": text})

        async def run_script():
            tree = ast.parse(script_src, filename="script.py")
            func = ast.AsyncFunctionDef(
                name="__codemode__",
                args=ast.arguments(posonlyargs=[], args=[], vararg=None, kwonlyargs=[], kw_defaults=[], kwarg=None, defaults=[]),
                body=tree.body or [ast.Pass()],
                decorator_list=[],
            )
            module = ast.Module(body=[func], type_ignores=[])
            ast.fix_missing_locations(module)
            namespace = {
                "__builtins__": __builtins__,
                "tools": tools_obj,
                "tools_sync": tools_sync_obj,
                "asyncio": asyncio,
                "print": script_print,
                "ToolError": ToolError,
            }
            exec(compile(module, "script.py", "exec"), namespace)
            return await namespace["__codemode__"]()

        value, error = None, None
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            try:
                value = asyncio.run(run_script())
            except BaseException as e:  # 脚本层一切失败都收敛为 done{ok:false}
                error = e
            gc.collect()  # 让未 await 的协程在此处发出警告,便于提示模型
        for w in caught:
            if "never awaited" in str(w.message):
                bridge.send({"v": 1, "type": "output", "text": "[codemode warning: a tool call coroutine was never awaited; use `await tools.<name>(...)` or `tools_sync.<name>(...)`]\n"})
        if error is not None:
            bridge.send({"v": 1, "type": "done", "ok": False, "error": {
                "name": type(error).__name__, "message": str(error),
                "traceback": "".join(traceback.format_exception(type(error), error, error.__traceback__)),
            }})
            return 0
        try:
            encoded = json.dumps(value, ensure_ascii=False)
        except (TypeError, ValueError) as e:
            bridge.send({"v": 1, "type": "done", "ok": False, "error": {
                "name": "ValueError", "message": f"return value is not JSON serializable: {e}", "traceback": "",
            }})
            return 0
        if len(encoded.encode("utf-8")) > MAX_RETURN_BYTES:
            bridge.send({"v": 1, "type": "done", "ok": False, "error": {
                "name": "ValueError",
                "message": "return value exceeds the 64KB limit; write large data with tools.write and return a path or summary instead",
                "traceback": "",
            }})
            return 0
        bridge.send({"v": 1, "type": "done", "ok": True, "value": value})
        return 0
    finally:
        conn.close()
        server.close()


if __name__ == "__main__":
    raise SystemExit(main())
