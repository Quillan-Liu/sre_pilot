"""平台与租户管理接口路由（/api/v1/platform 与 /api/v1/tenants）。

路由只接收统一 Request DTO，并通过 Depends(get_current_user) 注入当前账号；API 层只把
Request DTO 映射为 service 命令、把 service 结果映射为现有响应模型；角色/租户权限、
账号与令牌版本复核均在 service 内完成。
"""

from typing import Annotated

from fastapi import APIRouter, Depends, Query, Response, status

from backend.api.deps import get_current_user
from backend.api.mappers import (
    to_create_tenant_command,
    to_get_invite_code_command,
    to_invite_code_public,
    to_list_members_command,
    to_member_page,
    to_platform_tenant,
    to_platform_user_list_command,
    to_remove_member_command,
    to_rename_tenant_command,
    to_reset_invite_code_command,
    to_set_member_role_command,
    to_set_tenant_status_command,
    to_set_user_status_command,
    to_tenant_list_command,
    to_tenant_page,
    to_tenant_public,
    to_user_page,
    to_user_public,
)
from backend.api.requests import (
    bind_get_invite_code,
    bind_list_members,
    bind_remove_member,
    bind_rename_tenant,
    bind_reset_invite_code,
    bind_set_member_role,
    bind_set_tenant_status,
    bind_set_user_status,
)
from backend.api.schemas.requests import (
    GetInviteCodeRequest,
    ListMembersRequest,
    PlatformUserListRequest,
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
    MemberPublicPage,
    PlatformTenant,
    PlatformTenantPage,
    TenantPublic,
)
from backend.api.schemas.user import UserPublic, UserPublicPage
from backend.service import management
from backend.service.identity import AuthenticatedUser

router = APIRouter(tags=["租户与用户"])


@router.get("/platform/tenants", response_model=PlatformTenantPage)
async def list_tenants(
    request: Annotated[TenantListRequest, Query()],
    user: AuthenticatedUser = Depends(get_current_user),
):
    """平台管理员按名称搜索并分页查看全部租户。"""
    return to_tenant_page(
        await management.list_tenants(to_tenant_list_command(request), user)
    )


@router.post("/platform/tenants", response_model=PlatformTenant)
async def create_tenant(
    request: TenantName,
    user: AuthenticatedUser = Depends(get_current_user),
):
    """平台管理员仅凭名称创建启用租户并自动生成邀请码。"""
    return to_platform_tenant(
        await management.create_tenant(to_create_tenant_command(request), user)
    )


@router.patch("/platform/tenants/{tenant_id}/status", response_model=TenantPublic)
async def set_tenant_status(
    request: Annotated[SetTenantStatusRequest, Depends(bind_set_tenant_status)],
    user: AuthenticatedUser = Depends(get_current_user),
):
    """平台管理员启用或停用租户。"""
    return to_tenant_public(
        await management.set_tenant_status(
            to_set_tenant_status_command(request), user
        )
    )


@router.get("/platform/users", response_model=UserPublicPage)
async def list_users(
    request: Annotated[PlatformUserListRequest, Query()],
    user: AuthenticatedUser = Depends(get_current_user),
):
    """平台管理员分页查看全平台账号并支持筛选。"""
    return to_user_page(
        await management.list_users(to_platform_user_list_command(request), user)
    )


@router.patch("/platform/users/{user_id}/status", response_model=UserPublic)
async def set_user_status(
    request: Annotated[SetUserStatusRequest, Depends(bind_set_user_status)],
    user: AuthenticatedUser = Depends(get_current_user),
):
    """平台管理员启用或停用账号。"""
    return to_user_public(
        await management.set_user_status(to_set_user_status_command(request), user)
    )


@router.patch("/platform/tenants/{tenant_id}/users/{user_id}/role", response_model=UserPublic)
async def set_member_role(
    request: Annotated[SetMemberRoleRequest, Depends(bind_set_member_role)],
    user: AuthenticatedUser = Depends(get_current_user),
):
    """平台管理员在指定租户成员中任免租户管理员。"""
    return to_user_public(
        await management.set_member_role(to_set_member_role_command(request), user)
    )


@router.patch("/tenants/{tenant_id}", response_model=TenantPublic)
async def rename_tenant(
    request: Annotated[RenameTenantRequest, Depends(bind_rename_tenant)],
    user: AuthenticatedUser = Depends(get_current_user),
):
    """平台管理员或本租户管理员修改租户名称。"""
    return to_tenant_public(
        await management.rename_tenant(to_rename_tenant_command(request), user)
    )


@router.get("/tenants/{tenant_id}/invite-code", response_model=InviteCodePublic)
async def get_invite_code(
    request: Annotated[GetInviteCodeRequest, Depends(bind_get_invite_code)],
    user: AuthenticatedUser = Depends(get_current_user),
):
    """平台管理员或本租户管理员读取当前邀请码。"""
    return to_invite_code_public(
        await management.get_invite_code(to_get_invite_code_command(request), user)
    )


@router.post("/tenants/{tenant_id}/invite-code/reset", response_model=InviteCodePublic)
async def reset_invite_code(
    request: Annotated[ResetInviteCodeRequest, Depends(bind_reset_invite_code)],
    user: AuthenticatedUser = Depends(get_current_user),
):
    """平台管理员或本租户管理员重置邀请码。"""
    return to_invite_code_public(
        await management.reset_invite_code(
            to_reset_invite_code_command(request), user
        )
    )


@router.get("/tenants/{tenant_id}/users", response_model=MemberPublicPage)
async def list_members(
    request: Annotated[ListMembersRequest, Depends(bind_list_members)],
    user: AuthenticatedUser = Depends(get_current_user),
):
    """按当前权限分页查看指定租户成员摘要。"""
    return to_member_page(
        await management.list_members(to_list_members_command(request), user)
    )


@router.delete(
    "/tenants/{tenant_id}/users/{user_id}/membership",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
)
async def remove_member(
    request: Annotated[RemoveMemberRequest, Depends(bind_remove_member)],
    user: AuthenticatedUser = Depends(get_current_user),
):
    """平台管理员或本租户管理员移除租户用户成员关系，返回 204。"""
    await management.remove_member(to_remove_member_command(request), user)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
