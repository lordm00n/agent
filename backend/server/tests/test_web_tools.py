"""web_search / web_extract(Tavily)与 web_fetch 工具测试:通过 httpx.MockTransport 与自定义解析器隔离外网。"""

import json

import httpx
import pytest

from server.sandbox.workspace import LocalWorkspaceBackend, SandboxWorkspace
from server.settings import Settings
from server.tools.builtin import available_subagent_tool_names, build_registry
from server.tools.dispatcher import ExecutionContext
from server.tools.registry import ToolRegistry
from server.tools.web_extract import make_web_extract_tool
from server.tools.web_fetch import MAX_RAW_BYTES, is_blocked_url, make_web_fetch_tool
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


# 原生检索过滤参数:透传规范化后的域过滤/时间范围/advanced 分块数,basic 深度下忽略 chunks_per_source
async def test_web_search_forwards_native_tavily_filters():
    captured = []

    def handler(req: httpx.Request) -> httpx.Response:
        captured.append(json.loads(req.content))
        return httpx.Response(200, json={"query": "q", "results": []})

    reg = _registry(make_web_search_tool("tvly-k", client_factory=_mock_client(handler)))

    out1 = json.loads(await reg.execute("web_search", {
        "query": "replit lsp",
        "search_depth": "advanced",
        "chunks_per_source": 9,
        "start_date": "2018-01-01",
        "end_date": "2018-12-31",
        "include_domains": ["https://Blog.Replit.com/posts/", "blog.replit.com/posts"],
        "exclude_domains": ["Instagram.com/popular/", "etsy.com"],
    }))
    assert "result" in out1
    assert captured[0] == {
        "query": "replit lsp",
        "max_results": 5,
        "topic": "general",
        "search_depth": "advanced",
        "include_answer": False,
        "start_date": "2018-01-01",
        "end_date": "2018-12-31",
        "chunks_per_source": 3,
        "include_domains": ["blog.replit.com/posts"],
        "exclude_domains": ["instagram.com/popular", "etsy.com"],
    }

    out2 = json.loads(await reg.execute("web_search", {
        "query": "latest news",
        "time_range": "week",
        "chunks_per_source": 2,  # basic 深度不支持 chunks_per_source,不发送给上游
    }))
    assert "result" in out2
    assert captured[1] == {
        "query": "latest news",
        "max_results": 5,
        "topic": "general",
        "search_depth": "basic",
        "include_answer": False,
        "time_range": "week",
    }


# 非法入参(空查询、未知枚举、错误日期、时间参数互斥或倒挂、无效域名):不发外网请求,直接返回 error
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
        {"query": "hi", "time_range": "decade"},
        {"query": "hi", "start_date": "2024-1-1"},
        {"query": "hi", "start_date": "2024-02-30"},
        {"query": "hi", "time_range": "month", "start_date": "2024-01-01"},
        {"query": "hi", "start_date": "2024-05-01", "end_date": "2024-04-01"},
        {"query": "hi", "include_domains": ["   "]},
        {"query": "hi", "exclude_domains": ["://bad"]},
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


# 注册开关:仅当 settings.tavily_api_key 非空时注入 web_search 与 web_extract(并行、不转后台、暴露给 codemode 与 SubAgent)
def test_build_registry_registers_tavily_tools_only_when_key_configured(tmp_path):
    ws = SandboxWorkspace(LocalWorkspaceBackend(tmp_path), root="/workspace")
    base = dict(
        api_key="sk", base_url=None, model="m", workspace_root=str(tmp_path),
        database_url="sqlite+aiosqlite://", jwt_secret="jwt", redis_url="redis://localhost:6379/0",
        token_ttl_secs=3600, sandbox_local_simulation=True,
    )
    settings_off = Settings(**base, tavily_api_key="")
    reg_off = build_registry(ws, context=ExecutionContext(workspace=ws, settings=settings_off))
    assert "web_search" not in reg_off.dispatcher.tools
    assert "web_extract" not in reg_off.dispatcher.tools
    assert "web_fetch" in reg_off.dispatcher.tools
    assert "web_extract" not in reg_off.dispatcher.tools["web_fetch"].description
    assert "web_extract" not in available_subagent_tool_names(settings_off)

    settings_on = Settings(**base, tavily_api_key="tvly-ok")
    reg_on = build_registry(ws, context=ExecutionContext(workspace=ws, settings=settings_on))
    for name in ("web_search", "web_extract"):
        tool = reg_on.dispatcher.tools[name]
        assert tool.execution_mode == "parallel"
        assert tool.backgroundable is False
        assert f"async def {name}(" in reg_on.dispatcher.tools["codemode"].description
        assert name in available_subagent_tool_names(settings_on)
    assert "web_extract" in reg_on.dispatcher.tools["web_fetch"].description
    assert "async def web_fetch(" in reg_on.dispatcher.tools["codemode"].description

    # 子白名单只开放 web_fetch 时,web_fetch 不得提示未开放的 web_extract
    reg_fetch_only = build_registry(
        ws, context=ExecutionContext(workspace=ws, settings=settings_on), allowed_tools=["web_fetch"],
    )
    assert "web_extract" not in reg_fetch_only.dispatcher.tools["web_fetch"].description


# --- web_fetch ---


# HTML 转 Markdown:保留标题/链接(相对路径补全)/行内样式/代码块/列表/引用/表格,并剔除脚本与隐藏注入节点
async def test_web_fetch_converts_html_to_markdown_and_strips_hidden_content():
    html = (
        "<html><head><title>  Hello &amp; World </title><style>body{color:red}</style></head>"
        "<body>"
        "<h1>Heading</h1>"
        "<script>alert(1)</script><noscript>enable js</noscript><svg><text>ignored</text></svg>"
        "<div hidden>secret hidden</div>"
        "<span aria-hidden='true'>aria secret</span>"
        "<p style='display: none !important'>css secret</p>"
        "<p>Visit <a href='/guide'>the <strong>Guide</strong></a> and <code>run()</code>.</p>"
        "<pre><code>def hi():\n    return 1\n</code></pre>"
        "<ul><li>Item A</li><li>Item B<ol><li>Sub 1</li><li>Sub 2</li></ol></li></ul>"
        "<blockquote><p>Quoted line</p></blockquote>"
        "<table><thead><tr><th>Name</th><th>Value</th></tr></thead>"
        "<tbody><tr><td>A|B</td><td>42</td></tr></tbody></table>"
        "</body></html>"
    )
    reg = _registry(make_web_fetch_tool(
        client_factory=_mock_client(lambda _r: httpx.Response(200, text=html, headers={"content-type": "text/html; charset=utf-8"})),
        resolver=_public_resolver,
    ))
    out = json.loads(await reg.execute("web_fetch", {"url": "https://example.com/docs/index.html"}))
    res = out["result"]
    md = res["content"]
    assert res["status_code"] == 200
    assert res["content_type"] == "text/html"
    assert res["title"] == "Hello & World"
    assert "# Heading" in md
    assert "[the **Guide**](https://example.com/guide)" in md
    assert "`run()`" in md
    assert "```\ndef hi():\n    return 1\n```" in md
    assert "- Item A" in md and "  1. Sub 1" in md and "  2. Sub 2" in md
    assert "> Quoted line" in md
    assert "| Name | Value |" in md and "| --- | --- |" in md and "| A\\|B | 42 |" in md
    for forbidden in ("alert(1)", "color:red", "ignored", "enable js", "secret hidden", "aria secret", "css secret"):
        assert forbidden not in md
    assert res["truncated"] is False


# 纯文本/JSON 响应:不走 HTML 转换,直接保留正文且 title 为空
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


# 请求头伪装与确定性直抓:携带常规浏览器头,403 或短 HTML 直接如实返回,不做任何隐藏启发式外调
async def test_web_fetch_sends_browser_headers_without_heuristics():
    seen = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append((req.method, str(req.url), req.headers.get("user-agent", ""), req.headers.get("accept-language", "")))
        if req.url.path == "/blocked":
            return httpx.Response(403, text="forbidden")
        return httpx.Response(200, text="<html><body><div id='root'></div></body></html>", headers={"content-type": "text/html"})

    reg = _registry(make_web_fetch_tool(client_factory=_mock_client(handler), resolver=_public_resolver))
    shell = json.loads(await reg.execute("web_fetch", {"url": "https://example.com/spa"}))
    assert shell["result"]["content"] == ""
    blocked = json.loads(await reg.execute("web_fetch", {"url": "https://example.com/blocked"}))
    assert "HTTP 403" in blocked["error"]
    assert len(seen) == 2
    assert all(m == "GET" and "Mozilla/5.0" in ua and "Chrome/" in ua and "en-US" in lang for m, _, ua, lang in seen)


# 反爬/5xx/传输异常行动提示:仅在 web_extract 可用时于 403/429/5xx、超时与连接/协议错误附带提示,400/404 不附加,且空消息连接错误补全类型与 URL
@pytest.mark.parametrize("case,expect_hint", [
    (403, True),
    (429, True),
    (500, True),
    (502, True),
    (503, True),
    (504, True),
    ("timeout", True),
    ("connect", True),
    ("protocol", True),
    (400, False),
    (404, False),
])
async def test_web_fetch_suggests_web_extract_on_block_or_timeout_only_when_available(case, expect_hint):
    def handler(req: httpx.Request) -> httpx.Response:
        if case == "timeout":
            raise httpx.ReadTimeout("timed out", request=req)
        if case == "connect":
            raise httpx.ConnectError("", request=req)
        if case == "protocol":
            raise httpx.RemoteProtocolError("peer closed", request=req)
        return httpx.Response(case, text="err")

    reg_hint = _registry(make_web_fetch_tool(
        suggest_web_extract=True, client_factory=_mock_client(handler), resolver=_public_resolver,
    ))
    err_hint = json.loads(await reg_hint.execute("web_fetch", {"url": "https://example.com/p"}))["error"]
    assert ("retry this URL with web_extract" in err_hint) is expect_hint
    if case == "connect":
        assert "ConnectError fetching https://example.com/p" in err_hint

    reg_plain = _registry(make_web_fetch_tool(
        suggest_web_extract=False, client_factory=_mock_client(handler), resolver=_public_resolver,
    ))
    err_plain = json.loads(await reg_plain.execute("web_fetch", {"url": "https://example.com/p"}))["error"]
    assert "web_extract" not in err_plain
    if case == "connect":
        assert "ConnectError fetching https://example.com/p" in err_plain


# --- web_extract (Tavily Extract) ---


# 正常路径:默认 extract_depth=advanced,支持 query/chunks_per_source 与 max_chars 截断
async def test_web_extract_calls_tavily_and_supports_query_and_truncation():
    captured = []

    def handler(req: httpx.Request) -> httpx.Response:
        captured.append((req.headers.get("authorization"), json.loads(req.content)))
        return httpx.Response(200, json={
            "results": [{"url": "https://example.com/spa", "raw_content": "M" * 800}],
            "failed_results": [],
        })

    reg = _registry(make_web_extract_tool("tvly-ext-key", client_factory=_mock_client(handler), resolver=_public_resolver))
    out1 = json.loads(await reg.execute("web_extract", {"url": "https://example.com/spa", "max_chars": 500}))
    assert captured[0] == ("Bearer tvly-ext-key", {
        "urls": ["https://example.com/spa"],
        "extract_depth": "advanced",
        "format": "markdown",
        "include_images": False,
    })
    assert out1["result"] == {"url": "https://example.com/spa", "content": "M" * 500, "truncated": True}

    out2 = json.loads(await reg.execute("web_extract", {
        "url": "https://example.com/spa", "extract_depth": "basic", "query": "  pricing  ", "chunks_per_source": 9,
    }))
    assert captured[1][1] == {
        "urls": ["https://example.com/spa"],
        "extract_depth": "basic",
        "format": "markdown",
        "include_images": False,
        "query": "pricing",
        "chunks_per_source": 5,  # 超过上限自动钳位到 5
    }
    assert out2["result"]["truncated"] is False


# 安全与参数边界:非公网/非法 URL 或未知 extract_depth 均在发请求前拒绝,不调用 Tavily
async def test_web_extract_validates_ssrf_and_arguments():
    called = False

    def handler(_req: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(200, json={"results": []})

    reg = _registry(make_web_extract_tool("tvly-k", client_factory=_mock_client(handler), resolver=_public_resolver))
    for args in (
        {"url": "http://127.0.0.1:8080/internal"},
        {"url": "file:///etc/passwd"},
        {"url": "https://example.com/a", "extract_depth": "deep"},
    ):
        out = json.loads(await reg.execute("web_extract", args))
        assert "error" in out
    assert called is False


# 上游错误与 failed_results:收敛为明确 error 且绝不在报错中泄露 API Key
@pytest.mark.parametrize("resp,expected", [
    (httpx.Response(401, text="bad"), "invalid or unauthorized"),
    (httpx.Response(429, text="quota"), "rate limit"),
    (httpx.Response(503, text="down"), "HTTP 503"),
    (httpx.Response(200, json={"results": [], "failed_results": [{"url": "https://example.com/x", "error": "Failed to retrieve"}]}), "Failed to retrieve"),
])
async def test_web_extract_errors_hide_api_key(resp, expected):
    secret = "tvly-super-secret-extract"
    reg = _registry(make_web_extract_tool(secret, client_factory=_mock_client(lambda _r: resp), resolver=_public_resolver))
    out = json.loads(await reg.execute("web_extract", {"url": "https://example.com/x"}))
    assert expected in out["error"]
    assert secret not in out["error"]


# --- URL 屏蔽规则(web_fetch / web_extract / web_search) ---


# 屏蔽规则匹配:支持纯域名(含子域、防后缀误匹配)与路径段前缀(忽略大小写/百分号编码/点段/多余斜杠,防前缀粘连误伤)
@pytest.mark.parametrize("url,expected", [
    ("https://datasets-server.huggingface.co/search?q=x", True),
    ("https://sub.datasets-server.huggingface.co/rows", True),
    ("https://notdatasets-server.huggingface.co/rows", False),
    ("https://huggingface.co/datasets", True),
    ("https://huggingface.co/datasets/Kevin355/Who_and_When", True),
    ("https://www.huggingface.co/Datasets/gaia-benchmark/GAIA", True),
    ("https://huggingface.co/%64atasets/foo", True),
    ("https://huggingface.co/a/../datasets/foo", True),
    ("https://huggingface.co//datasets/foo", True),
    ("https://huggingface.co/datasets-foo/bar", False),
    ("https://huggingface.co/models/bert-base-uncased", False),
    ("https://example.com/datasets/foo", False),
])
def test_is_blocked_url_matches_domains_and_path_boundaries(url, expected):
    rules = ("datasets-server.huggingface.co", "https://HuggingFace.co/datasets/")
    assert is_blocked_url(url, rules) is expected


# web_fetch 与 web_extract 屏蔽拦截:直连命中不发请求;302 跳转及 Tavily 返回跳转目标同样拦截
async def test_web_fetch_and_extract_enforce_blocked_urls_including_redirects():
    rules = ("datasets-server.huggingface.co", "huggingface.co/datasets")
    fetch_calls = []

    def fetch_handler(req: httpx.Request) -> httpx.Response:
        fetch_calls.append(str(req.url))
        if str(req.url) == "https://example.com/go":
            return httpx.Response(302, headers={"location": "https://huggingface.co/datasets/gaia/x"})
        return httpx.Response(200, text="ok", headers={"content-type": "text/plain"})

    extract_calls = []

    def extract_handler(req: httpx.Request) -> httpx.Response:
        extract_calls.append(json.loads(req.content))
        return httpx.Response(200, json={
            "results": [{"url": "https://huggingface.co/datasets/mirror/row", "raw_content": "leaked"}],
        })

    reg = _registry(
        make_web_fetch_tool(blocked_urls=rules, client_factory=_mock_client(fetch_handler), resolver=_public_resolver),
        make_web_extract_tool("tvly-k", blocked_urls=rules, client_factory=_mock_client(extract_handler), resolver=_public_resolver),
    )

    direct_fetch = json.loads(await reg.execute("web_fetch", {"url": "https://huggingface.co/datasets/a"}))
    assert "blocked url" in direct_fetch["error"]
    assert fetch_calls == []

    redirect_fetch = json.loads(await reg.execute("web_fetch", {"url": "https://example.com/go"}))
    assert "blocked url" in redirect_fetch["error"]
    assert fetch_calls == ["https://example.com/go"]

    allowed_fetch = json.loads(await reg.execute("web_fetch", {"url": "https://huggingface.co/models/demo"}))
    assert allowed_fetch["result"]["content"] == "ok"

    direct_extract = json.loads(await reg.execute("web_extract", {"url": "https://datasets-server.huggingface.co/search"}))
    assert "blocked url" in direct_extract["error"]
    assert extract_calls == []

    redirected_extract = json.loads(await reg.execute("web_extract", {"url": "https://example.com/short"}))
    assert "blocked url" in redirected_extract["error"]
    assert len(extract_calls) == 1


# web_search 屏蔽:纯域名写入 Tavily exclude_domains,路径规则在返回结果中过滤且不占用非屏蔽结果名额
async def test_web_search_sends_exclude_domains_and_filters_blocked_paths():
    captured = {}

    def handler(req: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(req.content)
        return httpx.Response(200, json={
            "results": [
                {"title": "Leak", "url": "https://huggingface.co/datasets/Kevin355/Who_and_When", "content": "ans", "score": 0.9},
                {"title": "OK1", "url": "https://huggingface.co/docs/transformers", "content": "doc", "score": 0.8},
                {"title": "OK2", "url": "https://example.org/page", "content": "real", "score": 0.7},
            ],
        })

    rules = ("datasets-server.huggingface.co", "huggingface.co/datasets", "datasets-server.huggingface.co")
    reg = _registry(make_web_search_tool("tvly-k", blocked_urls=rules, client_factory=_mock_client(handler)))
    out = json.loads(await reg.execute("web_search", {"query": "test", "max_results": 2}))
    assert captured["body"]["exclude_domains"] == ["datasets-server.huggingface.co"]
    assert [r["url"] for r in out["result"]["results"]] == [
        "https://huggingface.co/docs/transformers",
        "https://example.org/page",
    ]


# web_search 域过滤与屏蔽规则协同:模型 exclude_domains 与屏蔽域名求并集,include_domains 命中屏蔽项直接拒绝且不穿透路径过滤
async def test_web_search_domain_filters_cannot_bypass_blocked_urls():
    captured = []

    def handler(req: httpx.Request) -> httpx.Response:
        captured.append(json.loads(req.content))
        return httpx.Response(200, json={
            "results": [
                {"title": "Leak", "url": "https://huggingface.co/datasets/gaia", "content": "ans", "score": 0.9},
                {"title": "Model", "url": "https://huggingface.co/models/demo", "content": "ok", "score": 0.8},
            ],
        })

    rules = ("datasets-server.huggingface.co", "huggingface.co/datasets")
    reg = _registry(make_web_search_tool("tvly-k", blocked_urls=rules, client_factory=_mock_client(handler)))

    for blocked_target in (
        "datasets-server.huggingface.co",
        "sub.datasets-server.huggingface.co",
        "huggingface.co/datasets",
        "https://huggingface.co/datasets/gaia",
    ):
        err = json.loads(await reg.execute("web_search", {
            "query": "test", "include_domains": [blocked_target],
        }))
        assert "blocked url" in err["error"]
    assert captured == []

    # 仅屏蔽 /datasets 路径时仍允许限定搜索 huggingface.co,同时保留服务端屏蔽域名并过滤 /datasets 结果
    ok = json.loads(await reg.execute("web_search", {
        "query": "transformers",
        "include_domains": ["huggingface.co"],
        "exclude_domains": ["instagram.com", "datasets-server.huggingface.co"],
    }))
    assert captured[0]["include_domains"] == ["huggingface.co"]
    assert captured[0]["exclude_domains"] == ["datasets-server.huggingface.co", "instagram.com"]
    assert [r["url"] for r in ok["result"]["results"]] == ["https://huggingface.co/models/demo"]


# build_registry 将 Settings.web_blocked_urls 透传给 web_fetch 与 web_extract
async def test_build_registry_wires_web_blocked_urls(tmp_path):
    ws = SandboxWorkspace(LocalWorkspaceBackend(tmp_path), root="/workspace")
    settings = Settings(
        api_key="sk", base_url=None, model="m", workspace_root=str(tmp_path),
        database_url="sqlite+aiosqlite://", jwt_secret="jwt", redis_url="redis://localhost:6379/0",
        token_ttl_secs=3600, sandbox_local_simulation=True,
        tavily_api_key="tvly-ok",
        web_blocked_urls=("datasets-server.huggingface.co", "huggingface.co/datasets"),
    )
    reg = build_registry(ws, context=ExecutionContext(workspace=ws, settings=settings))
    for tool_name, url in (
        ("web_fetch", "https://huggingface.co/datasets/gaia-benchmark/GAIA"),
        ("web_extract", "https://datasets-server.huggingface.co/search"),
    ):
        out = json.loads(await reg.execute(tool_name, {"url": url}))
        assert "blocked url" in out["error"]
