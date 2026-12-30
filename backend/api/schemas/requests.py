"""全部接口的统一请求模型（DTO）：每个接口一个 Pydantic 模型，合并该接口的 path/query/body 字段。

请求体模型继承 RequestBody（禁止额外字段、隐藏校验输入）；响应模型仍位于各资源 schemas 模块。
登录请求额外携带绑定层写入的 client_ip 供限流使用，该字段不来自请求体。
"""

from typing import Annotated
from uuid import UUID

from pydantic import Field, StringConstraints

from backend.api.schemas.common import Email, InviteCode, Name, RequestBody, Role, Status, TenantRole


# ---------------------------------------------------------------------------
# 认证接口请求
# ---------------------------------------------------------------------------


class Login(RequestBody):
    """登录请求体：邮箱与密码。"""

    email: Email
    password: str


class LoginRequest(Login):
    """登录接口请求：请求体字段 + 绑定层提供的客户端地址 client_ip（不来自请求体）。"""

    client_ip: str = "unknown"


class Register(Login):
    """注册接口请求：邮箱、密码、显示名与可选邀请码（默认空串表示不加入租户）。"""

    display_name: Name
    invite_code: InviteCode = ""


class JoinTenant(RequestBody):
    """加入租户请求：仅邀请码。"""

    invite_code: InviteCode


class EditProfile(RequestBody):
    """修改本人资料请求：仅新显示名。"""

    display_name: Name


class ChangePassword(RequestBody):
    """修改密码请求：原密码与新密码。"""

    old_password: str
    new_password: str


# ---------------------------------------------------------------------------
# 列表查询模型
# ---------------------------------------------------------------------------


class PaginationQuery(RequestBody):
    """分页查询参数：page 从 1 开始，page_size 范围 1–100，默认 1/20。"""

    page: int = Field(1, ge=1)
    page_size: int = Field(20, ge=1, le=100)


class TenantListRequest(PaginationQuery):
    """平台租户列表请求（仅 query）：分页参数与名称关键字。"""

    keyword: str = ""


class PlatformUserListRequest(PaginationQuery):
    """平台用户列表请求（仅 query）：分页、关键字与可选角色/状态/租户筛选。"""

    keyword: str = ""
    role: Role | None = None
    status: Status | None = None
    tenant_id: UUID | None = None


class MemberListQuery(PaginationQuery):
    """租户成员列表的 query 部分，供绑定层拼装 ListMembersRequest。"""

    keyword: str = ""


class ListMembersRequest(MemberListQuery):
    """租户成员列表请求：路径 tenant_id + query 分页参数与关键字。"""

    tenant_id: UUID


# ---------------------------------------------------------------------------
# 管理接口请求
# ---------------------------------------------------------------------------


class TenantName(RequestBody):
    """创建租户请求：仅租户名称（去空白后 2–100 字符）。"""

    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=2, max_length=100)]


class SetStatus(RequestBody):
    """设置租户或账号启停状态的请求体：status 仅 ACTIVE/DISABLED。"""

    status: Status


class SetRole(RequestBody):
    """任免租户管理员的请求体：role 仅 TENANT_ADMIN/TENANT_USER。"""

    role: TenantRole


class SetTenantStatusRequest(SetStatus):
    """设置租户状态请求：路径 tenant_id + 请求体 status。"""

    tenant_id: UUID


class SetUserStatusRequest(SetStatus):
    """设置账号状态请求：路径 user_id + 请求体 status。"""

    user_id: UUID


class SetMemberRoleRequest(SetRole):
    """任免租户成员角色请求：路径 tenant_id、user_id + 请求体 role。"""

    tenant_id: UUID
    user_id: UUID


class RenameTenantRequest(TenantName):
    """重命名租户请求：路径 tenant_id + 请求体 name。"""

    tenant_id: UUID


class GetInviteCodeRequest(RequestBody):
    """读取邀请码请求：路径 tenant_id。"""

    tenant_id: UUID


class ResetInviteCodeRequest(RequestBody):
    """重置邀请码请求：路径 tenant_id。"""

    tenant_id: UUID


class RemoveMemberRequest(RequestBody):
    """移除成员请求：路径 tenant_id、user_id。"""

    tenant_id: UUID
    user_id: UUID
