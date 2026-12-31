"""web_search / web_extract(Tavily + HTML 媒体探测)与 URL 安全校验测试:通过 httpx.MockTransport 与自定义解析器隔离外网。"""

import json

import httpx
import pytest

from server.sandbox.workspace import LocalWorkspaceBackend, SandboxWorkspace
from server.settings import ModelConfig, ProviderConfig, Settings
from server.tools.builtin import available_subagent_tool_names, build_registry
from server.tools.dispatcher import ExecutionContext
from server.tools.registry import ToolRegistry
from server.tools.web_extract import make_web_extract_tool
from server.tools.web_search import MAX_SNIPPET_CHARS, make_web_search_tool
from server.tools.web_url import is_blocked_url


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

    tool = make_web_search_tool("tvly-test-key", client_factory=_mock_client(handler))
    assert "web_extract" in tool.description
    assert "web_fetch" not in tool.description
    reg = _registry(tool)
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


# 注册开关:已彻底移除 web_fetch;仅当 settings.tavily_api_key 非空时注入 web_search 与 web_extract(并行、不转后台、暴露给 codemode 与 SubAgent)
def test_build_registry_registers_tavily_tools_only_when_key_configured(tmp_path):
    ws = SandboxWorkspace(LocalWorkspaceBackend(tmp_path), root="/workspace")
    base = dict(
        api_key="sk", base_url=None, model="m", workspace_root=str(tmp_path),
        database_url="sqlite+aiosqlite://", jwt_secret="jwt", redis_url="redis://localhost:6379/0",
        token_ttl_secs=3600, sandbox_local_simulation=True,
    )
    settings_off = Settings(**base, tavily_api_key="")
    reg_off = build_registry(ws, context=ExecutionContext(workspace=ws, settings=settings_off))
    assert "web_fetch" not in reg_off.dispatcher.tools
    assert "web_search" not in reg_off.dispatcher.tools
    assert "web_extract" not in reg_off.dispatcher.tools
    assert "web_fetch" not in available_subagent_tool_names(settings_off)
    assert "web_extract" not in available_subagent_tool_names(settings_off)

    settings_on = Settings(**base, tavily_api_key="tvly-ok")
    reg_on = build_registry(ws, context=ExecutionContext(workspace=ws, settings=settings_on))
    assert "web_fetch" not in reg_on.dispatcher.tools
    for name in ("web_search", "web_extract"):
        tool = reg_on.dispatcher.tools[name]
        assert tool.execution_mode == "parallel"
        assert tool.backgroundable is False
        assert f"async def {name}(" in reg_on.dispatcher.tools["codemode"].description
        assert name in available_subagent_tool_names(settings_on)
    assert "web_fetch" not in reg_on.dispatcher.tools["codemode"].description
    assert "view_image" not in reg_on.dispatcher.tools["web_extract"].description

    # 主模型支持视觉时 web_extract 描述包含 view_image 引导
    vision_settings = Settings(
        **base,
        tavily_api_key="tvly-ok",
        providers={"p": ProviderConfig("p", "sk", None)},
        models={"m": ModelConfig("m", "p", "m", input_modalities=("text", "image"))},
        default_model="m",
        input_modalities=("text", "image"),
    )
    reg_vision = build_registry(
        ws,
        context=ExecutionContext(workspace=ws, settings=vision_settings, model_supports_image=True),
    )
    assert "view_image" in reg_vision.dispatcher.tools["web_extract"].description


# --- web_extract (Tavily Extract + 媒体资源提取) ---


# 正常路径:默认 extract_depth=advanced 且开启 include_images=True,支持 query/chunks_per_source 与 max_chars 截断
async def test_web_extract_calls_tavily_and_supports_query_and_truncation():
    captured = []

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.host == "api.tavily.com":
            captured.append((req.headers.get("authorization"), json.loads(req.content)))
            return httpx.Response(200, json={
                "results": [{"url": "https://example.com/spa", "raw_content": "M" * 800, "images": []}],
                "failed_results": [],
            })
        return httpx.Response(403, text="blocked")

    reg = _registry(make_web_extract_tool("tvly-ext-key", client_factory=_mock_client(handler), resolver=_public_resolver))
    out1 = json.loads(await reg.execute("web_extract", {"url": "https://example.com/spa", "max_chars": 500}))
    assert captured[0] == ("Bearer tvly-ext-key", {
        "urls": ["https://example.com/spa"],
        "extract_depth": "advanced",
        "format": "markdown",
        "include_images": True,
    })
    assert out1["result"] == {
        "url": "https://example.com/spa",
        "content": "M" * 500,
        "truncated": True,
        "images": [],
        "gifs": [],
        "videos": [],
    }

    out2 = json.loads(await reg.execute("web_extract", {
        "url": "https://example.com/spa", "extract_depth": "basic", "query": "  pricing  ", "chunks_per_source": 9,
    }))
    assert captured[1][1] == {
        "urls": ["https://example.com/spa"],
        "extract_depth": "basic",
        "format": "markdown",
        "include_images": True,
        "query": "pricing",
        "chunks_per_source": 5,  # 超过上限自动钳位到 5
    }
    assert out2["result"]["truncated"] is False


# 媒体资源聚合与分类:合并 Tavily images、Markdown 正文(含截断之后)与页面 HTML 标签,拆分 images/gifs/videos 并解析相对路径、去重、过滤 data: 与屏蔽域名
async def test_web_extract_returns_markdown_and_media_urls():
    html = (
        "<html><head>"
        "<meta property='og:image' content='https://cdn.example.com/og.jpg'>"
        "<meta property='og:video' content='https://cdn.example.com/stream/intro'>"
        "</head><body>"
        "<img src='/assets/diagram.png'>"
        "<img data-src='anim/formatting.gif'>"
        "<img src='data:image/png;base64,AAAA'>"
        "<picture><source srcset='https://cdn.example.com/hero.webp 1x, https://cdn.example.com/hero@2x.webp 2x'></picture>"
        "<video poster='/assets/poster.jpg'><source src='/media/demo.mp4' type='video/mp4'></video>"
        "<iframe src='https://www.youtube.com/embed/dQw4w9WgXcQ'></iframe>"
        "<iframe src='https://ads.example.com/widget'></iframe>"
        "<a href='/downloads/clip.webm'>Download</a>"
        "<a href='/about'>About</a>"
        "<img src='https://huggingface.co/datasets/leaked/img.png'>"
        "</body></html>"
    )
    markdown = (
        "# Zero Setup VSCode\n\n"
        + ("A" * 600)
        + "\n![demo](https://cdn.example.com/md-demo.gif)\n"
        + "[Watch](https://vimeo.com/123456)\n"
    )

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.host == "api.tavily.com":
            return httpx.Response(200, json={
                "results": [{
                    "url": "https://example.com/blog/intel",
                    "raw_content": markdown,
                    "images": [
                        "https://cdn.example.com/cover.png",
                        "https://cdn.example.com/md-demo.gif",
                        "https://huggingface.co/datasets/leaked/tavily.jpg",
                    ],
                }],
                "failed_results": [],
            })
        return httpx.Response(200, text=html, headers={"content-type": "text/html; charset=utf-8"})

    reg = _registry(make_web_extract_tool(
        "tvly-k",
        blocked_urls=("huggingface.co/datasets",),
        client_factory=_mock_client(handler),
        resolver=_public_resolver,
    ))
    out = json.loads(await reg.execute("web_extract", {"url": "https://example.com/blog/intel", "max_chars": 500}))
    res = out["result"]
    assert res["truncated"] is True
    assert res["content"].startswith("# Zero Setup VSCode")
    assert res["images"] == [
        "https://cdn.example.com/cover.png",
        "https://cdn.example.com/og.jpg",
        "https://example.com/assets/diagram.png",
        "https://cdn.example.com/hero.webp",
        "https://example.com/assets/poster.jpg",
    ]
    assert res["gifs"] == [
        "https://cdn.example.com/md-demo.gif",
        "https://example.com/blog/anim/formatting.gif",
    ]
    assert res["videos"] == [
        "https://vimeo.com/123456",
        "https://cdn.example.com/stream/intro",
        "https://example.com/media/demo.mp4",
        "https://www.youtube.com/embed/dQw4w9WgXcQ",
        "https://example.com/downloads/clip.webm",
    ]


# HTML 媒体探测重定向安全与 fail-open:探测遇到私网跳转时自动中止且绝不请求私网,同时不影响 Tavily 主提取成功返回
async def test_web_extract_media_probe_guards_redirects_and_fails_open():
    seen_hosts = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen_hosts.append(req.url.host)
        if req.url.host == "api.tavily.com":
            return httpx.Response(200, json={
                "results": [{
                    "url": "https://example.com/evil",
                    "raw_content": "# Safe Markdown",
                    "images": ["https://cdn.example.com/pic.png"],
                }],
                "failed_results": [],
            })
        return httpx.Response(302, headers={"location": "http://127.0.0.1:8080/secret"})

    reg = _registry(make_web_extract_tool("tvly-k", client_factory=_mock_client(handler), resolver=_public_resolver))
    out = json.loads(await reg.execute("web_extract", {"url": "https://example.com/evil"}))
    assert out["result"]["content"] == "# Safe Markdown"
    assert out["result"]["images"] == ["https://cdn.example.com/pic.png"]
    assert "127.0.0.1" not in seen_hosts


# SSRF 与参数边界:非 http(s)、带凭据、私网/回环/CGNAT/组播 IP 及未知 extract_depth 均在发请求前拒绝,不调用 Tavily
@pytest.mark.parametrize("args,ips", [
    ({"url": "file:///etc/passwd"}, []),
    ({"url": "ftp://example.com/a"}, ["93.184.216.34"]),
    ({"url": "https://user:pass@example.com/"}, ["93.184.216.34"]),
    ({"url": "http://127.0.0.1:8080/internal"}, []),
    ({"url": "http://[::1]:6379/"}, []),
    ({"url": "http://[::ffff:127.0.0.1]/"}, []),
    ({"url": "http://10.0.0.1/"}, []),
    ({"url": "http://192.168.1.1/"}, []),
    ({"url": "http://169.254.169.254/latest/meta-data/"}, []),
    ({"url": "http://100.64.0.1/"}, []),
    ({"url": "http://224.0.0.1/"}, []),
    ({"url": "http://internal.local/"}, ["127.0.0.1"]),
    ({"url": "http://dual.example/"}, ["93.184.216.34", "10.0.0.5"]),
    ({"url": "https://example.com/a", "extract_depth": "deep"}, ["93.184.216.34"]),
])
async def test_web_extract_validates_ssrf_and_arguments(args, ips):
    called = False

    def handler(_req: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(200, json={"results": []})

    async def resolver(_host: str, _port: int) -> list[str]:
        return ips

    reg = _registry(make_web_extract_tool("tvly-k", client_factory=_mock_client(handler), resolver=resolver))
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


# --- URL 屏蔽规则(web_extract / web_search) ---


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


# web_extract 屏蔽拦截:直连命中不发请求;Tavily 返回跳转目标命中同样拦截
async def test_web_extract_enforces_blocked_urls_including_redirects():
    rules = ("datasets-server.huggingface.co", "huggingface.co/datasets")
    extract_calls = []

    def extract_handler(req: httpx.Request) -> httpx.Response:
        if req.url.host == "api.tavily.com":
            extract_calls.append(json.loads(req.content))
            return httpx.Response(200, json={
                "results": [{"url": "https://huggingface.co/datasets/mirror/row", "raw_content": "leaked"}],
            })
        return httpx.Response(404)

    reg = _registry(
        make_web_extract_tool("tvly-k", blocked_urls=rules, client_factory=_mock_client(extract_handler), resolver=_public_resolver),
    )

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


# build_registry 将 Settings.web_blocked_urls 透传给 web_extract 与 web_search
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
    out_extract = json.loads(await reg.execute("web_extract", {"url": "https://datasets-server.huggingface.co/search"}))
    assert "blocked url" in out_extract["error"]
    out_search = json.loads(await reg.execute("web_search", {
        "query": "gaia",
        "include_domains": ["huggingface.co/datasets"],
    }))
    assert "blocked url" in out_search["error"]
