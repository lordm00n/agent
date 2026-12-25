"""SubAgent DB 存取层测试:事件追加/分页/清理、并发与每轮额度原子校验、忙时同事务领取与静默隔离。"""

import pytest

from server.agent.context import task_result_message
from server.auth.password import hash_password
from server.db import agents as agent_store
from server.db import messages as msg_store
from server.db import sessions as session_store
from server.db import subagent_events as event_store
from server.db import tasks as task_store
from server.db import users as user_store


async def _seed_run(session_factory, *, username="u1"):
    async with session_factory() as s:
        user = await user_store.create_user(s, username, hash_password("password123"))
        agent = await agent_store.create_agent(s, name="bot")
        sess, run = await session_store.create_session_and_run(
            s,
            user_id=user.id,
            agent_id=agent.id,
            title="t",
            prompt="hi",
            initial_messages=[{"role": "user", "content": "hi"}],
            owner_instance_id="inst-1",
        )
        return user, agent, sess, run


# 场景 1:subagent_events 按任务顺序递增 seq、分页读取、同步更新 meta,并在删会话时同事务级联清理
async def test_subagent_events_append_paginate_and_cascade_delete(session_factory):
    user, agent, sess, run = await _seed_run(session_factory)
    async with session_factory() as s:
        task = await task_store.create_subagent_task_locked(
            s,
            task_id="sub-1",
            session_id=sess.id,
            user_id=user.id,
            agent_id=agent.id,
            origin_run_id=run.id,
            tool_call_id="tc-1",
            args={"name": "前端开发", "task": "修 Esc"},
            meta={"subagent_id": "sub-1", "last_action": "已派发", "last_action_seq": 0},
            owner_instance_id="inst-1",
        )

    async with session_factory() as s:
        rows = await event_store.append_events(
            s,
            session_id=sess.id,
            task_id=task.id,
            owner_instance_id="inst-1",
            events=[
                {"kind": event_store.KIND_TEXT, "content": "我先读取文件"},
                {"kind": event_store.KIND_TOOL_START, "tool_call_id": "c1", "tool_name": "read", "args": {"path": "a.py"}},
                {"kind": event_store.KIND_TOOL_END, "tool_call_id": "c1", "content": '{"result":"ok"}'},
            ],
            meta={"subagent_id": "sub-1", "last_action": "读取 a.py", "last_action_seq": 2},
        )
    assert [r.seq for r in rows] == [1, 2, 3]

    # 分页读取与 has_more 判断
    async with session_factory() as s:
        page1, more1 = await event_store.list_events(s, task.id, after_seq=0, limit=2)
        page2, more2 = await event_store.list_events(s, task.id, after_seq=2, limit=2)
        refreshed = await task_store.get_task(s, task.id)
    assert [r.seq for r in page1] == [1, 2] and more1 is True
    assert [r.seq for r in page2] == [3] and more2 is False
    assert refreshed.meta["last_action"] == "读取 a.py"

    # 属主不符或已终局拒绝迟写事件
    async with session_factory() as s:
        with pytest.raises(event_store.TaskInactive):
            await event_store.append_events(
                s,
                session_id=sess.id,
                task_id=task.id,
                owner_instance_id="wrong-inst",
                events=[{"kind": event_store.KIND_TEXT, "content": "late"}],
            )

    # 删会话同步清掉 subagent_events
    async with session_factory() as s:
        await session_store.finish_run(s, run.id, "completed")
        await task_store.finish_task(s, task.id, status="completed", result='{"output":"ok"}')
        assert await session_store.delete_session(s, user.id, sess.id) is True
    async with session_factory() as s:
        leftover, _ = await event_store.list_events(s, task.id, after_seq=0, limit=10)
    assert leftover == []


# 场景 2:跨 Run 并发上限(4)与每父 Run 累计上限(8)在父行锁内强制拦截,重试同 ID 幂等
async def test_subagent_quota_enforced_across_runs_and_per_origin_run(session_factory):
    user, agent, sess, run1 = await _seed_run(session_factory, username="u_quota")
    # 登记 4 个 running 子任务占满会话并发上限
    for i in range(4):
        async with session_factory() as s:
            await task_store.create_subagent_task_locked(
                s,
                task_id=f"sub-r1-{i}",
                session_id=sess.id,
                user_id=user.id,
                agent_id=agent.id,
                origin_run_id=run1.id,
                tool_call_id=f"tc-{i}",
                args={"name": f"A{i}", "task": "t"},
                meta={"subagent_id": f"sub-r1-{i}"},
                owner_instance_id="inst-1",
                max_concurrent=4,
                max_per_run=8,
            )

    # 同 task_id 重试幂等返回,不报错也不重复计数
    async with session_factory() as s:
        same = await task_store.create_subagent_task_locked(
            s,
            task_id="sub-r1-0",
            session_id=sess.id,
            user_id=user.id,
            agent_id=agent.id,
            origin_run_id=run1.id,
            tool_call_id="tc-0",
            args={"name": "A0", "task": "t"},
            meta={"subagent_id": "sub-r1-0"},
            owner_instance_id="inst-1",
        )
    assert same.id == "sub-r1-0"

    # 第 5 个被并发上限拒绝
    async with session_factory() as s:
        with pytest.raises(task_store.SubagentQuotaExceeded, match="4"):
            await task_store.create_subagent_task_locked(
                s,
                task_id="sub-r1-over",
                session_id=sess.id,
                user_id=user.id,
                agent_id=agent.id,
                origin_run_id=run1.id,
                tool_call_id="tc-over",
                args={"name": "over", "task": "t"},
                meta={"subagent_id": "sub-r1-over"},
                owner_instance_id="inst-1",
                max_concurrent=4,
                max_per_run=8,
            )

    # 结束 run1 后开 run2:run1 的 4 个仍在跑,run2 也不能突破跨 Run 并发 4
    async with session_factory() as s:
        await session_store.finish_run(s, run1.id, "completed")
        run2 = await session_store.create_run(
            s, sess, prompt="p2", initial_messages=[{"role": "user", "content": "p2"}], owner_instance_id="inst-1"
        )
    async with session_factory() as s:
        with pytest.raises(task_store.SubagentQuotaExceeded, match="4"):
            await task_store.create_subagent_task_locked(
                s,
                task_id="sub-r2-over",
                session_id=sess.id,
                user_id=user.id,
                agent_id=agent.id,
                origin_run_id=run2.id,
                tool_call_id="tc-r2",
                args={"name": "over2", "task": "t"},
                meta={"subagent_id": "sub-r2-over"},
                owner_instance_id="inst-1",
                max_concurrent=4,
                max_per_run=8,
            )

    # 在 run2 里反复完成并派生 8 次后,第 9 次触发每 Run 累计上限 8
    for i in range(4):
        async with session_factory() as s:
            await task_store.finish_task(s, f"sub-r1-{i}", status="completed", result='{"output":"done"}')
    for i in range(8):
        async with session_factory() as s:
            await task_store.create_subagent_task_locked(
                s,
                task_id=f"sub-r2-{i}",
                session_id=sess.id,
                user_id=user.id,
                agent_id=agent.id,
                origin_run_id=run2.id,
                tool_call_id=f"tc-r2-{i}",
                args={"name": f"B{i}", "task": "t"},
                meta={"subagent_id": f"sub-r2-{i}"},
                owner_instance_id="inst-1",
                max_concurrent=4,
                max_per_run=8,
            )
            await task_store.finish_task(s, f"sub-r2-{i}", status="completed", result='{"output":"ok"}')
    async with session_factory() as s:
        with pytest.raises(task_store.SubagentQuotaExceeded, match="8"):
            await task_store.create_subagent_task_locked(
                s,
                task_id="sub-r2-9th",
                session_id=sess.id,
                user_id=user.id,
                agent_id=agent.id,
                origin_run_id=run2.id,
                tool_call_id="tc-r2-9th",
                args={"name": "B8", "task": "t"},
                meta={"subagent_id": "sub-r2-9th"},
                owner_instance_id="inst-1",
                max_concurrent=4,
                max_per_run=8,
            )


# 场景 3:忙时同事务领取只取 sub_agent 的 completed/failed,不抢 bash 也不吞 cancelled
async def test_deliver_subagent_results_in_tx_only_claims_completed_and_failed(session_factory):
    user, agent, sess, run = await _seed_run(session_factory, username="u_deliver")
    async with session_factory() as s:
        t_ok = await task_store.create_task(
            s, session_id=sess.id, user_id=user.id, agent_id=agent.id,
            origin_run_id=run.id, tool_call_id="c1", tool_name="sub_agent",
            args={"name": "前端", "task": "t"}, meta={"subagent_id": "s1"},
        )
        t_cancel = await task_store.create_task(
            s, session_id=sess.id, user_id=user.id, agent_id=agent.id,
            origin_run_id=run.id, tool_call_id="c2", tool_name="sub_agent",
            args={"name": "依赖", "task": "t"}, meta={"subagent_id": "s2"},
        )
        t_bash = await task_store.create_task(
            s, session_id=sess.id, user_id=user.id, agent_id=agent.id,
            origin_run_id=run.id, tool_call_id="c3", tool_name="bash",
            args={"command": "echo hi"},
        )
        await task_store.finish_task(s, t_ok.id, status="completed", result='{"subagent_id":"s1","output":"ok"}')
        await task_store.finish_task(s, t_cancel.id, status="cancelled", error="cancelled by user")
        await task_store.finish_task(s, t_bash.id, status="completed", result='{"exit_code":0}')

    async with session_factory() as s:
        msgs, claimed = await msg_store.deliver_subagent_results_in_tx(
            s,
            session_id=sess.id,
            run_id=run.id,
            owner_instance_id="inst-1",
            pack_messages=lambda rows: [task_result_message(rows)],
        )
    assert [t.id for t in claimed] == [t_ok.id]
    assert len(msgs) == 1 and msgs[0].subtype == "task_result"

    async with session_factory() as s:
        assert (await task_store.get_task(s, t_ok.id)).notice_delivered is True
        assert (await task_store.get_task(s, t_ok.id)).wakeup_run_id == run.id
        # cancelled 的 sub_agent 与 bash 未被抢走
        assert (await task_store.get_task(s, t_cancel.id)).notice_delivered is False
        assert (await task_store.get_task(s, t_bash.id)).notice_delivered is False
