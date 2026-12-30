"""用户公开资料相关的响应模型。

依赖 common 的公共约束与分页信封，以及 tenant 的 TenantSummary；不依赖认证或查询模块。
UserPublic 只声明可公开返回的字段，避免 password_hash、token_version 等内部字段泄露。
"""

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict

from backend.api.schemas.common import Page, Role, Status
from backend.api.schemas.tenant import TenantSummary


class UserPublic(BaseModel):
    """公开的用户资料：编号、邮箱、显示名、角色、状态、租户摘要、最近登录时间和创建时间。

    不包含 password_hash、token_version 等内部字段；tenant 为 None 表示账号没有租户归属。
    """

    # 允许从 User ORM 对象按属性读取并转换。
    model_config = ConfigDict(from_attributes=True)
    # 用户唯一编号。
    id: UUID
    # 登录邮箱（已规范化存储）。
    email: str
    # 用户显示名。
    display_name: str
    # 平台或租户角色：PLATFORM_ADMIN、TENANT_ADMIN、TENANT_USER 或 USER。
    role: Role
    # 账号状态：ACTIVE 或 DISABLED。
    status: Status
    # 租户摘要；无租户归属时为 None。
    tenant: TenantSummary | None
    # 最近一次成功登录时间；从未登录时为 None。
    last_login_at: datetime | None
    # 账号创建时间。
    created_at: datetime


class UserPublicPage(Page[UserPublic]):
    """平台用户分页响应：items 为本页公开用户资料，total 为过滤后总数，page/page_size 为分页参数。"""
