"""认证接口路由（/api/v1/auth）：注册、登录、加入/退出租户、本人资料与修改密码。

路由只接收统一 Request DTO，并通过 Depends(get_current_user) 注入当前账号；API 层只把
Request DTO 映射为 service 命令、把 service 结果映射为现有响应模型；鉴权、权限和异常均在
service/全局处理器。
"""

from typing import Annotated

from fastapi import APIRouter, Depends

from backend.api.deps import get_current_user
from backend.api.mappers import (
    to_auth_response,
    to_change_password_command,
    to_edit_profile_command,
    to_join_tenant_command,
    to_login_command,
    to_register_command,
    to_token_response,
    to_user_public,
)
from backend.api.requests import bind_login
from backend.api.schemas.auth import AuthResponse, TokenResponse
from backend.api.schemas.requests import (
    ChangePassword,
    EditProfile,
    JoinTenant,
    LoginRequest,
    Register,
)
from backend.api.schemas.user import UserPublic
from backend.service import auth
from backend.service.identity import AuthenticatedUser

# 本模块的路由统一挂在 /api/v1 下（由 api.router 汇总），自身前缀为 /auth，标签用于 OpenAPI 分组。
router = APIRouter(prefix="/auth", tags=["认证"])


@router.post("/register", response_model=AuthResponse)
async def register(request: Register):
    """公开注册并自动登录，返回访问令牌和公开资料。"""
    return to_auth_response(await auth.register(to_register_command(request)))


@router.post("/join-tenant", response_model=AuthResponse)
async def join_tenant(
    request: JoinTenant,
    user: AuthenticatedUser = Depends(get_current_user),
):
    """已登录普通用户凭邀请码加入租户，返回新令牌和公开资料。"""
    return to_auth_response(
        await auth.join_tenant(to_join_tenant_command(request), user)
    )


@router.post("/login", response_model=AuthResponse)
async def login(request: Annotated[LoginRequest, Depends(bind_login)]):
    """邮箱密码登录，成功返回访问令牌和用户摘要。"""
    return to_auth_response(await auth.login(to_login_command(request)))


@router.get("/me", response_model=UserPublic)
async def me(user: AuthenticatedUser = Depends(get_current_user)):
    """返回当前登录账号及租户摘要。"""
    return to_user_public(user)


@router.post("/change-password", response_model=TokenResponse)
async def change_password(
    request: ChangePassword,
    user: AuthenticatedUser = Depends(get_current_user),
):
    """校验原密码并设置新密码，返回替换令牌。"""
    return to_token_response(
        await auth.change_password(to_change_password_command(request), user)
    )


@router.patch("/me", response_model=UserPublic)
async def edit_profile(
    request: EditProfile,
    user: AuthenticatedUser = Depends(get_current_user),
):
    """修改本人显示名，返回更新后的公开资料。"""
    return to_user_public(
        await auth.edit_profile(to_edit_profile_command(request), user)
    )


@router.post("/leave-tenant", response_model=AuthResponse)
async def leave_tenant(user: AuthenticatedUser = Depends(get_current_user)):
    """租户用户主动退出，保留账号并返回新令牌。"""
    return to_auth_response(await auth.leave_tenant(user))
