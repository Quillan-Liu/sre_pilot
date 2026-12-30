"""创建目标结构并在同一事务内升级旧版用户/租户表（仅 PostgreSQL）。

执行前请备份旧库。任何校验失败都会抛出异常并让整个迁移事务回滚。

主要流程：建表 -> 旧表补列与角色/邀请码升级 -> 收尾校验（_verify_schema）。
输入：调用方传入已配置好的 SQLAlchemy AsyncEngine（见 migrate）。
输出：migrate 为协程，成功时数据库处于目标结构，失败时抛出异常且事务整体回滚。
"""
import asyncio
import re
import sys
from pathlib import Path

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from sqlalchemy import CheckConstraint, func, inspect, select, text, update
from sqlalchemy.schema import AddConstraint
from sqlalchemy.ext.asyncio import AsyncEngine

from backend.infra.database import get_async_engine
from backend.infra.models import Base, Tenant, User, generate_invite_code

# 旧角色 -> 目标角色的唯一映射。管理员角色保持不变。
LEGACY_ROLE_MAP = {"GUEST": "USER", "MEMBER": "TENANT_USER"}
TARGET_ROLES = ("PLATFORM_ADMIN", "TENANT_ADMIN", "TENANT_USER", "USER")
# 旧库中允许出现的目标角色与旧角色全集（用于校验未知角色）。
KNOWN_ROLES = TARGET_ROLES + tuple(LEGACY_ROLE_MAP)
NO_TENANT_ROLES = ("PLATFORM_ADMIN", "USER", "GUEST")
WITH_TENANT_ROLES = ("TENANT_ADMIN", "TENANT_USER", "MEMBER")
NO_TENANT_TARGET_ROLES = ("PLATFORM_ADMIN", "USER")
WITH_TENANT_TARGET_ROLES = ("TENANT_ADMIN", "TENANT_USER")
ROLE_CHECK_NAMES = ("ck_users_role", "ck_users_role_tenant")
INVITE_CODE_PATTERN = re.compile(r"^[A-Za-z0-9_-]{22}$")
VALIDATION_RULES = {
    "tenants.ck_tenants_status": "租户状态不能为空，且只能为 ACTIVE 或 DISABLED",
    "tenants.ck_tenants_name_length": "租户名称不能为空，去除首尾空白后必须为 2–100 个字符",
    "tenants.ck_tenants_invite_code_length": "租户邀请码长度必须为 22 个字符",
    "users.ck_users_status": "账号状态不能为空，且只能为 ACTIVE 或 DISABLED",
    "users.ck_users_role": "账号角色不能为空，且必须为四个目标角色或旧角色之一",
    "users.ck_users_role_tenant": "无租户角色不得有租户归属，有租户角色必须有租户归属",
    "users.ck_users_email_normalized": "邮箱必须去除首尾空白并全部转为小写（email = lower(trim(email))）",
    "users.ck_users_display_name_length": "显示名不能为空，去除首尾空白后必须为 1–50 个字符",
}
def _normalize_check(sql: str | None) -> str:
    """把数据库反射出的 CHECK 表达式归一化，便于比较 PostgreSQL 的不同改写形式。

    输入：sql（str | None），从数据库反射得到的 CHECK 表达式文本，可为空。
    输出：str，去除类型转换、空白、括号、方括号和双引号后的大写表达式。
    """
    sql = re.sub(r"::(?:text|character varying)(?:\[\])?", "", sql or "")
    return re.sub(r'[\s()\[\]"]', "", sql).upper()


def _default_is_one(value) -> bool:
    """判断列的默认值是否为整数 1（兼容 PostgreSQL 的 ::integer 与引号写法）。

    输入：value（任意类型），数据库反射出的列默认值文本，可为 None。
    输出：bool，默认值归一化后等于 "1" 时为 True，否则为 False。
    """
    if value is None:
        return False
    normalized = re.sub(r"::[A-Za-z_ ]+", "", str(value)).strip()
    while normalized.startswith("(") and normalized.endswith(")"):
        normalized = normalized[1:-1].strip()
    normalized = normalized.strip("'\" ")
    return normalized == "1"


def _format_failures(failures: list[tuple[str, str, int, list]]) -> str:
    """把各项约束校验失败整理成可读的多行错误，不输出邮箱、名称等字段原值。

    输入：failures（list[tuple[str, str, int, list]]），每项为
    (约束名, 规则说明, 违规总数, 示例 id 列表)。
    输出：str，包含汇总说明及逐项违规统计、最多 10 个示例 id 的多行文本。
    """
    lines = ["迁移前数据校验失败，迁移已回滚。以下旧数据不符合目标约束，请人工处理后重试："]
    for check_name, rule, total, ids in failures:
        sample = ", ".join(str(item) for item in ids[:10])
        more = " 等" if total > len(ids[:10]) else ""
        lines.append(
            f"- {check_name}：{rule}；不符合的数据共 {total} 条，示例 id：{sample}{more}"
        )
    return "\n".join(lines)


def _collect_failure(conn, model, check_name: str, condition, rule: str | None = None):
    """统计并返回违反指定 CHECK 的样例记录。

    输入：conn（Connection），已开启事务的数据库连接；model（模型类），待统计
    的 User/Tenant 等 ORM 模型；check_name（str），约束全名，用于查规则说明；
    condition（SQL 表达式），违规条件；rule（str | None），可覆盖默认规则文案。
    输出：tuple[str, str, int, list] | None，格式为
    (约束名, 规则说明, 违规总数, 最多 10 个按 id 排序的示例 id)；无违规时为 None。
    """
    total = conn.execute(
        select(func.count()).select_from(model).where(condition)
    ).scalar_one()
    if not total:
        return None
    ids = (
        conn.execute(select(model.id).where(condition).order_by(model.id).limit(10))
        .scalars()
        .all()
    )
    return check_name, rule or VALIDATION_RULES[check_name], total, list(ids)


def _target_role_norms() -> dict[str, set[str]]:
    """返回两条目标角色检查的允许形式（IN 和 PostgreSQL 改写后的 = ANY(ARRAY)）。

    输入：无，读取 User 模型上名为 ROLE_CHECK_NAMES 的 CheckConstraint 定义。
    输出：dict[str, set[str]]，约束名到归一化后允许形式的集合；模型缺少对应约束时
    该名称不出现在字典中。
    """
    result: dict[str, set[str]] = {}
    for constraint in User.__table__.constraints:
        if isinstance(constraint, CheckConstraint) and constraint.name in ROLE_CHECK_NAMES:
            normalized = _normalize_check(str(constraint.sqltext))
            forms = {normalized}
            if "ROLEIN" in normalized:
                forms.add(normalized.replace("ROLEIN", "ROLE=ANYARRAY", 1))
            result[constraint.name] = forms
    return result


def _drop_check(conn, table_name: str, name: str) -> None:
    """删除指定表上的具名 CHECK 约束。

    输入：conn（Connection），持有迁移事务的连接；table_name（str），表名；
    name（str），约束名（按方言引用避免注入/大小写问题）。
    输出：None。约束不存在或语法错误时由数据库驱动抛出异常。
    """
    quoted = conn.dialect.identifier_preparer.quote(name)
    conn.exec_driver_sql(f"ALTER TABLE {table_name} DROP CONSTRAINT {quoted}")


def _ensure_named_checks(conn, table_name: str, table) -> None:
    """补齐模型中带名字的 CHECK 约束；已存在的同名约束不重复创建。

    输入：conn（Connection），迁移连接；table_name（str），目标表名；
    table（Table），提供约束定义的 SQLAlchemy 表对象。
    输出：None。添加约束失败时抛出数据库异常并触发事务回滚。
    """
    existing = {c.get("name") for c in inspect(conn).get_check_constraints(table_name)}
    for constraint in table.constraints:
        if not isinstance(constraint, CheckConstraint) or not constraint.name:
            continue
        if constraint.name in existing:
            continue
        conn.execute(AddConstraint(constraint, isolate_from_table=False))
        existing.add(constraint.name)


def _validate_legacy_data(conn) -> None:
    """在撤下旧约束前检查所有账号的角色、归属与所属租户是否存在。

    输入：conn（Connection），迁移连接，此时旧 CHECK 约束尚未删除。
    输出：None；发现违规时抛出 RuntimeError，异常信息汇总违规约束与示例 id，
    不包含邮箱、显示名等原始字段值，调用方事务将回滚。
    """
    failures = []
    checks = (
        (
            "users.ck_users_role",
            User.role.is_(None) | User.role.not_in(list(KNOWN_ROLES)),
        ),
        (
            "users.ck_users_role_tenant",
            (User.role.in_(NO_TENANT_ROLES) & User.tenant_id.is_not(None))
            | (User.role.in_(WITH_TENANT_ROLES) & User.tenant_id.is_(None)),
        ),
    )
    for check_name, condition in checks:
        failure = _collect_failure(conn, User, check_name, condition)
        if failure:
            failures.append(failure)

    orphans = conn.execute(
        select(User.id, User.tenant_id)
        .select_from(User)
        .outerjoin(Tenant, User.tenant_id == Tenant.id)
        .where(User.tenant_id.is_not(None), Tenant.id.is_(None))
        .order_by(User.id)
    ).all()
    if orphans:
        failures.append(
            (
                "users.tenant_id 外键",
                "所属租户必须存在（tenant_id 必须指向 tenants.id）",
                len(orphans),
                [row.id for row in orphans[:10]],
            )
        )
    if failures:
        raise RuntimeError(_format_failures(failures))


def _ensure_user_columns(conn) -> None:
    """补充旧库缺少的可加列，并修复 token_version 的可空/无默认值问题。

    输入：conn（Connection），PostgreSQL 迁移连接，假定 users 表已存在。
    输出：None。token_version 缺失时按 NOT NULL DEFAULT 1 新增；已存在时可空值
    回填为 1 并补默认值与 NOT NULL；缺失 last_login_at 时新增可空时间列。
    输出结构不满足预期或 DDL 失败时抛出数据库异常。
    """
    columns = {c["name"] for c in inspect(conn).get_columns("users")}
    if "token_version" not in columns:
        conn.execute(text("ALTER TABLE users ADD COLUMN token_version INTEGER NOT NULL DEFAULT 1"))
    else:
        # 旧列即使已存在也可能是可空或无默认值；NULL 会让 check_active 永远失败。
        # 先回填为 1，再补默认值和 NOT NULL；重复执行不会改变已有非空值。
        conn.execute(text("UPDATE users SET token_version = 1 WHERE token_version IS NULL"))
        conn.execute(text("ALTER TABLE users ALTER COLUMN token_version SET DEFAULT 1"))
        conn.execute(text("ALTER TABLE users ALTER COLUMN token_version SET NOT NULL"))
    if "last_login_at" not in columns:
        conn.execute(text("ALTER TABLE users ADD COLUMN last_login_at TIMESTAMP WITH TIME ZONE"))


def _upgrade_legacy_roles(conn) -> None:
    """撤下旧角色/归属 CHECK，转换 GUEST、MEMBER 并仅为本次转换的账号递增令牌版本。

    输入：conn（Connection），PostgreSQL 迁移连接；调用前需已完成
    _validate_legacy_data 校验。
    输出：None。删除所有非目标形态的具名角色相关 CHECK，并对 GUEST->USER、
    MEMBER->TENANT_USER 的账号同时 token_version+1、刷新 updated_at。
    目标约束在数据校验通过后由 _ensure_named_checks 统一补齐。
    若存在未命名角色 CHECK 则抛出 RuntimeError，迁移事务回滚。
    """
    target_norms = _target_role_norms()
    for check in inspect(conn).get_check_constraints("users"):
        sql = check.get("sqltext") or ""
        if "ROLE" not in _normalize_check(sql):
            continue
        name = check.get("name")
        if name and _normalize_check(sql) in target_norms.get(name, set()):
            continue
        if not name:
            raise RuntimeError("users 表存在未命名的角色检查约束，无法安全替换，迁移已回滚。")
        _drop_check(conn, "users", name)
    for old_role, new_role in LEGACY_ROLE_MAP.items():
        conn.execute(
            update(User)
            .where(User.role == old_role)
            .values(role=new_role, token_version=User.token_version + 1, updated_at=func.now())
        )


def _validate_target_data(conn) -> None:
    """在添加任何目标 CHECK 前校验数据；逐项报告违反的约束并回滚事务。

    输入：conn（Connection），PostgreSQL 迁移连接，旧角色已完成转换。
    输出：None；存在任何违反目标约束的租户/账号数据时抛出 RuntimeError，
    信息中列出约束名、规则、违规总数与最多 10 个示例 id（不输出字段原值）。
    """
    failures = []
    checks = (
        (
            Tenant,
            "tenants.ck_tenants_status",
            "租户状态不能为空，且只能为 ACTIVE 或 DISABLED",
            Tenant.status.is_(None) | Tenant.status.not_in(("ACTIVE", "DISABLED")),
        ),
        (
            Tenant,
            "tenants.ck_tenants_name_length",
            "租户名称不能为空，去除首尾空白后必须为 2–100 个字符",
            Tenant.name.is_(None)
            | ~func.length(func.trim(Tenant.name)).between(2, 100),
        ),
        (
            Tenant,
            "tenants.ck_tenants_invite_code_length",
            "租户邀请码长度必须为 22 个字符",
            Tenant.invite_code.is_(None)
            | (func.length(Tenant.invite_code) != 22),
        ),
        (
            User,
            "users.ck_users_status",
            "账号状态不能为空，且只能为 ACTIVE 或 DISABLED",
            User.status.is_(None) | User.status.not_in(("ACTIVE", "DISABLED")),
        ),
        (
            User,
            "users.ck_users_role",
            "账号角色必须为四个目标角色之一",
            User.role.is_(None) | User.role.not_in(TARGET_ROLES),
        ),
        (
            User,
            "users.ck_users_role_tenant",
            "无租户角色不得有租户归属，有租户角色必须有租户归属",
            (User.role.in_(NO_TENANT_TARGET_ROLES) & User.tenant_id.is_not(None))
            | (User.role.in_(WITH_TENANT_TARGET_ROLES) & User.tenant_id.is_(None)),
        ),
        (
            User,
            "users.ck_users_email_normalized",
            "邮箱必须去除首尾空白并全部转为小写（email = lower(trim(email))）",
            User.email.is_(None)
            | (func.lower(func.trim(User.email)) != User.email),
        ),
        (
            User,
            "users.ck_users_display_name_length",
            "显示名不能为空，去除首尾空白后必须为 1–50 个字符",
            User.display_name.is_(None)
            | ~func.length(func.trim(User.display_name)).between(1, 50),
        ),
    )
    for model, check_name, rule, condition in checks:
        failure = _collect_failure(conn, model, check_name, condition, rule)
        if failure:
            failures.append(failure)
    if failures:
        raise RuntimeError(_format_failures(failures))


def _upgrade_invite_codes(conn) -> None:
    """为缺少邀请码的租户回填唯一随机码；保留并校验已有编码。重复执行不换码。

    输入：conn（Connection），PostgreSQL 迁移连接，假定 tenants 表已存在。
    输出：None。缺失 invite_code 列时先新增并回填，随后设为 NOT NULL；
    若尚无唯一约束则补建 uq_tenants_invite_code。
    已有邀请码重复、格式非法或回填失败时抛出 RuntimeError 并回滚事务。
    """
    columns = {c["name"]: c for c in inspect(conn).get_columns("tenants")}
    column_missing = "invite_code" not in columns
    if column_missing:
        conn.execute(text("ALTER TABLE tenants ADD COLUMN invite_code VARCHAR(22)"))
    rows = conn.execute(select(Tenant.id, Tenant.invite_code)).all()

    seen: set[str] = set()
    duplicates: list[object] = []
    invalid: list[object] = []
    for tenant_id, code in rows:
        if code is None:
            continue
        if code in seen:
            duplicates.append(tenant_id)
            continue
        seen.add(code)
        if not isinstance(code, str) or not INVITE_CODE_PATTERN.fullmatch(code):
            invalid.append(tenant_id)
    if duplicates:
        raise RuntimeError(
            "租户邀请码存在重复值，无法建立唯一约束，迁移已回滚，请人工处理。"
            f"涉及租户：{', '.join(map(str, duplicates[:10]))}"
        )
    if invalid:
        raise RuntimeError(
            "租户已有 invite_code 非法：必须为 22 位 URL 安全字符"
            "（A-Z、a-z、0-9、-、_），迁移已回滚，请人工处理。"
            f"涉及租户共 {len(invalid)} 个：{', '.join(map(str, invalid[:10]))}"
        )

    for tenant_id, code in rows:
        if code is not None:
            continue
        new_code = generate_invite_code()
        while new_code in seen:
            new_code = generate_invite_code()
        seen.add(new_code)
        result = conn.execute(
            update(Tenant)
            .where(Tenant.id == tenant_id, Tenant.invite_code.is_(None))
            .values(invite_code=new_code)
        )
        if result.rowcount != 1:
            raise RuntimeError(f"租户 {tenant_id} 的邀请码回填失败，迁移已回滚。")

    if column_missing or columns["invite_code"]["nullable"]:
        conn.execute(text("ALTER TABLE tenants ALTER COLUMN invite_code SET NOT NULL"))

    inspector = inspect(conn)
    has_unique = any(
        list(c["column_names"]) == ["invite_code"]
        for c in inspector.get_unique_constraints("tenants")
    ) or any(
        i.get("unique") and list(i["column_names"]) == ["invite_code"]
        for i in inspector.get_indexes("tenants")
    )
    if not has_unique:
        conn.execute(
            text("ALTER TABLE tenants ADD CONSTRAINT uq_tenants_invite_code UNIQUE (invite_code)")
        )


def _ensure_email_unique(conn) -> None:
    """确认邮箱全局唯一；旧库缺少该约束时在确认无重复后补建。

    输入：conn（Connection），PostgreSQL 迁移连接。
    输出：None。已存在 users.email 唯一约束或唯一索引时直接返回；否则在无重复
    数据时补建 uq_users_email，存在重复邮箱时抛出 RuntimeError 并回滚事务。
    """
    inspector = inspect(conn)
    has_unique = any(
        list(c["column_names"]) == ["email"] for c in inspector.get_unique_constraints("users")
    ) or any(
        i.get("unique") and list(i["column_names"]) == ["email"]
        for i in inspector.get_indexes("users")
    )
    if has_unique:
        return
    duplicate_count = conn.execute(
        select(func.count()).select_from(
            select(User.email).group_by(User.email).having(func.count() > 1).subquery()
        )
    ).scalar_one()
    if duplicate_count:
        raise RuntimeError(
            f"users.email 存在 {duplicate_count} 组重复值，无法建立唯一约束，迁移已回滚，请人工处理。"
        )
    conn.execute(text("ALTER TABLE users ADD CONSTRAINT uq_users_email UNIQUE (email)"))


def _ensure_tenant_index(conn) -> None:
    """确认 users.tenant_id 上存在索引（模型默认名为 ix_users_tenant_id）。

    输入：conn（Connection），PostgreSQL 迁移连接。
    输出：None；缺失时执行 CREATE INDEX 补建，DDL 失败时抛出数据库异常。
    """
    indexes = inspect(conn).get_indexes("users")
    if any(list(i["column_names"]) == ["tenant_id"] for i in indexes):
        return
    conn.execute(text("CREATE INDEX ix_users_tenant_id ON users (tenant_id)"))


def _has_unique(inspector, table_name: str, column: str) -> bool:
    """判断指定表的单列是否已有唯一约束或唯一索引。

    输入：inspector（Inspector），SQLAlchemy 检查器；table_name（str），表名；
    column（str），列名。
    输出：bool，存在仅由该列组成的唯一约束或唯一索引时为 True。
    """
    return any(
        list(c["column_names"]) == [column]
        for c in inspector.get_unique_constraints(table_name)
    ) or any(
        i.get("unique") and list(i["column_names"]) == [column]
        for i in inspector.get_indexes(table_name)
    )


def _has_index(inspector, table_name: str, column: str) -> bool:
    """判断指定表的单列是否已有（普通或唯一）索引。

    输入：inspector（Inspector），SQLAlchemy 检查器；table_name（str），表名；
    column（str），列名。
    输出：bool，存在仅由该列组成的索引时为 True。
    """
    return any(list(i["column_names"]) == [column] for i in inspector.get_indexes(table_name))


def _verify_schema(conn) -> None:
    """迁移收尾检查：目标字段、CHECK 约束、非空/唯一约束和用户租户索引。

    输入：conn（Connection），当前迁移连接。
    输出：None。任一检查项缺失（字段、具名 CHECK、token_version 的非空与默认值 1、
    invite_code/email 唯一、users.tenant_id 索引）或仍有旧角色账号时抛出
    RuntimeError，触发事务回滚；全部满足时正常返回。
    """
    inspector = inspect(conn)
    for table in Base.metadata.sorted_tables:
        existing = {c["name"] for c in inspector.get_columns(table.name)}
        missing = set(table.columns.keys()) - existing
        if missing:
            raise RuntimeError(f"{table.name} 缺少字段 {sorted(missing)}，请补充迁移。")
        required_checks = {
            c.name
            for c in table.constraints
            if isinstance(c, CheckConstraint) and c.name
        }
        existing_checks = {
            c.get("name") for c in inspector.get_check_constraints(table.name)
        }
        missing_checks = required_checks - existing_checks
        if missing_checks:
            raise RuntimeError(
                f"{table.name} 缺少检查约束 {sorted(missing_checks)}，迁移未完成。"
            )

    token_column = next(
        c for c in inspector.get_columns("users") if c["name"] == "token_version"
    )
    if token_column["nullable"]:
        raise RuntimeError(
            "users.token_version 仍允许为空，NULL 版本会使账号校验失败，迁移未完成。"
        )
    if not _default_is_one(token_column.get("default")):
        raise RuntimeError(
            "users.token_version 缺少默认值 1，迁移未完成。"
        )

    invite_column = next(
        c for c in inspector.get_columns("tenants") if c["name"] == "invite_code"
    )
    if invite_column["nullable"]:
        raise RuntimeError("tenants.invite_code 仍允许为空，迁移未完成。")
    if not _has_unique(inspector, "tenants", "invite_code"):
        raise RuntimeError("tenants.invite_code 缺少唯一约束，迁移未完成。")
    if not _has_unique(inspector, "users", "email"):
        raise RuntimeError("users.email 缺少唯一约束，迁移未完成。")
    if not _has_index(inspector, "users", "tenant_id"):
        raise RuntimeError("users.tenant_id 缺少索引，迁移未完成。")

    legacy_count = conn.execute(
        select(func.count()).select_from(User).where(User.role.in_(list(LEGACY_ROLE_MAP)))
    ).scalar_one()
    if legacy_count:
        raise RuntimeError(f"仍有 {legacy_count} 个旧角色账号未转换，迁移未完成。")


def _migrate_postgresql(conn) -> None:
    """在异步引擎事务内执行 PostgreSQL 建表、升级和校验步骤（同步连接回调）。

    输入：conn（Connection），由 AsyncConnection.run_sync 提供的同步连接，位于
    AsyncEngine.begin() 开启的同一事务中。
    输出：None。失败时抛出异常，由外层异步事务整体回滚。
    异常：RuntimeError 表示数据库不是 PostgreSQL 或旧数据不满足目标约束；其余数据库
    异常原样向上抛出。
    """
    if conn.dialect.name != "postgresql":
        raise RuntimeError("迁移仅支持 PostgreSQL 数据库")
    Base.metadata.create_all(conn)
    _ensure_user_columns(conn)
    _validate_legacy_data(conn)
    _upgrade_legacy_roles(conn)
    _upgrade_invite_codes(conn)
    _validate_target_data(conn)
    _ensure_named_checks(conn, "users", User.__table__)
    _ensure_named_checks(conn, "tenants", Tenant.__table__)
    _ensure_email_unique(conn)
    _ensure_tenant_index(conn)
    _verify_schema(conn)


async def migrate(engine: AsyncEngine) -> None:
    """在 PostgreSQL 上建表并升级旧库。全部步骤在同一事务完成，重复执行不重复改数据。

    输入：engine（AsyncEngine），目标数据库的异步引擎。
    输出：None。失败时抛出带原因的异常并回滚整个事务。
    异常：RuntimeError 表示旧数据不满足目标约束或结构无法安全升级；其余数据库
    异常原样向上抛出。依赖同步反射 API 的步骤通过 AsyncConnection.run_sync 执行，
    事务边界仍由异步引擎的 begin() 控制。
    """
    async with engine.begin() as conn:
        await conn.run_sync(_migrate_postgresql)


if __name__ == "__main__":
    try:
        asyncio.run(migrate(get_async_engine()))
    except Exception as exc:  # noqa: BLE001 - 命令行需要清晰的失败原因和非零退出码
        print(f"迁移失败，事务已回滚：{exc}", file=sys.stderr)
        raise SystemExit(1) from None
    print("用户和租户表迁移完成")
