---
title: 后端开发必须遵守多实例隔离、并发写保护与幂等约束
area: backend
severity: must
last_updated: 2026-12-20
---

## Rule

### 1. 禁止假设单进程内存态
1. 进程内字典与锁（`RunManager._runs`、`BackgroundTaskManager._live`、`SandboxManager._handles` 等）只能保存**本机执行句柄或有界缓存**,禁止当作全集群真相。
2. 跨实例事件流、取消指令与长临界区互斥必须走共享 Redis:Run 事件写 Redis Stream（带 TTL,支持 `after_seq` 重放）,会话通知与属主取消走 Redis Pub/Sub,长准备/删会话互斥走可续期租约（`agent/run_lease.py`）,且写库前须复验租约与属主。
3. **禁止因本机查不到句柄就直接把 DB `running` 行翻成终局**:取消与删会话必须按 `owner_instance_id` 通知属主并等待 DB 真实终局（含失联回收后恢复在线的属主停机确认）;超时或 Redis 不可用时必须 fail-closed 返回可重试的 503,绝不静默伪造终局或继续删库。
4. 启动与停机必须按 `instance_id` 隔离:禁止启动时全表清扫 `running` 记录;失联实例由 `InstanceLiveness`（心跳 + Redis NX 锁 Reaper）异步回收,优雅停机只清理本 `instance_id` 的任务且每步设有限超时。

### 2. 数据库并发写、锁顺序与幂等
1. **统一先锁父行再写子表**:
   - 会话写操作（建 run、追加消息、终局更新、删会话）必须通过 `db/session_lock.py`（`session_write` / `locked_session`）先锁 `sessions` 主键行,再以当前读（`FOR UPDATE`）复核 `running` 状态、拒绝已终局 run 的迟写、分配 `Run.seq` / `Message.seq` 与标记任务投递。
   - Skill / Agent 聚合写必须先锁父行（`skills` / `agents`）再写版本、草稿或侧表（`agent_skills` / `agent_local_dirs`）,避免并发撞唯一键或侧表与主表错位。
2. **终局与编辑必须走原子 CAS,禁止先查后覆写**:
   - 状态终局（如 `finish_run`、`finish_task`）必须用条件 `UPDATE ... WHERE id = :id AND status = 'running'` 并检查 `rowcount == 1`（第一终局者胜）,锁冲突仅对可重放操作做有界重试。
   - 读-改-写编辑路径必须带版本/指纹校验（`SkillDraft` 通过 `version_id_col = revision` 做 ORM CAS,Agent 编辑/删除校验 `expected_revision`）,未命中返回 409 并保留用户本地修改以便刷新合并。
3. **启动幂等且禁止运行时改表**:
   - 代码中**禁止**执行 `ALTER TABLE` 变更存量表结构（`init_db` 仅允许 `create_all` 创建不存在的表,MySQL 下须在同一连接持库级 `GET_LOCK` 串行执行;存量迁移一律走发布前手工 DDL）。
   - 启动 seed（如 `seed_default`）必须幂等,只容忍目标主键的并发重复写入错误,禁止吞掉其他 `IntegrityError`。

### 3. 对象存储、沙箱与 Local 边界
1. **共享对象只追加、不原地覆盖、不在线删旧**:草稿保存/删除与 `AGENTS.md` 更新必须上传不可变新对象或独立快照前缀并验证落稳,再通过 DB CAS 切换指针;切换或删除记录后**禁止**在线物理删除旧对象（防并发读者 404）,旧对象按离线延迟 GC 回收（见 `docs/skill-agent-storage.md`）。
2. **多实例禁止静默回退本机**:`MULTI_INSTANCE=true` 时必须校验 `OPEN_SANDBOX_DOMAIN` 与预挂载共享 `SANDBOX_HOST_ROOT`,默认禁用 Local 模式;所有本地目录与 Local 会话入口（含路由、Agent 配置、续聊、后台唤醒）必须一致校验 `local_mode_enabled`。
3. **客户端缓存有界且保护在用租期**:`SandboxManager._handles` 必须按上限/空闲时长淘汰,运行中 run 与后台工具通过借用计数防止句柄被提前关闭;淘汰与停机只 `close()` 本机客户端,不 `kill()` 远端沙箱。

### 4. 统一数据库时钟与连接池生命周期
1. **落库业务时间统一用 DB 时钟**:`finished_at`、`updated_at`、`last_used_at`、`applied_at` 等持久化时间必须使用 `func.now()`（或复用同事务 DB 时间）,禁止混用应用本地 `datetime.now()`;SQL 表达式写入会使已加载列过期,脱离异步会话前须按需 `refresh`。
2. **长连接与等待不占 DB 连接**:鉴权与归属校验后,必须在进入 SSE 推流或等待跨实例取消前释放 DB 连接;所有 SSE 响应必须带 `Cache-Control: no-cache, no-store, no-transform` 与 `X-Accel-Buffering: no`。
3. **MySQL 连接池与探针有界**:MySQL engine 必须启用有界连接池（`pool_pre_ping`、`pool_recycle`、`pool_size`、`max_overflow`）,`/readyz` 检查 DB/Redis 必须限时且不得把驱动异常或连接串暴露给调用方（运维细节见 `backend/DEPLOYMENT.md`、`docs/arch/sandbox-multi-instance.md`）。

## Context

- 本项目已支持多实例水平扩展,登录态、事件流、取消、会话互斥、实例心跳与僵尸回收均建立在共享 MySQL、Redis、对象存储和共享沙箱卷之上。
- 在单机开发/单测里很容易写出“先 `SELECT` 再 `UPDATE`”“只看内存字典”“用 `datetime.now()`”“改完指针顺手删 S3”“SSE 路由拿着 `Depends(get_session)` 不放”的代码——单实例全绿,一上多实例就会出现误杀健康任务、双 `running`、序号主键冲突、并发编辑静默丢更新、跨实例 SSE 假报错、旧对象 404 或连接池打满。
- 业务代码面向真实 MySQL + Redis 编写,测试环境差异留在 `tests/`（参见 [general-no-test-coupling](general-no-test-coupling.md)）。

## Examples

好的写法（统一父行锁 + 当前读 + 条件 CAS + DB 时钟,见 `db/sessions.py`）:

```python
async with session_write(session, session_id):
    res = await session.execute(
        update(Run)
        .where(Run.id == run_id, Run.status == "running")
        .values(status=status, error=error, finished_at=func.now())
    )
    if res.rowcount != 1:
        return False
```

好的写法（不可变快照 + ORM `version_id_col` CAS,不删旧对象,见 `skills/library.py`）:

```python
prefix = await _put_snapshot(storage, skill_id, files)
draft.storage_prefix = prefix
try:
    async with committing(session):
        await _snapshot(session, draft)  # flush 自动带 WHERE id=? AND revision=?
except StaleDataError as e:
    raise RevisionConflict(_DRAFT_CONFLICT) from e
```

坏的写法（单进程假设 + 非原子读写 + 本地时钟 + 在线删旧对象）:

```python
# 禁止 1:本机内存没找到就直接翻 DB,会与另一实例正在跑的协程冲突
if run_id not in self._runs:
    await store.finish_run(s, run_id, "cancelled")

# 禁止 2:先查再改 + 应用本地时钟,并发双赢且跨节点时钟漂移
run = await s.get(Run, run_id)
if run.status == "running":
    run.status = "completed"
    run.finished_at = datetime.now()

# 禁止 3:切完指针立刻物理删除旧 S3 对象,可能把另一实例正在读的版本删成 404
await store.update_agent(s, agent_id, agents_md_hash=new_hash)
await storage.delete(old_key)
```
