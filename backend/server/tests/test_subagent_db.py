"""SubAgent DB 存取层测试:隐藏子会话创建/追问登记、追问上限与并发互斥、删父会话级联清理、额度原子校验与忙时同事务领取。"""

import pytest

from server.agent.context import task_result_message
from server.auth.password import hash_password
from server.db import agents as agent_store
from server.db import compactions as comp_store
from server.db import messages as msg_store
from server.db import sessions as session_store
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


# 场景 1:首次派发创建隐藏 trigger=subagent 子会话与首轮 Run/Message,侧栏不可见,删父会话同事务级联清理全部子记录
async def test_subagent_hidden_session_messages_and_cascade_delete(session_factory):
    user, agent, sess, run = await _seed_run(session_factory)
    async with session_factory() as s:
        reg = await task_store.create_subagent_task_locked(
            s,
            task_id="sub-1",
            session_id=sess.id,
            user_id=user.id,
            agent_id=agent.id,
            origin_run_id=run.id,
            tool_call_id="tc-1",
            args={"name": "前端开发", "task": "修 Esc"},
            meta={"last_action": "已派发", "last_action_seq": 0},
            owner_instance_id="inst-1",
        )
    assert reg.task.id == "sub-1"
    assert reg.subagent_id == "sub-1"
    assert reg.turn == 1
    assert reg.name == "前端开发"
    assert reg.task.meta["subagent_id"] == "sub-1"
    assert reg.task.meta["subagent_run_id"] == reg.sub_run_id
    assert reg.task.meta["turn"] == 1

    # 隐藏子会话落库在 sessions/runs/messages 表,但 list_sessions 侧栏列表不返回它
    async with session_factory() as s:
        sub_sess = await session_store.get_owned_session(s, user.id, reg.subagent_id)
        listed = await session_store.list_sessions(s, user.id)
        sub_msgs = await msg_store.list_session_messages(s, reg.subagent_id)
        await comp_store.append_compaction(
            s, reg.subagent_id, boundary_seq=1, summary="s", tokens_before=100, model="gpt-4o-mini"
        )
    assert sub_sess is not None and sub_sess.trigger == "subagent" and sub_sess.parent_session_id == sess.id
    assert [row[0].id for row in listed] == [sess.id]
    assert len(sub_msgs) == 1 and sub_msgs[0].role == "user" and sub_msgs[0].content == "修 Esc"

    # 删父会话同事务清空子 sessions / runs / messages / compactions
    async with session_factory() as s:
        await session_store.finish_run(s, reg.sub_run_id, "completed")
        await task_store.finish_task(s, reg.task.id, status="completed", result='{"output":"ok"}')
        await session_store.finish_run(s, run.id, "completed")
        assert await session_store.delete_session(s, user.id, sess.id) is True

    async with session_factory() as s:
        assert await session_store.get_owned_session(s, user.id, reg.subagent_id) is None
        assert await session_store.list_runs(s, reg.subagent_id) == []
        assert await msg_store.list_session_messages(s, reg.subagent_id) == []
        assert await comp_store.latest_compaction(s, reg.subagent_id) is None


# 场景 2:追问登记 —— 运行中拒绝、四种终局均允许追问、第 5 次追问成功、第 6 次超限拒绝、越权/不存在拒绝
async def test_subagent_followup_states_and_max_5_limit(session_factory):
    user, agent, sess, run = await _seed_run(session_factory, username="u_fu")
    async with session_factory() as s:
        first = await task_store.create_subagent_task_locked(
            s,
            task_id="sub-t1",
            session_id=sess.id,
            user_id=user.id,
            agent_id=agent.id,
            origin_run_id=run.id,
            tool_call_id="tc-1",
            args={"name": "调研助手", "task": "第一轮"},
            meta={"last_action": "已派发", "last_action_seq": 0},
            owner_instance_id="inst-1",
            max_per_run=20,
        )

    # 目标仍在 running 时拒绝追问
    async with session_factory() as s:
        with pytest.raises(task_store.SubagentBusy):
            await task_store.create_subagent_task_locked(
                s,
                task_id="sub-busy",
                session_id=sess.id,
                user_id=user.id,
                agent_id=agent.id,
                origin_run_id=run.id,
                tool_call_id="tc-busy",
                args={"task": "不等完就追问"},
                meta={"last_action": "已派发", "last_action_seq": 0},
                owner_instance_id="inst-1",
                subagent_id=first.subagent_id,
                max_per_run=20,
            )

    # 不存在或指向父会话(非 subagent)的 subagent_id 均被拒绝
    for bad_id in ("nonexistent-id", sess.id):
        async with session_factory() as s:
            with pytest.raises(task_store.SubagentNotFound):
                await task_store.create_subagent_task_locked(
                    s,
                    task_id=f"sub-bad-{bad_id}",
                    session_id=sess.id,
                    user_id=user.id,
                    agent_id=agent.id,
                    origin_run_id=run.id,
                    tool_call_id=f"tc-bad-{bad_id}",
                    args={"task": "追问"},
                    meta={"last_action": "已派发", "last_action_seq": 0},
                    owner_instance_id="inst-1",
                    subagent_id=bad_id,
                    max_per_run=20,
                )

    # 依次覆盖 completed / failed / cancelled / interrupted / completed 5 次追问均成功(共 6 轮)
    prev_run_id = first.sub_run_id
    prev_task_id = first.task.id
    statuses = ["completed", "failed", "cancelled", "interrupted", "completed"]
    for idx, terminal in enumerate(statuses, start=1):
        async with session_factory() as s:
            await session_store.finish_run(s, prev_run_id, terminal)
            await task_store.finish_task(s, prev_task_id, status=terminal)
        async with session_factory() as s:
            fu = await task_store.create_subagent_task_locked(
                s,
                task_id=f"sub-fu-{idx}",
                session_id=sess.id,
                user_id=user.id,
                agent_id=agent.id,
                origin_run_id=run.id,
                tool_call_id=f"tc-fu-{idx}",
                args={"task": f"第 {idx} 次追问"},
                meta={"last_action": "已派发", "last_action_seq": 0},
                owner_instance_id="inst-1",
                subagent_id=first.subagent_id,
                max_per_run=20,
                max_followups=5,
            )
        assert fu.subagent_id == first.subagent_id
        assert fu.turn == idx + 1
        assert fu.name == "调研助手"
        assert fu.task.args["name"] == "调研助手"
        prev_run_id = fu.sub_run_id
        prev_task_id = fu.task.id

    # 结束第 6 轮后尝试第 6 次追问(第 7 轮)触发单 SubAgent 最大追问 5 次上限
    async with session_factory() as s:
        await session_store.finish_run(s, prev_run_id, "completed")
        await task_store.finish_task(s, prev_task_id, status="completed")
    async with session_factory() as s:
        with pytest.raises(task_store.SubagentQuotaExceeded, match="5"):
            await task_store.create_subagent_task_locked(
                s,
                task_id="sub-fu-over",
                session_id=sess.id,
                user_id=user.id,
                agent_id=agent.id,
                origin_run_id=run.id,
                tool_call_id="tc-fu-over",
                args={"task": "第 6 次追问"},
                meta={"last_action": "已派发", "last_action_seq": 0},
                owner_instance_id="inst-1",
                subagent_id=first.subagent_id,
                max_per_run=20,
                max_followups=5,
            )


# 场景 3:跨 Run 并发上限(4)与每父 Run 累计上限(8)在父行锁内强制拦截,重试同 ID 幂等
async def test_subagent_quota_enforced_across_runs_and_per_origin_run(session_factory):
    user, agent, sess, run1 = await _seed_run(session_factory, username="u_quota")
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
                meta={"last_action": "已派发", "last_action_seq": 0},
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
            meta={"last_action": "已派发", "last_action_seq": 0},
            owner_instance_id="inst-1",
        )
    assert same.task.id == "sub-r1-0"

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
                meta={"last_action": "已派发", "last_action_seq": 0},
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
                meta={"last_action": "已派发", "last_action_seq": 0},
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
                meta={"last_action": "已派发", "last_action_seq": 0},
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
                meta={"last_action": "已派发", "last_action_seq": 0},
                owner_instance_id="inst-1",
                max_concurrent=4,
                max_per_run=8,
            )


# 场景 4:忙时同事务领取所有 completed/failed 后台任务(含 sub_agent/bash),不吞 cancelled 也不提前抢 running
async def test_deliver_task_results_in_tx_claims_all_completed_and_failed_tasks(session_factory):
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
        t_running = await task_store.create_task(
            s, session_id=sess.id, user_id=user.id, agent_id=agent.id,
            origin_run_id=run.id, tool_call_id="c4", tool_name="codemode",
            args={"code": "return 1"},
        )
        await task_store.finish_task(s, t_ok.id, status="completed", result='{"subagent_id":"s1","output":"ok"}')
        await task_store.finish_task(s, t_cancel.id, status="cancelled", error="cancelled by user")
        await task_store.finish_task(s, t_bash.id, status="failed", error="exit 1")

    async with session_factory() as s:
        msgs, claimed = await msg_store.deliver_task_results_in_tx(
            s,
            session_id=sess.id,
            run_id=run.id,
            owner_instance_id="inst-1",
            pack_messages=lambda rows: [task_result_message(rows)],
        )
    assert {t.id for t in claimed} == {t_ok.id, t_bash.id}
    assert len(msgs) == 1 and msgs[0].subtype == "task_result"

    async with session_factory() as s:
        assert (await task_store.get_task(s, t_ok.id)).notice_delivered is True
        assert (await task_store.get_task(s, t_ok.id)).wakeup_run_id == run.id
        assert (await task_store.get_task(s, t_bash.id)).notice_delivered is True
        assert (await task_store.get_task(s, t_bash.id)).wakeup_run_id == run.id
        assert (await task_store.get_task(s, t_cancel.id)).notice_delivered is False
        assert (await task_store.get_task(s, t_running.id)).notice_delivered is False


# 场景 5:新建不传 skills/tools 时 sessions.meta 为 NULL;传入(含 [])时写入 sessions.meta(不写 background_tasks.meta),追问不传复用、显式传新值覆盖并沿用
async def test_subagent_tools_and_skills_meta_persistence_and_followup_reuse(session_factory):
    user, agent, sess, run = await _seed_run(session_factory, username="u_scope")

    # 1) 新建不传 tools/skills:子会话 sessions.meta 为 None,任务 meta 也不含 tools/skills
    async with session_factory() as s:
        r_plain = await task_store.create_subagent_task_locked(
            s,
            task_id="sub-plain-1",
            session_id=sess.id,
            user_id=user.id,
            agent_id=agent.id,
            origin_run_id=run.id,
            tool_call_id="tc-p1",
            args={"name": "默认助手", "task": "首轮"},
            meta={"last_action": "已派发", "last_action_seq": 0},
            owner_instance_id="inst-1",
            max_per_run=20,
        )
        plain_sess = await session_store.get_owned_session(s, user.id, r_plain.subagent_id)
    assert plain_sess is not None and plain_sess.meta is None
    assert "tools" not in r_plain.task.meta and "skills" not in r_plain.task.meta
    assert r_plain.tools is None and r_plain.skills is None

    async with session_factory() as s:
        await session_store.finish_run(s, r_plain.sub_run_id, "completed")
        await task_store.finish_task(s, r_plain.task.id, status="completed")
        r_plain_fu = await task_store.create_subagent_task_locked(
            s,
            task_id="sub-plain-2",
            session_id=sess.id,
            user_id=user.id,
            agent_id=agent.id,
            origin_run_id=run.id,
            tool_call_id="tc-p2",
            args={"task": "追问"},
            meta={"last_action": "已派发", "last_action_seq": 0},
            owner_instance_id="inst-1",
            subagent_id=r_plain.subagent_id,
            max_per_run=20,
        )
        plain_sess = await session_store.get_owned_session(s, user.id, r_plain.subagent_id)
    assert plain_sess is not None and plain_sess.meta is None
    assert "tools" not in r_plain_fu.task.meta and "skills" not in r_plain_fu.task.meta
    assert r_plain_fu.tools is None and r_plain_fu.skills is None
    async with session_factory() as s:
        await session_store.finish_run(s, r_plain_fu.sub_run_id, "completed")
        await task_store.finish_task(s, r_plain_fu.task.id, status="completed")

    # 2) 新建传 tools=["read"], skills=[]:写入 sessions.meta(不写 task.meta);追问不传自动复用;追问显式传新值覆盖并更新 sessions.meta
    async with session_factory() as s:
        r1 = await task_store.create_subagent_task_locked(
            s,
            task_id="sub-scoped-1",
            session_id=sess.id,
            user_id=user.id,
            agent_id=agent.id,
            origin_run_id=run.id,
            tool_call_id="tc-s1",
            args={"name": "只读调研", "task": "首轮"},
            meta={"last_action": "已派发", "last_action_seq": 0},
            owner_instance_id="inst-1",
            tools=["read"],
            skills=[],
            max_per_run=20,
        )
        sub_sess = await session_store.get_owned_session(s, user.id, r1.subagent_id)
    assert sub_sess is not None and sub_sess.meta == {"tools": ["read"], "skills": []}
    assert "tools" not in r1.task.meta and "skills" not in r1.task.meta
    assert r1.tools == ("read",) and r1.skills == ()

    # 同 ID 幂等重试返回一致的 tools/skills
    async with session_factory() as s:
        r1_dup = await task_store.create_subagent_task_locked(
            s,
            task_id="sub-scoped-1",
            session_id=sess.id,
            user_id=user.id,
            agent_id=agent.id,
            origin_run_id=run.id,
            tool_call_id="tc-s1",
            args={"name": "只读调研", "task": "首轮"},
            meta={"last_action": "已派发", "last_action_seq": 0},
            owner_instance_id="inst-1",
            tools=["read"],
            skills=[],
            max_per_run=20,
        )
    assert r1_dup.tools == ("read",) and r1_dup.skills == ()

    async with session_factory() as s:
        await session_store.finish_run(s, r1.sub_run_id, "completed")
        await task_store.finish_task(s, r1.task.id, status="completed")
        r2 = await task_store.create_subagent_task_locked(
            s,
            task_id="sub-scoped-2",
            session_id=sess.id,
            user_id=user.id,
            agent_id=agent.id,
            origin_run_id=run.id,
            tool_call_id="tc-s2",
            args={"task": "二轮追问不传参数"},
            meta={"last_action": "已派发", "last_action_seq": 0},
            owner_instance_id="inst-1",
            subagent_id=r1.subagent_id,
            max_per_run=20,
        )
        sub_sess = await session_store.get_owned_session(s, user.id, r1.subagent_id)
    assert sub_sess is not None and sub_sess.meta == {"tools": ["read"], "skills": []}
    assert "tools" not in r2.task.meta and "skills" not in r2.task.meta
    assert r2.tools == ("read",) and r2.skills == ()

    # 三轮仅显式覆盖 skills,tools 继续沿用,并同步写回 sessions.meta
    async with session_factory() as s:
        await session_store.finish_run(s, r2.sub_run_id, "completed")
        await task_store.finish_task(s, r2.task.id, status="completed")
        r3 = await task_store.create_subagent_task_locked(
            s,
            task_id="sub-scoped-3",
            session_id=sess.id,
            user_id=user.id,
            agent_id=agent.id,
            origin_run_id=run.id,
            tool_call_id="tc-s3",
            args={"task": "三轮追加技能"},
            meta={"last_action": "已派发", "last_action_seq": 0},
            owner_instance_id="inst-1",
            subagent_id=r1.subagent_id,
            skills=["pdf"],
            max_per_run=20,
        )
        sub_sess = await session_store.get_owned_session(s, user.id, r1.subagent_id)
    assert sub_sess is not None and sub_sess.meta == {"tools": ["read"], "skills": ["pdf"]}
    assert "tools" not in r3.task.meta and "skills" not in r3.task.meta
    assert r3.tools == ("read",) and r3.skills == ("pdf",)

