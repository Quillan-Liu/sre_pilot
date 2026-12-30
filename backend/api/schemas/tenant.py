"""租户与租户成员相关的响应模型。

依赖 common 的公共类型与分页信封，不依赖用户、认证或请求模块。
- TenantSummary/TenantPublic/PlatformTenant：租户响应，仅 PlatformTenant 暴露 invite_code。
- MemberPublic/MemberPublicPage：租户成员摘要及分页响应，不暴露邮箱、邀请码、密码哈希或令牌版本。
请求模型统一位于 backend.api.schemas.requests。
"""

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict

from backend.api.schemas.common import Page, Status, TenantRole


class InviteCodePublic(BaseModel):
    """邀请码响应。仅包含当前 invite_code，用于读取/重置邀请码接口，不返回租户其他资料。"""

    # 当前有效的邀请码，旧码在重置提交后立即失效。
    invite_code: str


class TenantSummary(BaseModel):
    """租户摘要，用于嵌入用户资料。仅包含编号、名称和状态，不包含邀请码。"""

    # 允许从 Tenant ORM 对象按属性读取并转换。
    model_config = ConfigDict(from_attributes=True)
    # 租户唯一编号。
    id: UUID
    # 租户名称。
    name: str
    # 租户启停状态：ACTIVE 或 DISABLED。
    status: Status


class TenantPublic(TenantSummary):
    """租户公开资料：摘要字段加创建/更新时间，用于租户状态变更和重命名接口，不包含邀请码。"""

    # 租户创建时间。
    created_at: datetime
    # 租户最近更新时间。
    updated_at: datetime


class PlatformTenant(TenantPublic):
    """仅用于平台租户管理页面，禁止嵌入用户资料。

    继承 TenantPublic 并额外返回 invite_code，是租户响应模型中唯一暴露邀请码的模型。
    """

    # 平台租户管理页面可复制的当前邀请码。
    invite_code: str


class MemberPublic(BaseModel):
    """租户成员摘要：编号、显示名、角色和状态，不暴露邮箱、邀请码、密码哈希或令牌版本。"""

    # 允许从 User ORM 对象按属性读取并转换。
    model_config = ConfigDict(from_attributes=True)
    # 成员账号编号。
    id: UUID
    # 成员显示名。
    display_name: str
    # 成员在租户内的角色：TENANT_ADMIN 或 TENANT_USER。
    role: TenantRole
    # 成员账号状态：ACTIVE 或 DISABLED。
    status: Status


class MemberPublicPage(Page[MemberPublic]):
    """成员摘要分页响应：items 为本页成员，total 为过滤后总数，page/page_size 为分页参数。"""


class PlatformTenantPage(Page[PlatformTenant]):
    """平台租户分页响应：items 中的租户记录包含 invite_code，total 为过滤后总数。"""
