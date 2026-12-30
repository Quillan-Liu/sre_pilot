"""按接口组装统一请求 DTO 的薄绑定层：只用 FastAPI 原生 Path/Query/Body 校验并映射参数。

输入：FastAPI 解析后的路径参数、查询参数、请求体，以及（仅登录）客户端地址。
输出：各接口的 Request DTO，供路由函数直接交给 service。
异常：参数校验失败由 FastAPI 返回 422；本模块不抛业务异常，也不访问数据库。
"""

from typing import Annotated
from uuid import UUID

from fastapi import Query, Request

from backend.api.schemas.requests import (
    GetInviteCodeRequest,
    ListMembersRequest,
    Login,
    LoginRequest,
    MemberListQuery,
    RemoveMemberRequest,
    RenameTenantRequest,
    ResetInviteCodeRequest,
    SetMemberRoleRequest,
    SetRole,
    SetStatus,
    SetTenantStatusRequest,
    SetUserStatusRequest,
    TenantName,
)


def bind_login(http_request: Request, body: Login) -> LoginRequest:
    """组装登录请求：已校验的邮箱、密码，加上客户端地址（无法获取时为 unknown）。

    输入：http_request（Request，当前 HTTP 请求）；body（Login，请求体）。
    输出：LoginRequest。
    """
    client_ip = http_request.client.host if http_request.client else "unknown"
    return LoginRequest(email=body.email, password=body.password, client_ip=client_ip)


def bind_set_tenant_status(
    tenant_id: UUID,
    body: SetStatus,
) -> SetTenantStatusRequest:
    """组装设置租户状态请求：路径 tenant_id 与请求体 status。

    输入：tenant_id（UUID）；body（SetStatus）。
    输出：SetTenantStatusRequest。
    """
    return SetTenantStatusRequest(tenant_id=tenant_id, status=body.status)


def bind_set_user_status(
    user_id: UUID,
    body: SetStatus,
) -> SetUserStatusRequest:
    """组装设置账号状态请求：路径 user_id 与请求体 status。

    输入：user_id（UUID）；body（SetStatus）。
    输出：SetUserStatusRequest。
    """
    return SetUserStatusRequest(user_id=user_id, status=body.status)


def bind_set_member_role(
    tenant_id: UUID,
    user_id: UUID,
    body: SetRole,
) -> SetMemberRoleRequest:
    """组装任免角色请求：路径 tenant_id、user_id 与请求体 role。

    输入：tenant_id（UUID）；user_id（UUID）；body（SetRole）。
    输出：SetMemberRoleRequest。
    """
    return SetMemberRoleRequest(tenant_id=tenant_id, user_id=user_id, role=body.role)


def bind_rename_tenant(
    tenant_id: UUID,
    body: TenantName,
) -> RenameTenantRequest:
    """组装重命名租户请求：路径 tenant_id 与请求体 name。

    输入：tenant_id（UUID）；body（TenantName）。
    输出：RenameTenantRequest。
    """
    return RenameTenantRequest(tenant_id=tenant_id, name=body.name)


def bind_get_invite_code(tenant_id: UUID) -> GetInviteCodeRequest:
    """组装读取邀请码请求：路径 tenant_id。

    输入：tenant_id（UUID）。
    输出：GetInviteCodeRequest。
    """
    return GetInviteCodeRequest(tenant_id=tenant_id)


def bind_reset_invite_code(tenant_id: UUID) -> ResetInviteCodeRequest:
    """组装重置邀请码请求：路径 tenant_id。

    输入：tenant_id（UUID）。
    输出：ResetInviteCodeRequest。
    """
    return ResetInviteCodeRequest(tenant_id=tenant_id)


def bind_list_members(
    tenant_id: UUID,
    query: Annotated[MemberListQuery, Query()],
) -> ListMembersRequest:
    """组装租户成员列表请求：路径 tenant_id 与查询参数 page、page_size、keyword。

    输入：tenant_id（UUID）；query（MemberListQuery）。
    输出：ListMembersRequest。
    """
    return ListMembersRequest(
        tenant_id=tenant_id,
        page=query.page,
        page_size=query.page_size,
        keyword=query.keyword,
    )


def bind_remove_member(
    tenant_id: UUID,
    user_id: UUID,
) -> RemoveMemberRequest:
    """组装移除成员请求：路径 tenant_id 与 user_id。

    输入：tenant_id（UUID）；user_id（UUID）。
    输出：RemoveMemberRequest。
    """
    return RemoveMemberRequest(tenant_id=tenant_id, user_id=user_id)
