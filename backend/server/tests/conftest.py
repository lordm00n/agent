"""共享 fixtures:内存库 session factory + 临时 config.toml / 假环境变量。"""

import json

import pytest
from fakeredis import FakeAsyncRedis
from sqlalchemy import event
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import Session

from server.db.base import init_db

_OPTIONAL_SECRET_ENVS = (
    "OPEN_SANDBOX_API_KEY", "S3_ACCESS_KEY", "S3_SECRET_KEY", "TAVILY_API_KEY",
    "OPIK_OTLP_ENDPOINT", "OPIK_API_KEY", "OPIK_WORKSPACE",
)


def _toml_key(key: str) -> str:
    return key if key.isidentifier() else json.dumps(key, ensure_ascii=False)


def _toml_val(val) -> str:
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, int):
        return str(val)
    if isinstance(val, str):
        return json.dumps(val, ensure_ascii=False)
    raise TypeError(f"Unsupported TOML test value: {val!r}")


def dump_toml(data: dict, prefix: tuple[str, ...] = ()) -> str:
    """将测试配置 dict 序列化为 TOML(仅覆盖测试用到的 dict/str/int/bool)。"""
    lines = []
    tables = []
    for k, v in data.items():
        if isinstance(v, dict):
            tables.append((k, v))
        elif v is not None:
            lines.append(f"{_toml_key(k)} = {_toml_val(v)}")
    out = []
    if prefix and (lines or not tables):
        out.append(f"[{'.'.join(_toml_key(p) for p in prefix)}]")
        out.extend(lines)
    elif lines:
        out.extend(lines)
    for k, sub in tables:
        chunk = dump_toml(sub, (*prefix, k))
        if chunk:
            out.append(chunk)
    return "\n".join(out) + ("\n" if out and not prefix else "")


def _deep_merge(target: dict, patch: dict) -> None:
    for k, v in patch.items():
        if v is None:
            target.pop(k, None)
        elif isinstance(v, dict) and isinstance(target.get(k), dict):
            _deep_merge(target[k], v)
        else:
            target[k] = v


def _default_test_config() -> dict:
    return {
        "database": {"url": "${DATABASE_URL}"},
        "redis": {"url": "${REDIS_URL}"},
        "auth": {"jwt_secret": "${JWT_SECRET}"},
        "llm": {
            "default_model": "gpt-4o-mini",
            "providers": {"openai": {"api_key": "${OPENAI_API_KEY}"}},
            "models": {"gpt-4o-mini": {"provider": "openai"}},
        },
        # 普通测试显式选择模拟沙箱;验证真实 SDK 和默认值的用例通过 patch_config 单独覆盖。
        "sandbox": {"local_simulation": True},
    }


# create_app 会加载 settings;每个测试使用独立的临时 config.toml 与假环境变量,
# 并禁用 dotenv 加载,避免开发机 backend/.env 或 backend/config.toml 泄漏进测试。
@pytest.fixture(autouse=True)
def _fake_env(monkeypatch, tmp_path):
    cfg_path = tmp_path / "test_config.toml"
    state = _default_test_config()
    cfg_path.write_text(dump_toml(state), encoding="utf-8")

    monkeypatch.setenv("AGENT_CONFIG_PATH", str(cfg_path))
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    monkeypatch.setenv("DATABASE_URL", "sqlite+aiosqlite://")
    monkeypatch.setenv("JWT_SECRET", "test-secret")
    monkeypatch.setenv("REDIS_URL", "redis://localhost:6379/0")
    for key in _OPTIONAL_SECRET_ENVS:
        monkeypatch.delenv(key, raising=False)
    # 默认每个 app 独立,不访问开发机 Redis;多实例用例显式注入同一后端。
    monkeypatch.setattr("server.api.app.redis_from_url", lambda *a, **kw: FakeAsyncRedis())
    monkeypatch.setattr("server.settings.load_dotenv", lambda *a, **kw: False)

    def _patch(updates: dict):
        _deep_merge(state, updates)
        cfg_path.write_text(dump_toml(state), encoding="utf-8")
        return cfg_path

    return _patch


@pytest.fixture
def patch_config(_fake_env):
    """按 dict 局部修改当前测试的 config.toml(值为 None 表示删除该键)。"""
    return _fake_env


# 独立临时 SQLite 库:每个 AsyncSession 持有独立连接,避免 StaticPool 单连接在并发事务下互相 rollback
@pytest.fixture
async def session_factory(tmp_path):
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / 'test.db'}",
        connect_args={"timeout": 30},
    )
    await init_db(engine)

    # SQLite 会忽略 FOR UPDATE;在测试层把带行锁的查询升级为写事务,避免业务代码夹杂 SQLite 兼容分支
    def _sqlite_for_update_lock(state):
        if (
            state.session.get_bind() is engine.sync_engine
            and getattr(state.statement, "_for_update_arg", None) is not None
        ):
            conn = state.session.connection()
            if not conn.connection.driver_connection.in_transaction:
                conn.exec_driver_sql("BEGIN IMMEDIATE")

    event.listen(Session, "do_orm_execute", _sqlite_for_update_lock)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        yield factory
    finally:
        event.remove(Session, "do_orm_execute", _sqlite_for_update_lock)
        await engine.dispose()
