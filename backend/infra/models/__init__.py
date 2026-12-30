"""ORM 模型定义：租户（Tenant）与账号（User）表结构、约束及共享审计字段。

输入：无（导入模块时注册模型和事件监听器，不连接数据库）。
输出：供业务层使用的声明式模型类，以及邀请码生成函数和构造租户时补码的事件监听器。

数据库 CHECK 约束兜底状态、角色、角色与租户归属的互斥关系、邮箱规范化和名称/邀请码长度：
无租户归属的账号只能是 PLATFORM_ADMIN 或 USER，租户角色必须带租户归属。
"""

import secrets
from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, String, event, func
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class Base(DeclarativeBase):
    """SQLAlchemy 声明式模型基类，统一持有 metadata 和映射注册表。"""


class Record:
    """所有业务表共享的审计字段混入类，本类不单独建表。

    字段：UUID 主键 id（默认由 ORM 生成 uuid4）；启停状态 status（默认 ACTIVE）；
    由数据库当前时间填充的创建时间 created_at 和更新时间 updated_at（更新时刷新）。
    """

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    # 启停状态；取值范围由各表的 CHECK 约束限制为 ACTIVE/DISABLED。
    status: Mapped[str] = mapped_column(String(16), default="ACTIVE", server_default="ACTIVE")
    # 由数据库 NOW() 填充；updated_at 在行更新时刷新。
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


def generate_invite_code() -> str:
    """为一个租户生成可重复用于加入该租户的随机邀请码。

    输入：无。每次生成时从系统安全随机源取 16 字节。
    输出：str，22 个 URL 安全字符，不包含填充符。

    创建租户、回填缺失值或显式重置时调用，使用邀请码不会触发换码。
    数据库唯一约束负责阻止重复值落库。
    """
    return secrets.token_urlsafe(16)


class Tenant(Record, Base):
    """租户。仅保存名称、启停状态和当前邀请码，不保存管理员账号。

    约束：status 仅 ACTIVE/DISABLED；trim 后名称长度 2–100；invite_code 长度固定 22 且全局唯一。
    邀请码可被多个账号重复使用，使用邀请码不会消耗或更换它。
    """

    __tablename__ = "tenants"
    __table_args__ = (
        CheckConstraint("status IN ('ACTIVE', 'DISABLED')", name="ck_tenants_status"),
        CheckConstraint(
            "length(trim(name)) BETWEEN 2 AND 100", name="ck_tenants_name_length"
        ),
        # 生成器保证 22 位且只含 URL 安全字符；数据库负责兜底长度和唯一性。
        CheckConstraint("length(invite_code) = 22", name="ck_tenants_invite_code_length"),
    )
    name: Mapped[str] = mapped_column(String(100))
    invite_code: Mapped[str] = mapped_column(String(22), nullable=False, unique=True)


@event.listens_for(Tenant, "init")
def _fill_invite_code(target, args, kwargs):
    """构造租户时若未提供 invite_code 则自动生成；显式传入 None 则交由数据库非空约束拒绝。

    ORM 的列默认值会把显式 None 也替换为默认值，因此不使用 mapped_column(default=...)，
    而在实例初始化事件中只为完全未提交该字段的租户补码。

    输入：
        target（Tenant，正在初始化的实例）。
        args（tuple，事件传入的位置参数，本函数不使用）。
        kwargs（dict，事件传入的构造关键字参数，仅用于判断是否显式传入 invite_code）。
    输出：None，无返回值。
    抛出：不主动抛出；显式传入 invite_code=None 时保持 None，落库时由 NOT NULL 约束拒绝。
    """
    if "invite_code" not in kwargs:
        target.invite_code = generate_invite_code()


class User(Record, Base):
    """账号。角色与租户归属必须同时满足两条 CHECK，四角色之外的值不能落库。

    约束：
    - status 仅 ACTIVE/DISABLED；role 仅 PLATFORM_ADMIN/TENANT_ADMIN/TENANT_USER/USER。
    - tenant_id 为空当且仅当 role 为 PLATFORM_ADMIN 或 USER。
    - email 全局唯一且必须等于 lower(trim(email))（由服务层 normalize_email 规范化后写入）。
    - trim 后 display_name 长度 1–50。

    token_version 用于让旧 JWT 失效：改密、加入/退出租户、角色或归属变化、停用账号时递增；
    登录与鉴权会把令牌中的版本和当前值比较。last_login_at 为最近一次成功登录时间，可为空。
    """

    __tablename__ = "users"
    __table_args__ = (
        CheckConstraint("status IN ('ACTIVE', 'DISABLED')", name="ck_users_status"),
        CheckConstraint(
            "role IN ('PLATFORM_ADMIN', 'TENANT_ADMIN', 'TENANT_USER', 'USER')",
            name="ck_users_role",
        ),
        CheckConstraint(
            "(role IN ('PLATFORM_ADMIN', 'USER')) = (tenant_id IS NULL)",
            name="ck_users_role_tenant",
        ),
        CheckConstraint("email = lower(trim(email))", name="ck_users_email_normalized"),
        CheckConstraint(
            "length(trim(display_name)) BETWEEN 1 AND 50", name="ck_users_display_name_length"
        ),
    )
    # 租户归属与角色互斥由 ck_users_role_tenant 保证：平台管理员和普通用户必须为空。
    tenant_id: Mapped[UUID | None] = mapped_column(ForeignKey("tenants.id"), index=True)
    tenant: Mapped[Tenant | None] = relationship()
    email: Mapped[str] = mapped_column(String(254), unique=True)
    display_name: Mapped[str] = mapped_column(String(50))
    password_hash: Mapped[str] = mapped_column(String(128))
    role: Mapped[str] = mapped_column(String(20))
    # 令牌版本；递增后此前签发的 JWT 因版本不符而失效。
    token_version: Mapped[int] = mapped_column(default=1, server_default="1")
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
