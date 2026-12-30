"""Run 的共享状态和领域异常。调用方仍从 runner 导入。"""

import asyncio
from contextlib import AsyncExitStack
from dataclasses import dataclass, field


class RunNotFound(Exception):
    """agent/session/run 不存在或不属于该用户 —— 路由统一转 404。"""


class RunBadRequest(Exception):
    """请求参数违反业务约束(如 Local 模式缺 workspace_dir 或未配置在 Agent 上)—— 路由转 400。"""


class RunConflict(Exception):
    """同一 session 已有 running 的 run —— 路由转 409。"""


class RunSetupFailed(Exception):
    """工作区准备或跨实例协调失败,路由转 503。"""


@dataclass
class RunState:
    run_id: str
    session_id: str
    user_id: str
    agent_id: str = ""
    trigger: str = "user"
    prompt: str = ""
    messages: list = field(default_factory=list)  # 与 _execute 的 messages 同一列表引用(run_done 快照用)
    event_seq: int = 0
    buffer: list = field(default_factory=list)  # [(seq, event)],seq 从 1 递增
    condition: asyncio.Condition = field(default_factory=asyncio.Condition)
    task: asyncio.Task | None = None
    finish_task: asyncio.Task | None = None  # 独立终局收尾任务,避免重复 cancel 打断落库与广播
    cancel_task: asyncio.Task | None = None
    writing: bool = False
    shutdown_requested: bool = False  # 优雅停机取消时置 True,终局记 interrupted 而非 cancelled
    finished: bool = False
    final_status: str | None = None
    seqs: list = field(default_factory=list)  # 与 loop 的 messages 平行:真实消息的 DB seq,system/摘要/占位为 None
    boundary_seq: int = 0
    summary: str | None = None
    compaction_created_at: object = None
    registry: object = None  # 本 run 的 registry(绑该 session 沙箱 + catalog 快照)
    workspace_lease: AsyncExitStack | None = None
    agents_md_workspace: object = None  # 本 run 沙箱(AGENTS.md 回写用;None = 不回写)
    agents_md_agent_id: str = ""
    agents_md_base_hash: str = ""  # run 开始同步后的本地基线 hash
    agents_md_remote_hash: str = ""  # run 开始时的 DB 指针(CAS 期望值)
    suppress_idle_wakeup: bool = False  # 删 session 取消时置 True,防终局回调误触唤醒
    model: str = ""
    compaction_profile: object = None
    llm: object = None
    mode: str = "sandbox"
    parent_trace_ctx: object = None  # 入站 W3C 上下文(仅进程内临时传递,不落库)
