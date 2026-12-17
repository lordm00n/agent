"""将 SQLite 的数据库时钟与应用时钟隔离,并模拟 MySQL 不支持 RETURNING。"""

from datetime import datetime, timedelta

import pytest
from sqlalchemy import event

from server.db import sandboxes, sessions, tasks
from server.db.models import Skill, SkillDraft
from server.skills import library
from server.storage.local import LocalObjectStorage

START = datetime(2040, 1, 2, 3, 4, 5)


@pytest.fixture
def tick(session_factory):
    engine = session_factory.kw["bind"]
    engine.dialect.insert_returning = engine.dialect.update_returning = False
    now = START

    @event.listens_for(engine.sync_engine, "checkout")
    def set_clock(connection, *_):
        connection.create_function("current_timestamp", 0, lambda: now.isoformat(" "))

    def advance():
        nonlocal now
        now += timedelta(seconds=1)
        return now

    return advance


@pytest.mark.parametrize("path", ["finish", "reaper", "shutdown"])
# 正常终局、失联回收和停机清理均用数据库时间,返回的任务脱离会话后可直接序列化。
async def test_terminal_db_time(session_factory, tick, path):
    async with session_factory() as db:
        chat, run = await sessions.create_session_and_run(db, "u", "a", "t", "q", [], owner_instance_id="node")
        task = await tasks.create_task(
            db, session_id=chat.id, user_id="u", agent_id="a", origin_run_id=run.id,
            tool_call_id="c", tool_name="bash", args={}, owner_instance_id="node",
        )
        # 模拟同一会话内已读过 running 行,终局后仍持有原对象的调用方。
        await db.refresh(chat)
        await db.refresh(run)
        expected = tick()
        if path == "finish":
            assert await sessions.finish_run(db, run.id, "completed")
            task = await tasks.finish_task(db, task.id, status="completed")
            assert chat.updated_at == expected
        elif path == "reaper":
            assert await sessions.interrupt_runs_by_ids(db, [run.id]) == 1
            assert await tasks.interrupt_tasks_by_ids(db, [task.id]) == 1
        else:
            assert await sessions.interrupt_instance_runs(db, "node") == 1
            assert await tasks.interrupt_instance_tasks(db, "node") == 1
    assert task.created_at == START and task.finished_at == run.finished_at == expected
    async with session_factory() as db:
        assert (await sessions.get_run(db, run.id)).finished_at == expected
        assert (await tasks.get_task(db, task.id)).finished_at == expected


# 终局更新与新建会话同秒时按 id 排序,更早的会话仍排在最后。
async def test_session_order_at_db_second_precision(session_factory, tick):
    async with session_factory() as db:
        await sessions.create_session_and_run(db, "u", "a", "t", "q", [], session_id="0")
        _, run = await sessions.create_session_and_run(db, "u", "a", "t", "q", [], session_id="b")
        tick()
        await sessions.finish_run(db, run.id, "completed")
        await sessions.create_session_and_run(db, "u", "a", "t", "q", [], session_id="a")
        rows = await sessions.list_sessions(db, "u")
    assert [chat.id for chat, *_ in rows] == ["a", "b", "0"]
    assert rows[0][0].updated_at == rows[1][0].updated_at == rows[1][1].finished_at


# 相同沙箱和清单重复使用仍刷新数据库时间,离开异步会话后时间字段可读。
async def test_sandbox_reuse_db_time(session_factory, tick):
    async with session_factory() as db:
        await sandboxes.upsert_binding(db, "s", "u", "a", "provider", "/host")
        await sandboxes.upsert_skill_state(db, "s", {}, "hash")
        expected = tick()
        binding = await sandboxes.upsert_binding(db, "s", "u", "a", "provider", "/host")
        state = await sandboxes.upsert_skill_state(db, "s", {}, "hash")
    assert binding.created_at == START
    assert binding.last_used_at == binding.updated_at == state.applied_at == expected


# 草稿保存与删除共用数据库时钟,同秒两次修改仍以 revision 区分。
async def test_draft_db_time(session_factory, tmp_path, tick):
    storage = LocalObjectStorage(tmp_path / "obj")
    async with session_factory() as db:
        db.add(Skill(id="s", name="demo"))
        db.add(SkillDraft(id="d", skill_id="s", storage_prefix=storage.full_key("draft"), manifest={"files": []}))
        await db.commit()
        expected = tick()
        saved = await library.save_draft_file(db, storage, "s", "note.md", b"hello", revision=1)
        assert saved.updated_at == expected
        deleted = await library.delete_draft_file(db, storage, "s", "note.md", revision=2)
    assert deleted.created_at == START and deleted.updated_at == expected and deleted.revision == 3
