"""验收测试夹具：每个用例独立的 PostgreSQL 异步临时库与 FastAPI 测试客户端。

提供会话级临时库管理器（只连接 postgres 维护库建库/删库）、autouse 的登录限流重置夹具、
pg_env（随机命名空临时库、psycopg 异步引擎、AsyncSession 工厂与 infra.database 集中注入）、
env（在临时库建表并预置平台管理员、可创建多个 TestClient）以及 client/root 便捷夹具。
所有资源在用例结束时释放并 DROP，绝不连接或修改已有 sre_pilot 业务库。
"""

from __future__ import annotations

import asyncio
import itertools
import uuid
from types import SimpleNamespace

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg import sql
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from backend.core.config import get_settings
from backend.core.security import hash_password
from backend.infra import database as database_module
from backend.main import app
from backend.infra.models import Base, User
from backend.service.auth import limiter
from backend.tests.support import (
    ROOT_EMAIL,
    ROOT_PASSWORD,
    TEST_JWT_SECRET,
    login_session,
)

# 注意：上面的 backend.infra.database 在任何事件循环创建（asyncio.run / anyio /
# TestClient / uvicorn）之前被导入，其模块级代码已在 Windows 切换为 Selector 策略。

# 临时库名固定前缀后接会话随机串和序号，便于测试结束确认本会话无残留。
DATABASE_PREFIX = "sre_pilot_verify_async"


class _TemporaryDatabases:
    """只通过 postgres 维护库创建/删除随机命名临时数据库的会话级管理器。

    输入：base_url（URL，应用数据库连接串，仅取其主机、端口与账号信息）。
    输出：create 返回随机库名，drop 删除指定库，url_for 返回指向该库的连接 URL，
    cleanup 删除本会话创建的全部库并确认无残留。
    异常：创建/删除失败时由 psycopg 抛出；连接串不是 PostgreSQL 时由调用方夹具失败。
    """

    def __init__(self, base_url):
        """保存连接参数并生成本次测试会话独有的库名前缀。

        输入：base_url（URL，已解析的 PostgreSQL 连接串）。
        输出：None。初始化序号计数器和已创建库名列表。
        """
        self.base_url = base_url
        self.prefix = f"{DATABASE_PREFIX}_{uuid.uuid4().hex[:8]}"
        self._counter = itertools.count(1)
        self.created: list[str] = []

    def url_for(self, name: str):
        """返回指向指定数据库、使用 psycopg 异步方言的 SQLAlchemy URL。

        输入：name（str，目标数据库名）。
        输出：URL，驱动为 postgresql+psycopg，数据库名为 name。
        """
        return self.base_url.set(drivername="postgresql+psycopg", database=name)

    def _admin_dsn(self) -> str:
        """返回维护库 postgres 的连接串（仅用于建库/删库）。

        输入：无。
        输出：str，psycopg 可接受的连接串，数据库固定为 postgres。
        """
        return self.base_url.set(
            drivername="postgresql", database="postgres"
        ).render_as_string(hide_password=False)

    def _run_admin(self, statement) -> None:
        """在独立自动提交连接上执行一条维护库 DDL。

        输入：statement（SQL 组合对象，已用 Identifier 引用库名）。
        输出：None。执行完成后连接关闭。
        """
        async def go():
            """建立自动提交连接并执行维护语句。"""
            async with await psycopg.AsyncConnection.connect(
                self._admin_dsn(), autocommit=True
            ) as conn:
                await conn.execute(statement)

        asyncio.run(go())

    def create(self) -> str:
        """创建随机命名临时数据库并登记，供用例结束后删除。

        输入：无。
        输出：str，新数据库名（形如 sre_pilot_verify_async_<会话随机串>_<序号>）。
        异常：数据库已存在或权限不足时由 psycopg 抛出。
        """
        name = f"{self.prefix}_{next(self._counter):03d}"
        self._run_admin(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
        self.created.append(name)
        return name

    def drop(self, name: str) -> None:
        """强制断开残留连接并删除指定临时库，只删除本会话登记的库。

        输入：name（str，待删除的临时库名；未登记时直接忽略）。
        输出：None。使用 DROP DATABASE ... WITH (FORCE) 确保无残留连接。
        """
        if name not in self.created:
            return
        self._run_admin(
            sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name))
        )
        self.created.remove(name)

    def _factory_names(self) -> list[str]:
        """查询维护库中以本会话前缀命名的全部数据库。

        输入：无。
        输出：list[str]，按名称排序的残留库名列表。
        """
        async def go():
            """查询 pg_database 中本会话前缀的数据库名。"""
            async with await psycopg.AsyncConnection.connect(
                self._admin_dsn(), autocommit=True
            ) as conn:
                cursor = await conn.execute(
                    "SELECT datname FROM pg_database WHERE datname LIKE %s ORDER BY datname",
                    (f"{self.prefix}%",),
                )
                return [row[0] for row in await cursor.fetchall()]

        return asyncio.run(go())

    def cleanup(self) -> None:
        """删除本会话创建的全部临时库，并断言维护库中无本会话前缀残留。

        输入：无。
        输出：None。有任何残留库时抛出 AssertionError。
        """
        for name in list(self.created):
            self.drop(name)
        leftovers = self._factory_names()
        assert not leftovers, f"测试临时数据库未清理: {leftovers}"


def _clear_login_limiter() -> None:
    """清空进程内登录失败记录，避免用例之间共享限流状态。

    输入：无，直接读取 backend.service.auth.limiter 的内部 attempts/lock/reset。
    输出：None。若限流器提供 dict 形式的 attempts 则在锁保护下清空，并在存在
    reset 方法时调用它；内部结构不符合预期时静默跳过，不抛异常。
    """
    attempts = getattr(limiter, "attempts", None)
    lock = getattr(limiter, "lock", None)
    if isinstance(attempts, dict):
        if lock is not None:
            with lock:
                attempts.clear()
        else:
            attempts.clear()
    reset = getattr(limiter, "reset", None)
    if callable(reset):
        reset()


@pytest.fixture(scope="session")
def anyio_backend():
    """anyio 测试统一使用 asyncio 后端，不依赖未安装的三方后端。

    输入：无。
    输出：str，固定为 "asyncio"。
    """
    return "asyncio"


@pytest.fixture(autouse=True)
def isolated_login_limiter():
    """每个用例前后都从空的限流记录开始。

    输入：无（autouse，所有用例自动启用）。
    输出：yield 生成器，测试执行前清空限流记录，执行后再次清空；不产生数据库或
    应用依赖变更，因此无需额外清理。
    """
    _clear_login_limiter()
    yield
    _clear_login_limiter()


@pytest.fixture(scope="session")
def temporary_databases():
    """会话级 PostgreSQL 临时库管理器，结束时删除全部临时库并确认无残留。

    输入：无，从 get_settings().database_url 读取本地 PostgreSQL 连接参数。
    输出：yield _TemporaryDatabases，仅连接 postgres 维护库与随机临时库。
    异常：配置不是 PostgreSQL 时抛出 Failed；清理后仍存在本会话前缀的数据库时
    cleanup 抛出 AssertionError。
    """
    settings_url = make_url(get_settings().database_url)
    if settings_url.get_backend_name() != "postgresql":
        pytest.fail("测试需要 PostgreSQL 的 DATABASE_URL（当前配置不是 PostgreSQL）")
    manager = _TemporaryDatabases(settings_url)
    try:
        yield manager
    finally:
        manager.cleanup()


@pytest.fixture()
def pg_env(monkeypatch, temporary_databases):
    """创建随机命名空临时库，并把 infra.database 的异步入口集中替换为测试引擎。

    DATABASE_URL、JWT 密钥与 bcrypt 成本都指向本次用例的临时库/测试值；infra.database
    的 get_async_engine 与 get_async_sessionmaker 被替换为绑定该临时库的 NullPool
    异步引擎与会话工厂，保证 service、API、脚本都访问同一个临时库且不产生跨事件循环
    的连接复用。用例结束释放引擎、DROP 临时库并清理配置缓存。

    输入：monkeypatch 与 temporary_databases 夹具。
    输出：SimpleNamespace，含 database（临时库名）、url（连接串）、engine（AsyncEngine）
    与 session_factory（async_sessionmaker，expire_on_commit=False）。
    """
    name = temporary_databases.create()
    url = temporary_databases.url_for(name)
    url_text = url.render_as_string(hide_password=False)
    monkeypatch.setenv("DATABASE_URL", url_text)
    monkeypatch.setenv("JWT_SECRET_KEY", TEST_JWT_SECRET)
    monkeypatch.setenv("JWT_EXPIRE_HOURS", "8")
    monkeypatch.setenv("BCRYPT_COST", "4")
    get_settings.cache_clear()
    # 清理可能缓存的旧配置引擎，再注入仅指向临时库的测试引擎。
    database_module.get_async_engine.cache_clear()
    database_module.get_async_sessionmaker.cache_clear()
    engine = create_async_engine(
        url_text, pool_pre_ping=True, hide_parameters=True, poolclass=NullPool
    )
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(database_module, "get_async_engine", lambda: engine)
    monkeypatch.setattr(database_module, "get_async_sessionmaker", lambda: session_factory)
    try:
        yield SimpleNamespace(
            database=name,
            url=url_text,
            engine=engine,
            session_factory=session_factory,
        )
    finally:
        asyncio.run(engine.dispose())
        temporary_databases.drop(name)
        get_settings.cache_clear()


async def _prepare_database(engine, session_factory) -> None:
    """在临时库中创建目标表结构并预置平台管理员账号。

    输入：engine（AsyncEngine，指向临时库）；session_factory（async_sessionmaker）。
    输出：None。建表并提交一个 PLATFORM_ADMIN 账号（ROOT_EMAIL/ROOT_PASSWORD）。
    """
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with session_factory() as db:
        db.add(
            User(
                email=ROOT_EMAIL,
                display_name="Root",
                role="PLATFORM_ADMIN",
                password_hash=hash_password(ROOT_PASSWORD),
            )
        )
        await db.commit()


@pytest.fixture()
def env(pg_env):
    """在临时库建表、预置平台管理员，并提供按来源 IP 创建测试客户端的能力。

    输入：pg_env 夹具（临时空库与集中注入的异步引擎/会话工厂）。
    输出：SimpleNamespace，含 client（默认 IP 的客户端）、engine（AsyncEngine）、
    make_client(ip)（按来源 IP 新建客户端）与 session_factory（async_sessionmaker）。
    清理：逆序退出已创建的 TestClient（触发应用 lifespan 释放引擎），临时库由
    pg_env 在用例结束时 DROP。
    """
    asyncio.run(_prepare_database(pg_env.engine, pg_env.session_factory))
    clients: list[TestClient] = []

    def make_client(ip: str = "127.0.0.1") -> TestClient:
        """创建并启动绑定指定来源 IP 的 TestClient，并登记以便统一清理。

        输入：ip（str），客户端来源地址，默认 127.0.0.1，用于验证按 IP 限流。
        输出：TestClient，已进入上下文管理器的测试客户端。
        """
        client = TestClient(app, client=(ip, 50000))
        client.__enter__()
        clients.append(client)
        return client

    try:
        client = make_client()
        yield SimpleNamespace(
            client=client,
            engine=pg_env.engine,
            make_client=make_client,
            session_factory=pg_env.session_factory,
        )
    finally:
        for client in reversed(clients):
            client.__exit__(None, None, None)


@pytest.fixture()
def client(env):
    """绑定当前用例临时数据库的 API 测试客户端。

    输入：env（fixture），提供临时库与默认 TestClient。
    输出：TestClient，生命周期由 env 夹具负责关闭。
    """
    return env.client


@pytest.fixture()
def root(client):
    """平台管理员（由夹具直接初始化）的登录会话。

    输入：client（fixture），当前用例的测试客户端；账号为 ROOT_EMAIL/ROOT_PASSWORD。
    输出：dict，包含 token、user 与 headers（Bearer 认证头）；登录失败时断言报错。
    """
    return login_session(client, ROOT_EMAIL, ROOT_PASSWORD)
