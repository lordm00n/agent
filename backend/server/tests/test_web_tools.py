"""web_search(Tavily)与 web_fetch 工具测试:通过 httpx.MockTransport 与自定义解析器隔离外网。"""

import json

import httpx
import pytest

from server.sandbox.workspace import LocalWorkspaceBackend, SandboxWorkspace
from server.settings import Settings
from server.tools.builtin import build_registry
from server.tools.dispatcher import ExecutionContext
from server.tools.registry import ToolRegistry
from server.tools.web_fetch import MAX_RAW_BYTES, make_web_fetch_tool
from server.tools.web_search import MAX_SNIPPET_CHARS, make_web_search_tool


def _registry(*tools) -> ToolRegistry:
    reg = ToolRegistry()
    for t in tools:
        reg.register(t)
    return reg


def _mock_client(handler):
    return lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=False)


async def _public_resolver(_host: str, _port: int) -> list[str]:
    return ["93.184.216.34"]


# --- web_search (Tavily) ---


# 正常路径:携带 Bearer Key 与参数请求 Tavily,规范化结果列表并截断超长摘要
async def test_web_search_calls_tavily_and_normalizes_results():
    captured = {}

    def handler(req: httpx.Request) -> httpx.Response:
        captured["auth"] = req.headers.get("authorization")
        captured["body"] = json.loads(req.content)
        return httpx.Response(200, json={
            "query": "python 3.14",
            "results": [
                {"title": "Python 3.14", "url": "https://python.org", "content": "x" * (MAX_SNIPPET_CHARS + 50), "score": 0.95},
                {"title": "Release", "url": "https://docs.python.org", "content": "notes", "score": None},
            ],
        })

    reg = _registry(make_web_search_tool("tvly-test-key", client_factory=_mock_client(handler)))
    out = json.loads(await reg.execute("web_search", {
        "query": "  python 3.14  ", "max_results": 20, "topic": "news", "search_depth": "advanced",
    }))
    assert captured["auth"] == "Bearer tvly-test-key"
    assert captured["body"] == {
        "query": "python 3.14",
        "max_results": 10,  # 超过上限自动钳位到 10
        "topic": "news",
        "search_depth": "advanced",
        "include_answer": False,
    }
    res = out["result"]
    assert res["query"] == "python 3.14"
    assert len(res["results"]) == 2
    assert res["results"][0]["content"].endswith("…")
    assert len(res["results"][0]["content"]) == MAX_SNIPPET_CHARS + 1
    assert res["results"][0]["score"] == 0.95
    assert res["results"][1]["score"] is None


# 非法入参(空查询、未知 topic/search_depth):不发外网请求,直接返回 error
async def test_web_search_rejects_invalid_arguments():
    called = False

    def handler(_req: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(200, json={"results": []})

    reg = _registry(make_web_search_tool("tvly-k", client_factory=_mock_client(handler)))
    for args in (
        {"query": "   "},
        {"query": "hi", "topic": "sports"},
        {"query": "hi", "search_depth": "ultra"},
    ):
        out = json.loads(await reg.execute("web_search", args))
        assert "error" in out
    assert called is False


# 上游鉴权失败/限流/5xx:收敛为明确 error 且绝不在报错中泄露 API Key
@pytest.mark.parametrize("status_code,expected", [
    (401, "invalid or unauthorized"),
    (429, "rate limit"),
    (503, "HTTP 503"),
])
async def test_web_search_upstream_errors_hide_api_key(status_code, expected):
    secret = "tvly-super-secret-value"
    reg = _registry(make_web_search_tool(secret, client_factory=_mock_client(lambda _r: httpx.Response(status_code, text="fail"))))
    out = json.loads(await reg.execute("web_search", {"query": "test"}))
    assert expected in out["error"]
    assert secret not in out["error"]


# 注册开关:仅当 settings.tavily_api_key 非空时注入 web_search(并行、不转后台、暴露给 codemode)
def test_build_registry_registers_web_search_only_when_tavily_key_configured(tmp_path):
    ws = SandboxWorkspace(LocalWorkspaceBackend(tmp_path), root="/workspace")
    base = dict(
        api_key="sk", base_url=None, model="m", workspace_root=str(tmp_path),
        database_url="sqlite+aiosqlite://", jwt_secret="jwt", redis_url="redis://localhost:6379/0",
        token_ttl_secs=3600, sandbox_local_simulation=True,
    )
    reg_off = build_registry(ws, context=ExecutionContext(workspace=ws, settings=Settings(**base, tavily_api_key="")))
    assert "web_search" not in reg_off.dispatcher.tools
    assert "web_fetch" in reg_off.dispatcher.tools

    reg_on = build_registry(ws, context=ExecutionContext(workspace=ws, settings=Settings(**base, tavily_api_key="tvly-ok")))
    tool = reg_on.dispatcher.tools["web_search"]
    assert tool.execution_mode == "parallel"
    assert tool.backgroundable is False
    assert "async def web_search(" in reg_on.dispatcher.tools["codemode"].description
    assert "async def web_fetch(" in reg_on.dispatcher.tools["codemode"].description


# --- web_fetch ---


# HTML 抓取:提取 title、剔除 script/style/svg 并输出干净可读文本
async def test_web_fetch_extracts_html_text_and_title():
    html = (
        "<html><head><title>  Hello &amp; World </title><style>body{color:red}</style></head>"
        "<body><h1>Heading</h1><script>alert(1)</script><svg><text>ignored</text></svg>"
        "<p>First paragraph.</p><p>Second   line.</p></body></html>"
    )
    reg = _registry(make_web_fetch_tool(
        client_factory=_mock_client(lambda _r: httpx.Response(200, text=html, headers={"content-type": "text/html; charset=utf-8"})),
        resolver=_public_resolver,
    ))
    out = json.loads(await reg.execute("web_fetch", {"url": "https://example.com/doc"}))
    res = out["result"]
    assert res["status_code"] == 200
    assert res["content_type"] == "text/html"
    assert res["title"] == "Hello & World"
    assert "Heading" in res["content"]
    assert "First paragraph." in res["content"]
    assert "Second line." in res["content"]
    assert "alert(1)" not in res["content"]
    assert "color:red" not in res["content"]
    assert "ignored" not in res["content"]
    assert res["truncated"] is False


# 纯文本/JSON 响应:不走 HTML 剥离,直接保留正文且 title 为空
async def test_web_fetch_returns_json_and_plain_text():
    reg = _registry(make_web_fetch_tool(
        client_factory=_mock_client(lambda _r: httpx.Response(200, text='{"ok": true}', headers={"content-type": "application/json"})),
        resolver=_public_resolver,
    ))
    out = json.loads(await reg.execute("web_fetch", {"url": "https://example.com/api.json"}))
    assert out["result"]["title"] == ""
    assert out["result"]["content"] == '{"ok": true}'
    assert out["result"]["truncated"] is False


# 长度截断与字节上限:超过 max_chars 或 MAX_RAW_BYTES 时安全截断并置 truncated=True
async def test_web_fetch_truncates_long_text_and_large_body():
    reg = _registry(make_web_fetch_tool(
        client_factory=_mock_client(lambda _r: httpx.Response(200, content=b"a" * (MAX_RAW_BYTES + 1024), headers={"content-type": "text/plain"})),
        resolver=_public_resolver,
    ))
    out = json.loads(await reg.execute("web_fetch", {"url": "https://example.com/big.txt", "max_chars": 600}))
    assert len(out["result"]["content"]) == 600
    assert out["result"]["truncated"] is True


# 非文本二进制响应(PDF/图片):直接拒绝,避免把二进制乱码塞进模型上下文
async def test_web_fetch_rejects_binary_content_type():
    reg = _registry(make_web_fetch_tool(
        client_factory=_mock_client(lambda _r: httpx.Response(200, content=b"%PDF-1.7", headers={"content-type": "application/pdf"})),
        resolver=_public_resolver,
    ))
    out = json.loads(await reg.execute("web_fetch", {"url": "https://example.com/a.pdf"}))
    assert "unsupported content type" in out["error"]


# SSRF 防护:拦截非 http(s) 协议、带凭据 URL、以及全部回环/私网/链路本地/CGNAT/组播地址
@pytest.mark.parametrize("url,ips", [
    ("file:///etc/passwd", []),
    ("ftp://example.com/a", ["93.184.216.34"]),
    ("https://user:pass@example.com/", ["93.184.216.34"]),
    ("http://127.0.0.1:8080/v1/sandboxes", []),
    ("http://[::1]:6379/", []),
    ("http://[::ffff:127.0.0.1]/", []),
    ("http://10.0.0.1/", []),
    ("http://192.168.1.1/", []),
    ("http://169.254.169.254/latest/meta-data/", []),
    ("http://100.64.0.1/", []),
    ("http://224.0.0.1/", []),
    ("http://internal.local/", ["127.0.0.1"]),
    ("http://dual.example/", ["93.184.216.34", "10.0.0.5"]),
])
async def test_web_fetch_blocks_ssrf_targets(url, ips):
    called = False

    def handler(_req: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(200, text="should not run")

    async def resolver(_host: str, _port: int) -> list[str]:
        return ips

    reg = _registry(make_web_fetch_tool(client_factory=_mock_client(handler), resolver=resolver))
    out = json.loads(await reg.execute("web_fetch", {"url": url}))
    assert "error" in out
    assert called is False


# 重定向安全:公网相对重定向正常跟随;一旦跳转到私网/回环地址立刻拦截
async def test_web_fetch_validates_every_redirect_hop():
    def handler(req: httpx.Request) -> httpx.Response:
        if str(req.url) == "https://example.com/start":
            return httpx.Response(302, headers={"location": "/final"})
        if str(req.url) == "https://example.com/final":
            return httpx.Response(200, text="arrived", headers={"content-type": "text/plain"})
        if str(req.url) == "https://example.com/evil":
            return httpx.Response(302, headers={"location": "http://127.0.0.1:8080/secret"})
        return httpx.Response(500, text="unexpected")

    reg = _registry(make_web_fetch_tool(client_factory=_mock_client(handler), resolver=_public_resolver))

    ok = json.loads(await reg.execute("web_fetch", {"url": "https://example.com/start"}))
    assert ok["result"]["url"] == "https://example.com/final"
    assert ok["result"]["content"] == "arrived"

    blocked = json.loads(await reg.execute("web_fetch", {"url": "https://example.com/evil"}))
    assert "blocked non-public host" in blocked["error"]


# 重定向环路:超过最大跳数后报错收敛,不无限循环
async def test_web_fetch_stops_redirect_loop():
    reg = _registry(make_web_fetch_tool(
        client_factory=_mock_client(lambda r: httpx.Response(302, headers={"location": str(r.url)})),
        resolver=_public_resolver,
    ))
    out = json.loads(await reg.execute("web_fetch", {"url": "https://example.com/loop"}))
    assert "too many redirects" in out["error"]
