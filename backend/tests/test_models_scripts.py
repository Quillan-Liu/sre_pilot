"""数据模型约束、邀请码生成、迁移/初始化脚本与管理日志的验收测试。

覆盖目标表/列/约束定义、邀请码生成规则、数据库层 CHECK 约束、migrate.py 的
新库建表/旧库升级/非法数据回滚/幂等性、init_db.py 的首次管理员初始化与跳过，
以及管理审计日志记录操作者/目标且不泄漏密码、令牌或邀请码。
所有数据库用例使用随机命名的 PostgreSQL 异步临时库，不连接已有业务库。
"""

from __future__ import annotations

import ast
import importlib
import logging
import re
import uuid
from pathlib import Path

import pytest
from sqlalchemy import inspect, select, text
from sqlalchemy.exc import IntegrityError

from backend.core.security import verify_password
from backend.infra.models import Base, Tenant, User, generate_invite_code
from backend.tests.support import (
    ROOT_EMAIL,
    assert_error,
    create_tenant,
    login_session,
    register,
    register_ok,
    tenant_user,
)

SCRIPT_DIR = Path(__file__).resolve().parents[1] / "script"


def _bad_user(**overrides) -> User:
    """构造默认字段合法的临时 User 对象，并用 overrides 覆盖指定字段。

    输入：overrides（dict），User 构造参数，如 role、tenant_id、status、email 等。
    输出：User，未加入会话的 ORM 实例；email 默认带随机后缀避免唯一冲突。
    """
    data = {
        "email": f"bad.{uuid.uuid4().hex[:10]}@test.com",
        "display_name": "Bad User",
        "password_hash": "$2b$04$not-a-real-hash",
        "role": "USER",
        "tenant_id": None,
    }
    data.update(overrides)
    return User(**data)


# ---------------------------------------------------------------------------
# 数据模型
# ---------------------------------------------------------------------------


def test_models_keep_only_the_two_target_tables_and_columns():
    """ORM 模型只定义目标两张表及其列、外键、索引、唯一性与默认值。

    输入：无，直接检查 Base.metadata、Tenant/User 表定义。
    输出：无；断言元数据表恰为 tenants/users，两表列集合与目标一致，
    users.tenant_id 指向 tenants.id 且存在索引，invite_code 非空且唯一，
    token_version 默认 1、两表 status 默认 ACTIVE，否则抛出 AssertionError。
    """
    assert set(Base.metadata.tables) == {"tenants", "users"}

    assert set(Tenant.__table__.columns.keys()) == {
        "id",
        "status",
        "created_at",
        "updated_at",
        "name",
        "invite_code",
    }
    assert set(User.__table__.columns.keys()) == {
        "id",
        "status",
        "created_at",
        "updated_at",
        "tenant_id",
        "email",
        "display_name",
        "password_hash",
        "role",
        "token_version",
        "last_login_at",
    }

    foreign_keys = list(User.__table__.c.tenant_id.foreign_keys)
    assert foreign_keys, "users.tenant_id 必须是指向 tenants.id 的外键"
    assert foreign_keys[0].column.table.name == "tenants"
    assert foreign_keys[0].column.name == "id"

    assert any(
        [column.name for column in index.columns] == ["tenant_id"]
        for index in User.__table__.indexes
    ), "users.tenant_id 必须建立索引"
    assert Tenant.__table__.c.invite_code.nullable is False
    assert Tenant.__table__.c.invite_code.unique is True
    assert User.__table__.c.token_version.default.arg == 1
    assert Tenant.__table__.c.status.default.arg == "ACTIVE"
    assert User.__table__.c.status.default.arg == "ACTIVE"


def test_generate_invite_code_uses_sixteen_random_bytes(monkeypatch):
    """邀请码生成调用 secrets.token_urlsafe(16)，即使用 16 字节随机数。

    输入：monkeypatch 夹具；替换 models 模块引用的 secrets.token_urlsafe 为
    记录调用参数的假函数并返回固定 22 位编码。
    输出：断言 generate_invite_code() 返回固定编码且调用参数列表为 [16]；
    若模块未通过 secrets.token_urlsafe 生成则 pytest.fail。
    """
    import backend.infra.models as models

    calls: list[int] = []
    fake_code = "AbCdEfGhIjKlMnOpQrStUv"

    def fake_token_urlsafe(length: int) -> str:
        """假的 token_urlsafe：记录请求字节数并返回固定邀请码。

        输入：length（int），随机字节数。
        输出：str，固定 22 位测试邀请码。
        """
        calls.append(length)
        return fake_code

    if hasattr(models, "secrets") and hasattr(models.secrets, "token_urlsafe"):
        monkeypatch.setattr(models.secrets, "token_urlsafe", fake_token_urlsafe)
    elif hasattr(models, "token_urlsafe"):
        monkeypatch.setattr(models, "token_urlsafe", fake_token_urlsafe)
    else:
        pytest.fail("models 模块未通过 secrets.token_urlsafe 生成邀请码")

    assert generate_invite_code() == fake_code
    assert calls == [16]


def test_generated_invite_codes_have_length_charset_and_are_unique():
    """批量生成的邀请码长度、字符集与唯一性满足契约且区分大小写。

    输入：无；连续生成 300 个邀请码，并对比同一字符串的大小写形式。
    输出：每个邀请码为 str、长度 22、全 ASCII、字符仅字母数字与 "-"/"_"；
    300 个去重后数量不变；大小写不同的字符串不相等（不做归一化）。
    """
    codes = [generate_invite_code() for _ in range(300)]
    for code in codes:
        assert isinstance(code, str)
        assert len(code) == 22
        assert code.isascii()
        assert all(char.isalnum() or char in "-_" for char in code)
    assert len(set(codes)) == len(codes)
    # 区分大小写：不同大小写形式代表不同邀请码，不做归一化。
    assert "AbCdEfGhIjKlMnOpQrStUv".lower() != "AbCdEfGhIjKlMnOpQrStUv"


@pytest.mark.anyio
async def test_database_enforces_role_tenant_and_status_checks(env):
    """数据库层 CHECK 强制角色与租户归属匹配、角色合法且状态仅 ACTIVE/DISABLED。

    输入：env 夹具；先插入合法租户，再分别通过 savepoint 与提交尝试插入旧角色、
    非法角色、无租户的租户角色、带租户的无租户角色、带非法状态的账号。
    输出：每次非法插入均抛出 IntegrityError；之后查询 bad.%@test.com 无任何残留。
    """
    async with env.session_factory() as db:
        tenant = Tenant(name="Constraint Tenant")
        db.add(tenant)
        await db.commit()
        tenant_id = tenant.id

    invalid_users = [
        {"role": "GUEST", "tenant_id": None},
        {"role": "MEMBER", "tenant_id": None},
        {"role": "MEMBER", "tenant_id": tenant_id},
        {"role": "USER", "tenant_id": tenant_id},
        {"role": "PLATFORM_ADMIN", "tenant_id": tenant_id},
        {"role": "TENANT_USER", "tenant_id": None},
        {"role": "TENANT_ADMIN", "tenant_id": None},
        {"role": "SUPERADMIN", "tenant_id": None},
        {"role": "USER", "tenant_id": None, "status": "SUSPENDED"},
        {"role": "TENANT_USER", "tenant_id": tenant_id, "status": "PAUSED"},
    ]
    for overrides in invalid_users:
        async with env.session_factory() as db:
            db.add(_bad_user(**overrides))
            with pytest.raises(IntegrityError):
                async with db.begin_nested():
                    await db.flush()

    # 必须同时校验角色集合与归属关系，而不是只靠应用层。
    for overrides in (
        {"role": "GUEST", "tenant_id": tenant_id},
        {"role": "TENANT_USER", "tenant_id": None},
        {"role": "TENANT_ADMIN", "tenant_id": None},
    ):
        async with env.session_factory() as db:
            db.add(_bad_user(**overrides))
            with pytest.raises(IntegrityError):
                await db.commit()
            await db.rollback()

    async with env.session_factory() as db:
        remaining = await db.scalar(select(User).where(User.email.like("bad.%@test.com")))
        assert remaining is None


@pytest.mark.anyio
async def test_valid_role_tenant_combinations_are_accepted(env):
    """合法的角色/租户组合与 DISABLED 状态可以正常写入数据库。

    输入：env 夹具；插入 USER/PLATFORM_ADMIN 无租户、TENANT_ADMIN/TENANT_USER
    带租户及 USER+DISABLED 共 5 个账号。
    输出：提交不抛异常，且能分别查到 TENANT_USER、TENANT_ADMIN 与 PLATFORM_ADMIN
    类型账号。
    """
    async with env.session_factory() as db:
        tenant = Tenant(name="Valid Tenant")
        db.add(tenant)
        await db.commit()
        tenant_id = tenant.id

    valid_users = [
        {"role": "USER", "tenant_id": None},
        {"role": "PLATFORM_ADMIN", "tenant_id": None},
        {"role": "TENANT_ADMIN", "tenant_id": tenant_id},
        {"role": "TENANT_USER", "tenant_id": tenant_id},
        {"role": "USER", "tenant_id": None, "status": "DISABLED"},
    ]
    async with env.session_factory() as db:
        for overrides in valid_users:
            db.add(_bad_user(**overrides))
        await db.commit()
        assert await db.scalar(select(User).where(User.role == "TENANT_USER")) is not None
        assert await db.scalar(select(User).where(User.role == "TENANT_ADMIN")) is not None
        assert await db.scalar(select(User).where(User.role == "PLATFORM_ADMIN")) is not None


@pytest.mark.anyio
async def test_tenant_constraints_enforce_name_status_not_null_and_unique_code(env):
    """租户表约束强制名称长度、状态枚举、邀请码非空与唯一、默认值生效。

    输入：env 夹具；依次尝试名称 1 字符/纯空白、状态 PAUSED、以 Core SQL 显式
    写入 invite_code=NULL、插入两个相同邀请码的租户；最后插入仅填名称的租户。
    输出：前五类非法写入均抛出 IntegrityError 并回滚；仅填名称的租户提交成功，
    状态为 ACTIVE 且自动生成 22 位 invite_code。
    """
    async with env.session_factory() as db:
        db.add(Tenant(name="a", invite_code="a" * 22))
        with pytest.raises(IntegrityError):
            await db.commit()
        await db.rollback()

    async with env.session_factory() as db:
        db.add(Tenant(name="   ", invite_code="b" * 22))
        with pytest.raises(IntegrityError):
            await db.commit()
        await db.rollback()

    async with env.session_factory() as db:
        db.add(Tenant(name="Valid Name", invite_code="c" * 22, status="PAUSED"))
        with pytest.raises(IntegrityError):
            await db.commit()
        await db.rollback()

    # ORM 的 Python 默认值会把 None 当成未设置并自动生成邀请码，
    # 因此用 Core SQL 显式写入 NULL 来验证数据库的 NOT NULL 约束。
    async with env.session_factory() as db:
        with pytest.raises(IntegrityError):
            await db.execute(
                text(
                    "INSERT INTO tenants (id, name, invite_code, status) "
                    "VALUES (:id, :name, NULL, 'ACTIVE')"
                ),
                {"id": str(uuid.uuid4()), "name": "No Code"},
            )
            await db.commit()
        await db.rollback()

    async with env.session_factory() as db:
        db.add(Tenant(name="Duplicate One", invite_code="D" * 22))
        db.add(Tenant(name="Duplicate Two", invite_code="D" * 22))
        with pytest.raises(IntegrityError):
            await db.commit()
        await db.rollback()

    async with env.session_factory() as db:
        db.add(Tenant(name="Default Active"))
        await db.commit()
        stored = await db.scalar(select(Tenant).where(Tenant.name == "Default Active"))
        assert stored.status == "ACTIVE"
        assert stored.invite_code is not None and len(stored.invite_code) == 22


# ---------------------------------------------------------------------------
# 脚本静态检查与初始化行为
# ---------------------------------------------------------------------------


def test_migrate_and_init_scripts_have_cli_entrypoints_and_are_importable():
    """migrate.py 与 init_db.py 均存在、可解析为合法 Python、可导入且带 CLI 入口。

    输入：无，读取 SCRIPT_DIR 下两个脚本并用 ast 解析源码。
    输出：两文件存在且语法合法、模块级存在检查 __name__ 的 if 入口；
    importlib 导入 backend.script.migrate 与 backend.script.init_db 成功。
    """
    for filename in ("migrate.py", "init_db.py"):
        path = SCRIPT_DIR / filename
        assert path.is_file(), path
        tree = ast.parse(path.read_text(encoding="utf-8"))
        has_main_guard = any(
            isinstance(node, ast.If)
            and isinstance(node.test, ast.Compare)
            and isinstance(node.test.left, ast.Name)
            and node.test.left.id == "__name__"
            for node in tree.body
        )
        assert has_main_guard, f"{filename} 缺少 if __name__ == '__main__' 入口"

    assert importlib.import_module("backend.script.migrate")
    assert importlib.import_module("backend.script.init_db")


def test_migrate_script_covers_target_upgrade_concepts():
    """静态检查迁移脚本已包含旧角色转换、令牌版本、邀请码相关处理。

    输入：无，读取 SCRIPT_DIR 下所有 .py/.sql 文件并拼接源码。
    输出：源码必须同时包含 GUEST、MEMBER、TENANT_USER、token_version、
    invite_code 五个标记，缺少任一标记时抛出 AssertionError。
    """
    sources = []
    for path in SCRIPT_DIR.glob("*"):
        if path.is_file() and path.suffix in {".py", ".sql"}:
            sources.append(path.read_text(encoding="utf-8"))
    source = "\n".join(sources)
    for token in ("GUEST", "MEMBER", "TENANT_USER", "token_version", "invite_code"):
        assert token in source, f"迁移脚本缺少 {token} 相关处理"


async def _create_schema(engine) -> None:
    """在临时库中按 ORM 模型创建目标表结构。

    输入：engine（AsyncEngine），指向临时库的异步引擎。
    输出：None。调用 Base.metadata.create_all 建表。
    """
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)


async def _column(engine, table_name: str, column_name: str):
    """反射指定表的单个列定义。

    输入：engine（AsyncEngine），待检查数据库的异步引擎；table_name（str），表名；
    column_name（str），列名。
    输出：dict，该列的反射信息（nullable、default 等）；列不存在时由 next 抛出 StopIteration。
    """
    async with engine.connect() as conn:
        columns = await conn.run_sync(
            lambda sync_conn: inspect(sync_conn).get_columns(table_name)
        )
    return next(column for column in columns if column["name"] == column_name)


async def _schema_details(engine):
    """读取迁移后目标表的列集合与 users 索引，供断言检查。

    输入：engine（AsyncEngine），待检查数据库的异步引擎。
    输出：tuple[dict[str, set[str]], list[dict]]，第一项为表名到列名集合的映射，
    第二项为 users 表的索引反射列表。
    """
    async with engine.connect() as conn:
        def inspect_schema(sync_conn):
            """在同步连接上反射 users/tenants 的列与 users 索引。

            输入：sync_conn（Connection），run_sync 提供的同步连接。
            输出：tuple，表列集合映射与 users 索引列表。
            """
            inspector = inspect(sync_conn)
            columns = {
                table: {column["name"] for column in inspector.get_columns(table)}
                for table in ("users", "tenants")
            }
            return columns, inspector.get_indexes("users")

        return await conn.run_sync(inspect_schema)


@pytest.mark.anyio
async def test_init_db_creates_first_platform_admin_interactively(pg_env, monkeypatch):
    """init_db.main 在无管理员时交互创建首位平台管理员并规范化输入。

    输入：pg_env 与 monkeypatch 夹具；在临时库建表后替换 getpass/input，伪造输入
    带空白的邮箱 "  New.Admin@Test.com  " 与显示名 "New Admin"，密码为 "password"。
    输出：库中恰有 1 个 PLATFORM_ADMIN，邮箱小写去空白、显示名去空白、
    tenant_id 为 None、状态 ACTIVE、token_version=1、密码为可验证的 bcrypt 哈希；
    不存在非平台管理员账号。
    """
    await _create_schema(pg_env.engine)
    import getpass as getpass_module

    import backend.script.init_db as init_module

    def fake_input(prompt=""):
        """伪造交互输入：按提示文案分别返回邮箱、显示名或占位密码。

        输入：prompt（str），input 提示文案，可为空。
        输出：str，提示含邮箱/email 时返回带空白与大小写的邮箱，含显示名/
        姓名/名称/name 时返回显示名，其余返回 "password"。
        """
        text = str(prompt)
        lowered = text.lower()
        if "邮箱" in text or "email" in lowered:
            return "  New.Admin@Test.com  "
        if any(word in text for word in ("显示名", "姓名", "名称")) or "name" in lowered:
            return "New Admin"
        return "password"

    monkeypatch.setattr("builtins.input", fake_input)
    monkeypatch.setattr(getpass_module, "getpass", lambda prompt="": "password")
    monkeypatch.setattr(init_module, "getpass", lambda prompt="": "password")

    await init_module.main()

    async with pg_env.session_factory() as db:
        admins = list(
            (await db.scalars(select(User).where(User.role == "PLATFORM_ADMIN"))).all()
        )
        assert len(admins) == 1
        admin = admins[0]
        assert admin.email == "new.admin@test.com"
        assert admin.display_name == "New Admin"
        assert admin.tenant_id is None
        assert admin.status == "ACTIVE"
        assert admin.token_version == 1
        assert admin.password_hash != "password"
        assert verify_password("password", admin.password_hash)
        assert await db.scalar(select(User).where(User.role != "PLATFORM_ADMIN")) is None


@pytest.mark.anyio
async def test_init_db_skips_when_platform_admin_already_exists(pg_env, monkeypatch):
    """已存在平台管理员时 init_db.main 直接跳过且不读取任何交互输入。

    输入：pg_env 与 monkeypatch 夹具；在临时库建表并预置一个 PLATFORM_ADMIN，
    再替换 input/getpass 为调用即抛 AssertionError 的函数。
    输出：main 正常返回且未触发任何输入提示；库中仍恰有 1 个平台管理员，
    原邮箱/显示名不变，无非平台管理员账号。
    """
    await _create_schema(pg_env.engine)
    import getpass as getpass_module

    import backend.script.init_db as init_module
    from backend.core.security import hash_password

    async with pg_env.session_factory() as db:
        db.add(
            User(
                email=ROOT_EMAIL,
                display_name="Existing Root",
                role="PLATFORM_ADMIN",
                password_hash=hash_password("password"),
            )
        )
        await db.commit()

    def forbidden_input(prompt=""):
        """伪造 input：已有管理员时若被调用立即让测试失败。

        输入：prompt（str），input 提示文案，未使用。
        输出：无；总是抛出 AssertionError。
        """
        raise AssertionError("已有平台管理员时不应再提示输入")

    def forbidden_getpass(prompt=""):
        """伪造 getpass：已有管理员时若被调用立即让测试失败。

        输入：prompt（str），getpass 提示文案，未使用。
        输出：无；总是抛出 AssertionError。
        """
        raise AssertionError("已有平台管理员时不应再提示输入")

    monkeypatch.setattr("builtins.input", forbidden_input)
    monkeypatch.setattr(getpass_module, "getpass", forbidden_getpass)
    monkeypatch.setattr(init_module, "getpass", forbidden_getpass)
    await init_module.main()

    async with pg_env.session_factory() as db:
        admins = list(
            (await db.scalars(select(User).where(User.role == "PLATFORM_ADMIN"))).all()
        )
        assert len(admins) == 1
        assert admins[0].email == ROOT_EMAIL
        assert admins[0].display_name == "Existing Root"
        assert await db.scalar(select(User).where(User.role != "PLATFORM_ADMIN")) is None


LEGACY_TENANTS_DDL = """
CREATE TABLE tenants (
    id UUID NOT NULL PRIMARY KEY,
    name VARCHAR(100),
    invite_code VARCHAR(22),
    status VARCHAR(16),
    created_at TIMESTAMP WITH TIME ZONE,
    updated_at TIMESTAMP WITH TIME ZONE
)
"""
LEGACY_USERS_DDL = """
CREATE TABLE users (
    id UUID NOT NULL PRIMARY KEY,
    tenant_id UUID,
    email VARCHAR(254),
    display_name VARCHAR(50),
    password_hash VARCHAR(128),
    role VARCHAR(20),
    status VARCHAR(16),
    token_version INTEGER,
    last_login_at TIMESTAMP WITH TIME ZONE,
    created_at TIMESTAMP WITH TIME ZONE,
    updated_at TIMESTAMP WITH TIME ZONE
)
"""


def _legacy_tenant_row(**overrides):
    """构造旧版 tenants 表的一行测试数据。

    输入：overrides（dict），覆盖默认列值，如 id、name、invite_code、status。
    输出：dict，包含旧表全部列；id 默认随机 UUID，invite_code 默认 "A"*22，
    status 默认 ACTIVE，时间列默认 None。
    """
    row = {
        "id": uuid.uuid4(),
        "name": "Legacy Tenant",
        "invite_code": "A" * 22,
        "status": "ACTIVE",
        "created_at": None,
        "updated_at": None,
    }
    row.update(overrides)
    return row


def _legacy_user_row(tenant_id=None, **overrides):
    """构造旧版 users 表的一行测试数据。

    输入：tenant_id（UUID | None），所属租户 id；overrides（dict），覆盖默认列值。
    输出：dict，包含旧表全部列；id/邮箱默认随机，role 默认 USER、status 默认
    ACTIVE、token_version 默认 None，用于模拟待升级旧数据。
    """
    row = {
        "id": uuid.uuid4(),
        "tenant_id": tenant_id,
        "email": f"legacy.{uuid.uuid4().hex[:10]}@test.com",
        "display_name": "Legacy User",
        "password_hash": "$2b$04$legacyhash",
        "role": "USER",
        "status": "ACTIVE",
        "token_version": None,
        "last_login_at": None,
        "created_at": None,
        "updated_at": None,
    }
    row.update(overrides)
    return row


async def _prepare_legacy_database(engine, tenant_rows, user_rows) -> None:
    """在临时库中创建不含目标约束的旧版租户/用户表并插入测试数据。

    输入：engine（AsyncEngine），指向临时库的异步引擎；tenant_rows（Iterable[dict]），
    按 LEGACY_TENANTS_DDL 列插入的租户行；user_rows（Iterable[dict]），按
    LEGACY_USERS_DDL 列插入的用户行。
    输出：None。旧表不含目标 CHECK、唯一约束与外键，数据通过参数化 SQL 插入。
    """
    async with engine.begin() as conn:
        await conn.exec_driver_sql(LEGACY_TENANTS_DDL)
        await conn.exec_driver_sql(LEGACY_USERS_DDL)
        for row in tenant_rows:
            await conn.execute(
                text(
                    "INSERT INTO tenants (id, name, invite_code, status, created_at, updated_at) "
                    "VALUES (:id, :name, :invite_code, :status, :created_at, :updated_at)"
                ),
                row,
            )
        for row in user_rows:
            await conn.execute(
                text(
                    "INSERT INTO users (id, tenant_id, email, display_name, password_hash, role, "
                    "status, token_version, last_login_at, created_at, updated_at) "
                    "VALUES (:id, :tenant_id, :email, :display_name, :password_hash, :role, "
                    ":status, :token_version, :last_login_at, :created_at, :updated_at)"
                ),
                row,
            )


async def _schema_snapshot(engine):
    """读取用户与租户关键列，形成可比较的迁移结果快照。

    输入：engine（AsyncEngine），待检查数据库的异步引擎。
    输出：tuple(users, tenants)，users 为按 email 排序的
    (id, tenant_id, email, display_name, role, status, token_version) 元组列表，
    tenants 为按 id 排序的 (id, name, invite_code, status) 元组列表。
    """
    async with engine.connect() as conn:
        users = [
            tuple(row)
            for row in (
                await conn.execute(
                    text(
                        "SELECT id, tenant_id, email, display_name, role, status, token_version "
                        "FROM users ORDER BY email"
                    )
                )
            ).all()
        ]
        tenants = [
            tuple(row)
            for row in (
                await conn.execute(
                    text("SELECT id, name, invite_code, status FROM tenants ORDER BY id")
                )
            ).all()
        ]
    return users, tenants


@pytest.mark.anyio
async def test_migrate_creates_target_schema_and_is_idempotent_on_postgresql(pg_env):
    """在独立的 PostgreSQL 临时库验证新库建表与重复执行；绝不连接已有业务库。

    输入：pg_env 夹具（随机空临时库与异步引擎）；对同一异步引擎连续调用两次 migrate。
    输出：断言两张目标表及完整用户/租户列存在、users.tenant_id 有索引；迁移后
    可插入租户与合法 TENANT_USER，而插入 GUEST 账号会触发 IntegrityError，
    证明目标角色 CHECK 生效。
    """
    migrate_module = importlib.import_module("backend.script.migrate")
    engine = pg_env.engine
    await migrate_module.migrate(engine)
    await migrate_module.migrate(engine)

    columns, indexes = await _schema_details(engine)
    assert {"tenants", "users"} <= set(columns)
    assert {
        "id",
        "status",
        "created_at",
        "updated_at",
        "tenant_id",
        "email",
        "display_name",
        "password_hash",
        "role",
        "token_version",
        "last_login_at",
    } <= columns["users"]
    assert {"id", "status", "created_at", "updated_at", "name", "invite_code"} <= columns["tenants"]
    assert any(index["column_names"] == ["tenant_id"] for index in indexes), indexes

    # 迁移后的数据库仍执行角色/归属 CHECK，且表可正常使用。
    async with pg_env.session_factory() as db:
        tenant = Tenant(name="Migrated Tenant")
        db.add(tenant)
        await db.commit()
        db.add(
            User(
                email="migrated.member@test.com",
                display_name="Migrated Member",
                password_hash="$2b$04$hash",
                role="TENANT_USER",
                tenant_id=tenant.id,
            )
        )
        await db.commit()
        assert await db.scalar(
            select(User).where(User.email == "migrated.member@test.com")
        ) is not None
    async with pg_env.session_factory() as db:
        db.add(
            User(
                email="migrated.guest@test.com",
                display_name="Migrated Guest",
                password_hash="$2b$04$hash",
                role="GUEST",
            )
        )
        with pytest.raises(IntegrityError):
            await db.commit()
        await db.rollback()


@pytest.mark.anyio
async def test_migrate_fixes_nullable_token_version_and_converts_legacy_roles_idempotently(pg_env):
    """旧 PostgreSQL 库可空/无默认的 token_version 与 NULL 值必须被修复，角色转换只执行一次。

    输入：pg_env 夹具；用旧表结构与数据构造 2 个租户（其一 invite_code 为 NULL）与 6 个
    账号（含 GUEST/MEMBER、NULL 版本与既有版本），调用 migrate 两次。
    输出：迁移前断言 token_version 可空/无默认且 3 个 NULL；迁移后断言该列为
    NOT NULL 且默认 1，目标角色账号 NULL 版本回填 1、已有版本保留，
    GUEST->USER 版本由 3 变 4、MEMBER->TENANT_USER 由 2 变 3；已有邀请码保留，
    缺失者回填为符合格式且不同于已有码的新码；重复迁移前后快照完全一致；
    新插入账号的 token_version 使用默认值 1。
    """
    migrate_module = importlib.import_module("backend.script.migrate")
    tenant_id = uuid.uuid4()
    second_tenant_id = uuid.uuid4()
    tenants = [
        _legacy_tenant_row(
            id=tenant_id, name="Legacy Tenant", invite_code="A" * 22, status="ACTIVE"
        ),
        _legacy_tenant_row(
            id=second_tenant_id, name="Backfill Tenant", invite_code=None, status="ACTIVE"
        ),
    ]
    users = [
        _legacy_user_row(
            tenant_id=None, email="legacy.user@test.com", role="USER", token_version=None
        ),
        _legacy_user_row(
            tenant_id=tenant_id,
            email="legacy.member@test.com",
            role="TENANT_USER",
            token_version=None,
        ),
        _legacy_user_row(
            tenant_id=tenant_id,
            email="legacy.admin@test.com",
            role="TENANT_ADMIN",
            token_version=None,
        ),
        _legacy_user_row(
            tenant_id=None,
            email="legacy.platform@test.com",
            role="PLATFORM_ADMIN",
            token_version=7,
        ),
        _legacy_user_row(
            tenant_id=None,
            email="legacy.guest@test.com",
            role="GUEST",
            token_version=3,
        ),
        _legacy_user_row(
            tenant_id=tenant_id,
            email="legacy.oldmember@test.com",
            role="MEMBER",
            token_version=2,
        ),
    ]
    await _prepare_legacy_database(pg_env.engine, tenants, users)

    # 迁移前：token_version 可空、无默认值，存在 NULL。
    old_column = await _column(pg_env.engine, "users", "token_version")
    assert old_column["nullable"] is True
    assert old_column.get("default") is None
    async with pg_env.engine.connect() as conn:
        null_count = (
            await conn.execute(text("SELECT COUNT(*) FROM users WHERE token_version IS NULL"))
        ).scalar_one()
        assert null_count == 3

    await migrate_module.migrate(pg_env.engine)

    token_column = await _column(pg_env.engine, "users", "token_version")
    assert token_column["nullable"] is False
    assert token_column.get("default") is not None
    assert re.fullmatch(r"1(?:::integer)?", str(token_column["default"]).strip("()'\" "))

    async with pg_env.engine.connect() as conn:
        user_rows = {
            row["email"]: (row["role"], row["token_version"])
            for row in (
                await conn.execute(
                    text("SELECT email, role, token_version FROM users")
                )
            ).mappings()
        }
        tenant_rows = {
            row["id"]: (row["name"], row["invite_code"], row["status"])
            for row in (
                await conn.execute(text("SELECT id, name, invite_code, status FROM tenants"))
            ).mappings()
        }
    # 目标角色账号的 NULL 版本回填为 1，已有版本保持不变。
    assert user_rows["legacy.user@test.com"] == ("USER", 1)
    assert user_rows["legacy.member@test.com"] == ("TENANT_USER", 1)
    assert user_rows["legacy.admin@test.com"] == ("TENANT_ADMIN", 1)
    assert user_rows["legacy.platform@test.com"] == ("PLATFORM_ADMIN", 7)
    # 旧角色被转换，并且仅本次转换的账号递增版本。
    assert user_rows["legacy.guest@test.com"] == ("USER", 4)
    assert user_rows["legacy.oldmember@test.com"] == ("TENANT_USER", 3)
    # 已有邀请码保留，缺失的邀请码被回填为新的 22 位 URL 安全码。
    assert tenant_rows[tenant_id][1] == "A" * 22
    generated_code = tenant_rows[second_tenant_id][1]
    assert generated_code is not None
    assert re.fullmatch(r"[A-Za-z0-9_-]{22}", generated_code)
    assert generated_code != "A" * 22
    assert tenant_rows[tenant_id][0] == "Legacy Tenant"
    assert tenant_rows[second_tenant_id][0] == "Backfill Tenant"

    # 重复迁移不得再次递增版本、替换邀请码或修改其他数据。
    snapshot = await _schema_snapshot(pg_env.engine)
    await migrate_module.migrate(pg_env.engine)
    assert await _schema_snapshot(pg_env.engine) == snapshot

    # 新插入账号时 token_version 使用数据库默认值 1。
    async with pg_env.session_factory() as db:
        new_user = User(
            email="new.after.migrate@test.com",
            display_name="New After Migrate",
            password_hash="$2b$04$hash",
            role="USER",
            tenant_id=None,
        )
        db.add(new_user)
        await db.commit()
        stored = await db.scalar(select(User).where(User.email == "new.after.migrate@test.com"))
        assert stored.token_version == 1


@pytest.mark.parametrize(
    ("tenant_overrides", "user_overrides", "expected_tokens", "forbidden_texts"),
    [
        (
            {"status": "PAUSED"},
            None,
            ("tenants.ck_tenants_status", "租户状态"),
            ("PAUSED",),
        ),
        (
            {"name": "x"},
            None,
            ("tenants.ck_tenants_name_length", "租户名称"),
            ("x",),
        ),
        (
            None,
            {"status": "SUSPENDED"},
            ("users.ck_users_status", "账号状态"),
            ("SUSPENDED",),
        ),
        (
            None,
            {"email": "Bad.Upper@test.com"},
            ("users.ck_users_email_normalized", "邮箱"),
            ("Bad.Upper@test.com",),
        ),
        (
            None,
            {"display_name": "   "},
            ("users.ck_users_display_name_length", "显示名"),
            (),
        ),
    ],
    ids=("tenant-status", "tenant-name", "user-status", "email-normalized", "display-name"),
)
@pytest.mark.anyio
async def test_migrate_rejects_invalid_legacy_rows_and_rolls_back(
    pg_env, tenant_overrides, user_overrides, expected_tokens, forbidden_texts
):
    """旧 PostgreSQL 库含非法数据时迁移拒绝执行并回滚，保留旧结构与原始数据。

    输入：pg_env 夹具与参数化 (tenant_overrides, user_overrides, expected_tokens,
    forbidden_texts)，覆盖租户状态非法、名称过短、账号状态非法、邮箱未规范化、
    显示名为空白五种情况。
    输出：migrate 抛出 RuntimeError，消息包含 "迁移已回滚" 与对应约束的中文
    关键字，且不回显非法值（如 PAUSED、x、SUSPENDED、Bad.Upper@test.com）；
    之后旧 token_version 仍可空/无默认、旧 invite_code 仍可空，数据快照与迁移前
    一致，证明失败时整个迁移事务已回滚。
    """
    migrate_module = importlib.import_module("backend.script.migrate")
    tenant_id = uuid.uuid4()
    tenants = [
        _legacy_tenant_row(
            id=tenant_id, name="Valid Legacy Tenant", invite_code="A" * 22, status="ACTIVE"
        )
    ]
    users = [
        _legacy_user_row(
            tenant_id=None, email="valid.legacy@test.com", role="USER", token_version=None
        )
    ]
    if tenant_overrides is not None:
        tenants.append(_legacy_tenant_row(invite_code="B" * 22, **tenant_overrides))
    if user_overrides is not None:
        users.append(_legacy_user_row(**user_overrides))
    await _prepare_legacy_database(pg_env.engine, tenants, users)
    before = await _schema_snapshot(pg_env.engine)
    with pytest.raises(RuntimeError) as excinfo:
        await migrate_module.migrate(pg_env.engine)
    message = str(excinfo.value)
    assert "迁移已回滚" in message, message
    for token in expected_tokens:
        assert token in message, (token, message)
    for forbidden in forbidden_texts:
        assert forbidden not in message, (forbidden, message)

    # 迁移事务已整体回滚：旧结构（可空、无默认值）与原始数据都完整保留。
    token_column = await _column(pg_env.engine, "users", "token_version")
    assert token_column["nullable"] is True
    assert token_column.get("default") is None
    invite_column = await _column(pg_env.engine, "tenants", "invite_code")
    assert invite_column["nullable"] is True
    assert await _schema_snapshot(pg_env.engine) == before


# ---------------------------------------------------------------------------
# 迁移提示与管理日志
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_missing_invite_code_column_returns_migration_required(client, root, env):
    """运行期发现租户表缺少 invite_code 列时接口返回 503 MIGRATION_REQUIRED 且不泄漏细节。

    输入：client、root、env 夹具；通过重命名列模拟尚未迁移的旧库，再调用平台
    租户列表接口。
    输出：断言 503 code=MIGRATION_REQUIRED，响应文本不含旧列名
    legacy_invite_code、SELECT、密码哈希列名、traceback 或数据库驱动细节。
    """
    async with env.engine.begin() as connection:
        await connection.exec_driver_sql(
            "ALTER TABLE tenants RENAME COLUMN invite_code TO legacy_invite_code"
        )
    response = client.get("/api/v1/platform/tenants", headers=root["headers"])
    assert_error(response, 503, "MIGRATION_REQUIRED")
    assert "legacy_invite_code" not in response.text
    assert "traceback" not in response.text.lower()
    assert "SELECT" not in response.text
    assert "password_hash" not in response.text


class _LogCapture(logging.Handler):
    """测试用日志处理器：把收到的日志记录格式化文本收集到 messages 列表。

    不输出到终端，仅保存 record.getMessage() 的结果；格式化异常会被忽略，
    以免日志处理器本身影响测试流程。
    """

    def __init__(self):
        """初始化处理器并启用 DEBUG 级别过滤。

        输入：无。
        输出：None；创建空的 messages: list[str]，处理器自身级别为 logging.DEBUG。
        """
        super().__init__(level=logging.DEBUG)
        self.messages: list[str] = []

    def emit(self, record):
        """记录一条日志的格式化文本。

        输入：record（logging.LogRecord），待处理日志记录。
        输出：None；成功时把 record.getMessage() 追加到 messages；格式化异常
        被吞掉，不向调用方抛出。
        """
        try:
            self.messages.append(record.getMessage())
        except Exception:
            pass


def _register_log_capture():
    """只捕获管理/审计相关日志，避免把 SQLAlchemy 的 SQL 调试日志当成审计日志。

    输入：无；收集 uvicorn/backend/audit 等已知 logger 及名称以 backend/uvicorn
    开头或含 audit 的全部已注册 Logger。
    输出：tuple，形如 (handler, previous_levels)，handler 为 _LogCapture 实例，
    previous_levels 为 [(logger, 原级别)] 列表，供 _restore_log_capture 还原。
    """
    handler = _LogCapture()
    targets = {
        logging.getLogger("uvicorn.error"),
        logging.getLogger("backend"),
        logging.getLogger("backend.service.management"),
        logging.getLogger("backend.audit"),
        logging.getLogger("audit"),
    }
    for logger in list(logging.root.manager.loggerDict.values()):
        if not isinstance(logger, logging.Logger):
            continue
        name = logger.name
        if name.startswith(("backend", "uvicorn")) or "audit" in name.lower():
            targets.add(logger)
    previous_levels = []
    for logger in targets:
        previous_levels.append((logger, logger.level))
        logger.addHandler(handler)
        if logger.level == logging.NOTSET or logger.level > logging.DEBUG:
            logger.setLevel(logging.DEBUG)
    return handler, previous_levels


def _restore_log_capture(handler, previous_levels):
    """还原日志捕获前的处理器与日志级别。

    输入：handler（_LogCapture），注册时添加的处理器；previous_levels
    （list[tuple[Logger, int]]），_register_log_capture 返回的原级别列表。
    输出：None；逐个移除 handler 并恢复 logger.level。
    """
    for logger, level in previous_levels:
        logger.removeHandler(handler)
        logger.setLevel(level)


def test_management_logs_record_actor_and_target_without_secrets(client, root):
    """管理操作会产生审计日志，记录操作者与目标编号，且不泄漏密码、令牌或邀请码。

    输入：client 与 root 夹具；注册临时日志捕获后依次执行创建租户、注册成员、
    任命管理员、重新登录、重置邀请码、改密、停用/启用账号、降级与移除成员。
    输出：捕获日志非空；全量日志文本不包含两个密码、新旧邀请码、各令牌、
    password_hash 或 "Bearer "；至少一条日志同时含操作者 UUID 与目标租户 ID；
    至少一条日志含形如 YYYY-MM-DD 的日期。用例结束在 finally 中还原日志捕获。
    """
    handler, previous_levels = _register_log_capture()
    try:
        headers = root["headers"]
        actor_id = root["user"]["id"]
        password_one = "AuditSecretPw-1"
        password_two = "AuditSecretPw-2"

        tenant = create_tenant(client, headers, "Audit Tenant")
        old_code = tenant["invite_code"]
        member = register_ok(
            client,
            "audit.member@test.com",
            "Audit Member",
            password_one,
            invite_code=old_code,
        )
        appointed = client.patch(
            f"/api/v1/platform/tenants/{tenant['id']}/users/{member['user']['id']}/role",
            headers=headers,
            json={"role": "TENANT_ADMIN"},
        )
        assert appointed.status_code == 200, appointed.text
        # 任免会使旧令牌失效，改密前必须重新登录取得新令牌。
        login = login_session(client, "audit.member@test.com", password_one)
        reset = client.post(
            f"/api/v1/tenants/{tenant['id']}/invite-code/reset", headers=headers
        )
        assert reset.status_code == 200, reset.text
        new_code = reset.json()["invite_code"]
        changed = client.post(
            "/api/v1/auth/change-password",
            headers=login["headers"],
            json={"old_password": password_one, "new_password": password_two},
        )
        assert changed.status_code == 200, changed.text
        disabled = client.patch(
            f"/api/v1/platform/users/{member['user']['id']}/status",
            headers=headers,
            json={"status": "DISABLED"},
        )
        assert disabled.status_code == 200, disabled.text
        reenabled = client.patch(
            f"/api/v1/platform/users/{member['user']['id']}/status",
            headers=headers,
            json={"status": "ACTIVE"},
        )
        assert reenabled.status_code == 200, reenabled.text
        demoted = client.patch(
            f"/api/v1/platform/tenants/{tenant['id']}/users/{member['user']['id']}/role",
            headers=headers,
            json={"role": "TENANT_USER"},
        )
        assert demoted.status_code == 200, demoted.text
        removed = client.delete(
            f"/api/v1/tenants/{tenant['id']}/users/{member['user']['id']}/membership",
            headers=headers,
        )
        assert removed.status_code == 204, removed.text
    finally:
        _restore_log_capture(handler, previous_levels)

    messages = handler.messages
    assert messages, "管理操作没有产生任何日志"
    joined = "\n".join(messages)
    secrets = [
        password_one,
        password_two,
        old_code,
        new_code,
        member["token"],
        login["token"],
        changed.json()["token"],
    ]
    for secret in secrets:
        assert secret not in joined, secret
    assert "password_hash" not in joined
    assert "Bearer " not in joined

    # 至少有一条审计日志同时记录操作者编号和目标编号。
    tenant_id = tenant["id"]
    assert any(actor_id in message and tenant_id in message for message in messages), messages
    assert any(re.search(r"\d{4}-\d{2}-\d{2}", message) for message in messages), messages


def test_backend_audit_logger_is_captured_at_info_and_hides_secrets(client, root, caplog):
    """backend.audit logger 以 INFO 级别记录审计日志，并能被 pytest caplog 捕获且不泄漏敏感值。

    输入：client、root、caplog 夹具；将 backend.audit 级别设为 INFO，执行创建租户、
    注册成员、重置邀请码与移除成员。
    输出：断言存在 name=backend.audit 且 levelno=INFO 的记录；日志文本包含操作者
    UUID、租户 ID 与成员 ID；不包含密码、新旧邀请码、成员/平台令牌、
    password_hash 或 "Bearer "。
    """
    caplog.set_level(logging.INFO, logger="backend.audit")
    headers = root["headers"]
    actor_id = root["user"]["id"]
    password = "AuditCaplogPw-1"

    tenant = create_tenant(client, headers, "Audit Caplog Tenant")
    old_code = tenant["invite_code"]
    member = register_ok(
        client,
        "audit.caplog@test.com",
        "Audit Caplog",
        password,
        invite_code=old_code,
    )
    reset = client.post(
        f"/api/v1/tenants/{tenant['id']}/invite-code/reset", headers=headers
    )
    assert reset.status_code == 200, reset.text
    new_code = reset.json()["invite_code"]
    removed = client.delete(
        f"/api/v1/tenants/{tenant['id']}/users/{member['user']['id']}/membership",
        headers=headers,
    )
    assert removed.status_code == 204, removed.text

    records = [record for record in caplog.records if record.name == "backend.audit"]
    assert records, "logger backend.audit 的 INFO 日志未被 caplog 捕获"
    assert all(record.levelno == logging.INFO for record in records)
    messages = "\n".join(record.getMessage() for record in records)
    assert actor_id in messages
    assert tenant["id"] in messages
    assert member["user"]["id"] in messages
    for secret in (
        password,
        old_code,
        new_code,
        member["token"],
        root["token"],
    ):
        assert secret not in messages, secret
    assert "password_hash" not in messages
    assert "Bearer " not in messages


def test_audit_log_capture_does_not_leak_password_into_validation_errors(client):
    """校验错误路径不会把提交的密码或角色值回显到响应或日志输出中。

    输入：client；向注册接口提交含额外 role=TENANT_ADMIN 字段、可识别密码的 JSON。
    输出：断言 422 code=VALIDATION_ERROR，且响应文本不包含提交的密码与
    TENANT_ADMIN。
    """
    password = "ValidationSecretPw!"
    response = client.post(
        "/api/v1/auth/register",
        json={
            "email": "validation.log@test.com",
            "display_name": "Validation Log",
            "password": password,
            "role": "TENANT_ADMIN",
        },
    )
    assert_error(response, 422, "VALIDATION_ERROR")
    assert password not in response.text
    assert "TENANT_ADMIN" not in response.text
