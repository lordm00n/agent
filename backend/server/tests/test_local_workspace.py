"""LocalWorkspace 与 Workspace 协议测试:路径解析、外部路径放行、bash cwd、scratch_dir 与 codemode 零残留。"""

import json
import os
import tempfile

import pytest

from server.local.workspace import LocalWorkspace
from server.sandbox.workspace import LocalWorkspaceBackend, SandboxWorkspace
from server.tools.builtin import build_registry


# SandboxWorkspace 暴露 mode="sandbox"、root="/workspace" 与工作区内 scratch_dir
def test_sandbox_workspace_protocol_attrs(tmp_path):
    ws = SandboxWorkspace(LocalWorkspaceBackend(tmp_path), root="/workspace")
    assert ws.mode == "sandbox"
    assert ws.root == "/workspace"
    assert ws.scratch_dir("abc") == ".codemode/abc"


# LocalWorkspace 暴露 mode="local"、规范化 root,相对路径基于 root,绝对路径与 .. 逃逸均放行
def test_local_workspace_resolve_allows_external_paths(tmp_path):
    project = tmp_path / "proj"
    project.mkdir()
    outside = tmp_path / "outside.txt"
    ws = LocalWorkspace(str(project))
    assert ws.mode == "local"
    assert ws.root == os.path.realpath(str(project))
    assert ws.resolve("src/app.py") == os.path.join(ws.root, "src/app.py")
    assert ws.resolve("../outside.txt") == os.path.realpath(str(outside))
    assert ws.resolve(str(outside)) == os.path.normpath(str(outside))
    with pytest.raises(ValueError):
        ws.resolve("")


# LocalWorkspace 文件读写删改:支持项目目录内相对路径及项目外绝对路径,拒绝删除 root 本身
async def test_local_workspace_file_ops_inside_and_outside_root(tmp_path):
    project = tmp_path / "proj"
    project.mkdir()
    outside = tmp_path / "ext" / "note.txt"
    ws = LocalWorkspace(str(project))

    await ws.write_text("sub/a.txt", "hello")
    assert await ws.exists("sub/a.txt")
    assert await ws.read_text("sub/a.txt") == "hello"
    assert await ws.list_files(".") == ["sub/a.txt"]

    await ws.write_text(str(outside), "external")
    assert await ws.exists(str(outside))
    assert await ws.read_text(str(outside)) == "external"

    await ws.move("sub/a.txt", "sub/b.txt")
    assert not await ws.exists("sub/a.txt")
    assert await ws.read_text("sub/b.txt") == "hello"

    await ws.delete_file(str(outside))
    assert not await ws.exists(str(outside))

    with pytest.raises(ValueError):
        await ws.delete_dir(".")
    with pytest.raises(ValueError):
        await ws.delete_dir(ws.root)


# LocalWorkspace bash 在选定项目目录 cwd 执行,且支持读写外部绝对路径与超时终止
async def test_local_workspace_run_uses_project_cwd_and_timeout(tmp_path):
    project = tmp_path / "proj"
    project.mkdir()
    ws = LocalWorkspace(str(project))

    code, out = await ws.run("pwd", 10)
    assert code == 0
    assert os.path.realpath(out.strip()) == ws.root

    code, out = await ws.run("sleep 10", 0.2)
    assert code != 0
    assert "timed out" in out


# LocalWorkspace scratch_dir 落在系统临时目录,不污染项目目录
def test_local_workspace_scratch_dir_in_system_temp(tmp_path):
    project = tmp_path / "proj"
    project.mkdir()
    ws = LocalWorkspace(str(project))
    scratch = ws.scratch_dir("run123")
    assert os.path.isabs(scratch)
    assert os.path.realpath(scratch).startswith(os.path.realpath(tempfile.gettempdir()))
    assert not scratch.startswith(ws.root)


# LocalWorkspace 下执行 codemode:工具正常读写项目与外部路径,项目内无 .codemode 残留,临时目录已清理
async def test_local_workspace_codemode_leaves_no_artifacts(tmp_path):
    project = tmp_path / "proj"
    project.mkdir()
    outside = tmp_path / "ext.txt"
    outside.write_text("from-outside", encoding="utf-8")
    ws = LocalWorkspace(str(project))

    seen_scratch: list[str] = []
    orig_scratch = ws.scratch_dir

    def _track_scratch(name: str) -> str:
        path = orig_scratch(name)
        seen_scratch.append(path)
        return path

    ws.scratch_dir = _track_scratch
    reg = build_registry(ws)
    code = (
        f'ext = await tools.read(path={str(outside)!r})\n'
        'tools_sync.write(path="out.txt", content=ext["content"] + "!")\n'
        'return ext["content"]'
    )
    out = json.loads(await reg.execute("codemode", {"code": code}))["result"]
    assert out["status"] == "completed"
    assert out["return_value"] == "from-outside"
    assert (project / "out.txt").read_text(encoding="utf-8") == "from-outside!"
    assert not (project / ".codemode").exists()
    assert seen_scratch and all(not os.path.exists(p) for p in seen_scratch)


# 工具描述随 workspace.mode 切换:Local 模式注明工作目录与放行外部路径,Sandbox 模式保持 /workspace 围栏文案
def test_tool_descriptions_adapt_to_workspace_mode(tmp_path):
    project = tmp_path / "proj"
    project.mkdir()
    local_schemas = {s["function"]["name"]: s["function"] for s in build_registry(LocalWorkspace(str(project))).schemas()}
    sbx_schemas = {
        s["function"]["name"]: s["function"]
        for s in build_registry(SandboxWorkspace(LocalWorkspaceBackend(tmp_path), root="/workspace")).schemas()
    }
    for name in ("read", "write", "edit", "bash"):
        assert os.path.realpath(str(project)) in local_schemas[name]["description"]
        assert "/workspace" not in local_schemas[name]["description"]
        assert "/workspace" in sbx_schemas[name]["description"]
    assert "local" in local_schemas["codemode"]["description"].lower()
    assert "sandbox" in sbx_schemas["codemode"]["description"].lower()
