"""认证与管理服务的纯结果对象：service 业务出口返回类型，不依赖 FastAPI 或 Pydantic API 模型。

输入：由 service 在事务提交成功后构造。
输出：不可变结果对象，持有领域对象与令牌/分页字段，供 API 层映射为现有响应模型。
"""

from dataclasses import dataclass

from backend.service.domain.user import Member, Tenant, User


@dataclass(frozen=True)
class AuthResult:
    """认证结果：新签发的访问令牌与对应账号的领域对象。"""

    token: str
    user: User


@dataclass(frozen=True)
class TokenResult:
    """令牌结果：仅包含新签发的访问令牌。"""

    token: str


@dataclass(frozen=True)
class TenantPageResult:
    """租户分页结果：本页租户、过滤后总数与分页参数。"""

    items: list[Tenant]
    total: int
    page: int
    page_size: int


@dataclass(frozen=True)
class UserPageResult:
    """平台用户分页结果：本页领域账号、过滤后总数与分页参数。"""

    items: list[User]
    total: int
    page: int
    page_size: int


@dataclass(frozen=True)
class MemberPageResult:
    """租户成员分页结果：本页成员摘要、过滤后总数与分页参数。"""

    items: list[Member]
    total: int
    page: int
    page_size: int
