"""账号与租户的领域对象：纯业务数据模型，不依赖 SQLAlchemy、FastAPI 或其他框架。

输入：由仓储适配器按数据库行映射构造。
输出：供 service 与 API 响应序列化使用的不可变账号、租户摘要与成员摘要对象。
"""

from dataclasses import dataclass
from datetime import datetime
from uuid import UUID


@dataclass(frozen=True)
class Tenant:
    """租户领域对象：基础字段用于认证与用户资料摘要，管理字段用于平台/租户管理。

    身份仓储只映射编号、名称和启停状态时，邀请码与时间字段保持默认值；管理流程
    的仓储会填充全部字段，供平台租户响应输出邀请码与创建/更新时间。
    """

    id: UUID
    name: str
    status: str
    invite_code: str = ""
    created_at: datetime | None = None
    updated_at: datetime | None = None


@dataclass(frozen=True)
class User:
    """账号领域对象：覆盖认证、权限判断和 /auth/me 所需字段，不含密码哈希。

    tenant 为已在仓储内物化的租户摘要；无租户归属时为 None。对象不持有数据库会话，
    会话关闭后仍可安全读取所有属性。
    """

    id: UUID
    email: str
    display_name: str
    role: str
    status: str
    tenant_id: UUID | None
    tenant: Tenant | None
    token_version: int
    last_login_at: datetime | None
    created_at: datetime


@dataclass(frozen=True)
class UserCredential:
    """认证凭据视图：领域账号加密码哈希，仅供 service 校验密码，不返回 API 或作为响应结果。"""

    user: User
    password_hash: str


@dataclass(frozen=True)
class Member:
    """租户成员摘要：编号、显示名、角色和状态，不包含邮箱、租户关系或其他内部字段。"""

    id: UUID
    display_name: str
    role: str
    status: str
