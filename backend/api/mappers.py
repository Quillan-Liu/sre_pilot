"""API 层映射：Request DTO 与 service 命令/结果之间的逐字段转换。

输入：已通过 Pydantic 校验的 Request DTO，或 service 返回的领域对象/命令结果对象。
输出：service 命令，或既有响应模型；只做字段搬运与响应过滤，不访问数据库或业务规则。
"""

from backend.service.domain.user import Member, Tenant, User
from backend.api.schemas.auth import AuthResponse, TokenResponse
from backend.api.schemas.requests import (
    ChangePassword,
    EditProfile,
    GetInviteCodeRequest,
    JoinTenant,
    ListMembersRequest,
    LoginRequest,
    PlatformUserListRequest,
    Register,
    RemoveMemberRequest,
    RenameTenantRequest,
    ResetInviteCodeRequest,
    SetMemberRoleRequest,
    SetTenantStatusRequest,
    SetUserStatusRequest,
    TenantListRequest,
    TenantName,
)
from backend.api.schemas.tenant import (
    InviteCodePublic,
    MemberPublic,
    MemberPublicPage,
    PlatformTenant,
    PlatformTenantPage,
    TenantPublic,
)
from backend.api.schemas.user import UserPublic, UserPublicPage
from backend.service.commands import (
    ChangePasswordCommand,
    CreateTenantCommand,
    EditProfileCommand,
    GetInviteCodeCommand,
    JoinTenantCommand,
    ListMembersCommand,
    LoginCommand,
    PlatformUserListCommand,
    RegisterCommand,
    RemoveMemberCommand,
    RenameTenantCommand,
    ResetInviteCodeCommand,
    SetMemberRoleCommand,
    SetTenantStatusCommand,
    SetUserStatusCommand,
    TenantListCommand,
)
from backend.service.results import (
    AuthResult,
    MemberPageResult,
    TenantPageResult,
    TokenResult,
    UserPageResult,
)


# ---------------------------------------------------------------------------
# Request DTO → service 命令
# ---------------------------------------------------------------------------


def to_login_command(request: LoginRequest) -> LoginCommand:
    """把登录请求 DTO 映射为登录命令。输入：LoginRequest。输出：LoginCommand。"""
    return LoginCommand(
        email=request.email, password=request.password, client_ip=request.client_ip
    )


def to_register_command(request: Register) -> RegisterCommand:
    """把注册请求 DTO 映射为注册命令。输入：Register。输出：RegisterCommand。"""
    return RegisterCommand(
        email=request.email,
        password=request.password,
        display_name=request.display_name,
        invite_code=request.invite_code,
    )


def to_join_tenant_command(request: JoinTenant) -> JoinTenantCommand:
    """把加入租户请求 DTO 映射为加入租户命令。输入：JoinTenant。输出：JoinTenantCommand。"""
    return JoinTenantCommand(invite_code=request.invite_code)


def to_change_password_command(request: ChangePassword) -> ChangePasswordCommand:
    """把修改密码请求 DTO 映射为修改密码命令。输入：ChangePassword。输出：ChangePasswordCommand。"""
    return ChangePasswordCommand(
        old_password=request.old_password, new_password=request.new_password
    )


def to_edit_profile_command(request: EditProfile) -> EditProfileCommand:
    """把修改本人资料请求 DTO 映射为修改资料命令。输入：EditProfile。输出：EditProfileCommand。"""
    return EditProfileCommand(display_name=request.display_name)


def to_tenant_list_command(request: TenantListRequest) -> TenantListCommand:
    """把平台租户列表查询 DTO 映射为租户列表命令。输入：TenantListRequest。输出：TenantListCommand。"""
    return TenantListCommand(
        page=request.page, page_size=request.page_size, keyword=request.keyword
    )


def to_create_tenant_command(request: TenantName) -> CreateTenantCommand:
    """把创建租户请求 DTO 映射为创建租户命令。输入：TenantName。输出：CreateTenantCommand。"""
    return CreateTenantCommand(name=request.name)


def to_set_tenant_status_command(
    request: SetTenantStatusRequest,
) -> SetTenantStatusCommand:
    """把设置租户状态请求 DTO 映射为设置租户状态命令。输入：SetTenantStatusRequest。输出：SetTenantStatusCommand。"""
    return SetTenantStatusCommand(tenant_id=request.tenant_id, status=request.status)


def to_platform_user_list_command(
    request: PlatformUserListRequest,
) -> PlatformUserListCommand:
    """把平台用户列表查询 DTO 映射为用户列表命令。输入：PlatformUserListRequest。输出：PlatformUserListCommand。"""
    return PlatformUserListCommand(
        page=request.page,
        page_size=request.page_size,
        keyword=request.keyword,
        role=request.role,
        status=request.status,
        tenant_id=request.tenant_id,
    )


def to_set_user_status_command(
    request: SetUserStatusRequest,
) -> SetUserStatusCommand:
    """把设置账号状态请求 DTO 映射为设置账号状态命令。输入：SetUserStatusRequest。输出：SetUserStatusCommand。"""
    return SetUserStatusCommand(user_id=request.user_id, status=request.status)


def to_set_member_role_command(
    request: SetMemberRoleRequest,
) -> SetMemberRoleCommand:
    """把任免角色请求 DTO 映射为任免角色命令。输入：SetMemberRoleRequest。输出：SetMemberRoleCommand。"""
    return SetMemberRoleCommand(
        tenant_id=request.tenant_id, user_id=request.user_id, role=request.role
    )


def to_rename_tenant_command(request: RenameTenantRequest) -> RenameTenantCommand:
    """把重命名租户请求 DTO 映射为重命名租户命令。输入：RenameTenantRequest。输出：RenameTenantCommand。"""
    return RenameTenantCommand(tenant_id=request.tenant_id, name=request.name)


def to_get_invite_code_command(request: GetInviteCodeRequest) -> GetInviteCodeCommand:
    """把读取邀请码请求 DTO 映射为读取邀请码命令。输入：GetInviteCodeRequest。输出：GetInviteCodeCommand。"""
    return GetInviteCodeCommand(tenant_id=request.tenant_id)


def to_reset_invite_code_command(
    request: ResetInviteCodeRequest,
) -> ResetInviteCodeCommand:
    """把重置邀请码请求 DTO 映射为重置邀请码命令。输入：ResetInviteCodeRequest。输出：ResetInviteCodeCommand。"""
    return ResetInviteCodeCommand(tenant_id=request.tenant_id)


def to_list_members_command(request: ListMembersRequest) -> ListMembersCommand:
    """把租户成员列表请求 DTO 映射为成员列表命令。输入：ListMembersRequest。输出：ListMembersCommand。"""
    return ListMembersCommand(
        tenant_id=request.tenant_id,
        page=request.page,
        page_size=request.page_size,
        keyword=request.keyword,
    )


def to_remove_member_command(request: RemoveMemberRequest) -> RemoveMemberCommand:
    """把移除成员请求 DTO 映射为移除成员命令。输入：RemoveMemberRequest。输出：RemoveMemberCommand。"""
    return RemoveMemberCommand(tenant_id=request.tenant_id, user_id=request.user_id)


# ---------------------------------------------------------------------------
# service 结果/领域对象 → 现有响应模型
# ---------------------------------------------------------------------------


def to_user_public(user: User) -> UserPublic:
    """把领域账号映射为公开用户资料响应并过滤内部字段。输入：User。输出：UserPublic。"""
    return UserPublic.model_validate(user)


def to_member_public(member: Member) -> MemberPublic:
    """把领域成员摘要映射为成员响应。输入：Member。输出：MemberPublic。"""
    return MemberPublic.model_validate(member)


def to_tenant_public(tenant: Tenant) -> TenantPublic:
    """把领域租户映射为公开租户响应（不含邀请码）。输入：Tenant。输出：TenantPublic。"""
    return TenantPublic.model_validate(tenant)


def to_platform_tenant(tenant: Tenant) -> PlatformTenant:
    """把领域租户映射为平台租户响应（含邀请码）。输入：Tenant。输出：PlatformTenant。"""
    return PlatformTenant.model_validate(tenant)


def to_auth_response(result: AuthResult) -> AuthResponse:
    """把认证结果映射为认证响应。输入：AuthResult。输出：AuthResponse。"""
    return AuthResponse(token=result.token, user=to_user_public(result.user))


def to_token_response(result: TokenResult) -> TokenResponse:
    """把令牌结果映射为令牌响应。输入：TokenResult。输出：TokenResponse。"""
    return TokenResponse(token=result.token)


def to_tenant_page(result: TenantPageResult) -> PlatformTenantPage:
    """把租户分页结果映射为平台租户分页响应。输入：TenantPageResult。输出：PlatformTenantPage。"""
    return PlatformTenantPage(
        items=[to_platform_tenant(item) for item in result.items],
        total=result.total,
        page=result.page,
        page_size=result.page_size,
    )


def to_user_page(result: UserPageResult) -> UserPublicPage:
    """把用户分页结果映射为公开用户分页响应。输入：UserPageResult。输出：UserPublicPage。"""
    return UserPublicPage(
        items=[to_user_public(item) for item in result.items],
        total=result.total,
        page=result.page,
        page_size=result.page_size,
    )


def to_member_page(result: MemberPageResult) -> MemberPublicPage:
    """把成员分页结果映射为成员分页响应。输入：MemberPageResult。输出：MemberPublicPage。"""
    return MemberPublicPage(
        items=[to_member_public(item) for item in result.items],
        total=result.total,
        page=result.page,
        page_size=result.page_size,
    )


def to_invite_code_public(invite_code: str) -> InviteCodePublic:
    """把邀请码字符串映射为邀请码响应。输入：invite_code（str）。输出：InviteCodePublic。"""
    return InviteCodePublic(invite_code=invite_code)
