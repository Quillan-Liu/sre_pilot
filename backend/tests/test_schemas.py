"""schemas 分层结构、公共类型与 API 参数/响应模型的单元测试。

覆盖请求模型拒绝额外字段并隐藏输入、公共类型约束、Page[T] 与分页响应序列化、
查询模型默认值/约束、认证响应仅输出 token/user、OpenAPI 中认证响应模型与列表
查询参数保持不变，以及拆分后的 schemas 模块可在全新解释器中无循环导入。
"""

from __future__ import annotations

import subprocess
import sys
from datetime import datetime, timezone
from importlib import import_module
from pathlib import Path
from uuid import uuid4

import pytest
from pydantic import TypeAdapter, ValidationError

from backend.main import app
from backend.api.schemas.auth import AuthResponse, TokenResponse
from backend.api.schemas.common import (
    Email,
    ErrorResponse,
    InviteCode,
    Name,
    Page,
    RequestBody,
    Role,
    Status,
    TenantRole,
)
from backend.api.schemas.requests import (
    ChangePassword,
    EditProfile,
    GetInviteCodeRequest,
    JoinTenant,
    ListMembersRequest,
    Login,
    LoginRequest,
    MemberListQuery,
    PaginationQuery,
    PlatformUserListRequest,
    Register,
    RemoveMemberRequest,
    RenameTenantRequest,
    ResetInviteCodeRequest,
    SetMemberRoleRequest,
    SetRole,
    SetStatus,
    SetTenantStatusRequest,
    SetUserStatusRequest,
    TenantListRequest,
    TenantName,
)
from backend.api.schemas.tenant import (
    MemberPublic,
    MemberPublicPage,
    PlatformTenant,
    PlatformTenantPage,
)
from backend.api.schemas.user import UserPublic, UserPublicPage


# 公开用户资料的完整字段集合，与认证接口既有响应契约一致。
PUBLIC_USER_KEYS = {
    "id",
    "email",
    "display_name",
    "role",
    "status",
    "tenant",
    "last_login_at",
    "created_at",
}
# 受查询模型管理、URL 参数名必须保持不变的三个 GET 列表端点及其参数集合。
QUERY_ENDPOINTS = {
    "/api/v1/platform/tenants": {"page", "page_size", "keyword"},
    "/api/v1/platform/users": {"page", "page_size", "keyword", "role", "status", "tenant_id"},
    "/api/v1/tenants/{tenant_id}/users": {"page", "page_size", "keyword"},
}
# 认证端点的成功响应模型：路径、方法 -> OpenAPI 组件名。
AUTH_RESPONSE_MODELS = {
    ("post", "/api/v1/auth/register"): "AuthResponse",
    ("post", "/api/v1/auth/login"): "AuthResponse",
    ("post", "/api/v1/auth/join-tenant"): "AuthResponse",
    ("post", "/api/v1/auth/leave-tenant"): "AuthResponse",
    ("post", "/api/v1/auth/change-password"): "TokenResponse",
    ("get", "/api/v1/auth/me"): "UserPublic",
    ("patch", "/api/v1/auth/me"): "UserPublic",
}


class _EmailOnlyBody(RequestBody):
    """测试用请求体：仅声明 email 字段以验证 RequestBody 的前置规范化与请求体规则。"""

    # 使用公共 Email 类型，规范化由继承自 RequestBody 的 clean_email 完成。
    email: Email


def _user_payload() -> dict:
    """构造一份合法的 UserPublic 输入字典。

    输入：无。
    输出：dict，含全部公开用户字段，id 与时间使用可序列化的字符串；tenant 为 None。
    """
    return {
        "id": str(uuid4()),
        "email": "user@example.com",
        "display_name": "Test User",
        "role": "USER",
        "status": "ACTIVE",
        "tenant": None,
        "last_login_at": None,
        "created_at": datetime(2026, 1, 1, tzinfo=timezone.utc).isoformat(),
    }


def _member_payload() -> dict:
    """构造一份合法的 MemberPublic 输入字典。

    输入：无。
    输出：dict，恰含 id、display_name、role、status 四个成员摘要字段。
    """
    return {
        "id": str(uuid4()),
        "display_name": "Tenant User",
        "role": "TENANT_USER",
        "status": "ACTIVE",
    }


def _tenant_payload() -> dict:
    """构造一份合法的 PlatformTenant 输入字典。

    输入：无。
    输出：dict，含租户摘要、创建/更新时间与邀请码。
    """
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    return {
        "id": str(uuid4()),
        "name": "Tenant Alpha",
        "status": "ACTIVE",
        "created_at": now,
        "updated_at": now,
        "invite_code": "ABC123",
    }


REQUEST_PAYLOADS = [
    pytest.param(Login, {"email": "user@example.com", "password": "password"}, id="Login"),
    pytest.param(
        Register,
        {
            "email": "user@example.com",
            "password": "password",
            "display_name": "Test User",
            "invite_code": "ABC123",
        },
        id="Register",
    ),
    pytest.param(JoinTenant, {"invite_code": "ABC123"}, id="JoinTenant"),
    pytest.param(EditProfile, {"display_name": "Test User"}, id="EditProfile"),
    pytest.param(
        ChangePassword,
        {"old_password": "password", "new_password": "new-password"},
        id="ChangePassword",
    ),
    pytest.param(TenantName, {"name": "Tenant Alpha"}, id="TenantName"),
    pytest.param(SetStatus, {"status": "ACTIVE"}, id="SetStatus"),
    pytest.param(SetRole, {"role": "TENANT_USER"}, id="SetRole"),
    pytest.param(
        LoginRequest,
        {"email": "user@example.com", "password": "password"},
        id="LoginRequest",
    ),
    pytest.param(
        SetTenantStatusRequest,
        {"tenant_id": str(uuid4()), "status": "DISABLED"},
        id="SetTenantStatusRequest",
    ),
    pytest.param(
        SetUserStatusRequest,
        {"user_id": str(uuid4()), "status": "DISABLED"},
        id="SetUserStatusRequest",
    ),
    pytest.param(
        SetMemberRoleRequest,
        {"tenant_id": str(uuid4()), "user_id": str(uuid4()), "role": "TENANT_ADMIN"},
        id="SetMemberRoleRequest",
    ),
    pytest.param(
        RenameTenantRequest,
        {"tenant_id": str(uuid4()), "name": "Tenant Alpha"},
        id="RenameTenantRequest",
    ),
    pytest.param(
        GetInviteCodeRequest,
        {"tenant_id": str(uuid4())},
        id="GetInviteCodeRequest",
    ),
    pytest.param(
        ResetInviteCodeRequest,
        {"tenant_id": str(uuid4())},
        id="ResetInviteCodeRequest",
    ),
    pytest.param(
        RemoveMemberRequest,
        {"tenant_id": str(uuid4()), "user_id": str(uuid4())},
        id="RemoveMemberRequest",
    ),
    pytest.param(
        ListMembersRequest,
        {"tenant_id": str(uuid4()), "page": 1, "page_size": 20, "keyword": ""},
        id="ListMembersRequest",
    ),
]


@pytest.mark.parametrize(("model", "payload"), REQUEST_PAYLOADS)
def test_request_models_forbid_extra_fields(model, payload):
    """每个认证/管理请求模型都必须拒绝额外字段，且校验错误不泄露提交的额外值。

    输入：model（type[RequestBody]），待测请求模型；payload（dict），该模型的最小合法请求。
    输出：无；断言合法请求可通过、附加 unexpected 字段后抛出 ValidationError，
    extra_forbidden 的定位为 unexpected，且字符串形式错误信息不含额外字段值。
    抛出：断言不满足时抛出 AssertionError。
    """
    # 先确认最小合法请求本身通过，确保下面失败只由额外字段触发。
    assert model.model_validate(payload) is not None
    with pytest.raises(ValidationError) as excinfo:
        model.model_validate({**payload, "unexpected": "never-echo-extra"})
    errors = excinfo.value.errors()
    assert any(
        error["type"] == "extra_forbidden" and error["loc"] == ("unexpected",)
        for error in errors
    ), errors
    # hide_input_in_errors=True 使文本形式的校验错误不回显提交值。
    assert "never-echo-extra" not in str(excinfo.value)


def test_request_body_hides_invalid_input_in_errors():
    """字段校验失败时，请求体基类隐藏提交的邮箱、密码等原始输入。

    输入：无；直接向 Login 提交非法邮箱和带可识别标记的密码。
    输出：无；断言抛出 ValidationError，字符串错误信息不含非法邮箱或密码标记。
    抛出：断言不满足时抛出 AssertionError。
    """
    with pytest.raises(ValidationError) as excinfo:
        Login.model_validate(
            {"email": "not-an-email-never-echo", "password": "never-echo-password"}
        )
    message = str(excinfo.value)
    assert "not-an-email-never-echo" not in message
    assert "never-echo-password" not in message


def test_name_type_strips_whitespace_and_enforces_length():
    """公共 Name 类型去除首尾空白后限制 1–50 个字符。

    输入：无；使用 TypeAdapter(Name) 校验合法边界与非法值。
    输出：无；断言两端空白被去除、1 和 50 字符可通过，空串、纯空白和 51 字符失败。
    抛出：断言不满足时抛出 AssertionError；非法值由 pytest.raises 捕获 ValidationError。
    """
    adapter = TypeAdapter(Name)
    assert adapter.validate_python("  Alice  ") == "Alice"
    assert adapter.validate_python("A") == "A"
    assert adapter.validate_python("x" * 50) == "x" * 50
    for invalid in ("", "   ", "x" * 51):
        with pytest.raises(ValidationError):
            adapter.validate_python(invalid)


def test_email_type_enforces_format_and_max_length():
    """公共 Email 类型要求 local@domain.tld 形式且最长 254 个字符。

    输入：无；使用 TypeAdapter(Email) 校验合法邮箱与格式/长度非法的输入。
    输出：无；断言合法且恰为 254 字符的邮箱通过，缺 @、缺顶级域名、含空格与 255 字符失败。
    抛出：断言不满足时抛出 AssertionError；非法值由 pytest.raises 捕获 ValidationError。
    """
    adapter = TypeAdapter(Email)
    assert adapter.validate_python("user@example.com") == "user@example.com"
    at_max_length = "a" * 242 + "@example.com"
    assert len(at_max_length) == 254
    assert adapter.validate_python(at_max_length) == at_max_length
    for invalid in (
        "plainaddress",
        "user@domain",
        "user name@example.com",
        "a" * 243 + "@example.com",
    ):
        with pytest.raises(ValidationError):
            adapter.validate_python(invalid)


def test_request_body_normalizes_email_before_validation():
    """声明 email 字段的 RequestBody 子类在校验前去除空白并转小写。

    输入：无；向 _EmailOnlyBody 提交带首尾空白且大小写混合的邮箱。
    输出：无；断言实例的 email 已规范化为去空白的小写形式。
    抛出：断言不满足时抛出 AssertionError。
    """
    body = _EmailOnlyBody(email="  USER@Example.COM  ")
    assert body.email == "user@example.com"


def test_invite_code_type_strips_whitespace_and_limits_length():
    """公共 InviteCode 类型去除首尾空白后最长 128 个字符，允许空串交由业务层判断。

    输入：无；使用 TypeAdapter(InviteCode) 校验带空白、空串、128 与 129 字符的输入。
    输出：无；断言规范化结果与长度边界符合原 Register/JoinTenant 行为。
    抛出：断言不满足时抛出 AssertionError；超长值由 pytest.raises 捕获 ValidationError。
    """
    adapter = TypeAdapter(InviteCode)
    assert adapter.validate_python("  ABC123  ") == "ABC123"
    assert adapter.validate_python("") == ""
    assert adapter.validate_python("   ") == ""
    assert adapter.validate_python("x" * 128) == "x" * 128
    with pytest.raises(ValidationError):
        adapter.validate_python("x" * 129)


def test_status_role_and_tenant_role_are_closed_literals():
    """公共 Status/Role/TenantRole 只接受原有枚举值，租户角色不包含平台角色。

    输入：无；使用 TypeAdapter 分别校验各字面量类型的合法值与非法值。
    输出：无；断言合法值原样通过，非法状态、平台角色之外的租户角色及未知角色均失败。
    抛出：断言不满足时抛出 AssertionError；非法值由 pytest.raises 捕获 ValidationError。
    """
    status = TypeAdapter(Status)
    for value in ("ACTIVE", "DISABLED"):
        assert status.validate_python(value) == value
    with pytest.raises(ValidationError):
        status.validate_python("PAUSED")

    role = TypeAdapter(Role)
    for value in ("PLATFORM_ADMIN", "TENANT_ADMIN", "TENANT_USER", "USER"):
        assert role.validate_python(value) == value
    with pytest.raises(ValidationError):
        role.validate_python("GUEST")

    tenant_role = TypeAdapter(TenantRole)
    for value in ("TENANT_ADMIN", "TENANT_USER"):
        assert tenant_role.validate_python(value) == value
    for invalid in ("PLATFORM_ADMIN", "USER"):
        with pytest.raises(ValidationError):
            tenant_role.validate_python(invalid)


def test_error_response_only_contains_code_and_message():
    """通用 ErrorResponse 仅序列化 code 与 message 两个字段。

    输入：无；以合法错误码和消息构造 ErrorResponse。
    输出：无；断言 JSON 序列化结果恰好为 code/message 两键且值保持不变。
    抛出：断言不满足时抛出 AssertionError。
    """
    data = ErrorResponse(code="VALIDATION_ERROR", message="参数不合法").model_dump(mode="json")
    assert data == {"code": "VALIDATION_ERROR", "message": "参数不合法"}


def test_generic_page_serializes_pagination_envelope():
    """Page[T] 泛型信封对具体元素类型进行校验并输出统一的分页字段。

    输入：无；用 MemberPublic 元素构造 Page[MemberPublic]。
    输出：无；断言 JSON 键恰为 items/total/page/page_size，items 元素转换为公开摘要字段。
    抛出：断言不满足时抛出 AssertionError。
    """
    payload = _member_payload()
    member = MemberPublic.model_validate(payload)
    page = Page[MemberPublic](items=[member], total=3, page=2, page_size=10)
    data = page.model_dump(mode="json")
    assert set(data) == {"items", "total", "page", "page_size"}
    assert data["items"] == [payload]
    assert set(data["items"][0]) == {"id", "display_name", "role", "status"}
    assert data["total"] == 3
    assert data["page"] == 2
    assert data["page_size"] == 10


def test_member_and_platform_tenant_pages_keep_response_shape():
    """成员分页与平台租户分页响应保持原有字段集合，租户分页项仍包含 invite_code。

    输入：无；用合法成员/平台租户项构造 MemberPublicPage 与 PlatformTenantPage。
    输出：无；断言分页信封键一致，成员项恰有四字段，平台租户项包含邀请码与时间字段。
    抛出：断言不满足时抛出 AssertionError。
    """
    member_page = MemberPublicPage(
        items=[MemberPublic.model_validate(_member_payload())], total=1, page=1, page_size=20
    )
    member_data = member_page.model_dump(mode="json")
    assert set(member_data) == {"items", "total", "page", "page_size"}
    assert set(member_data["items"][0]) == {"id", "display_name", "role", "status"}

    tenant_page = PlatformTenantPage(
        items=[PlatformTenant.model_validate(_tenant_payload())], total=1, page=1, page_size=20
    )
    tenant_data = tenant_page.model_dump(mode="json")
    assert set(tenant_data) == {"items", "total", "page", "page_size"}
    assert set(tenant_data["items"][0]) == {
        "id",
        "name",
        "status",
        "created_at",
        "updated_at",
        "invite_code",
    }


def test_user_public_and_page_serialize_without_private_fields():
    """UserPublic/UserPublicPage 忽略内部字段并只输出八个公开用户字段。

    输入：无；向 UserPublic 提交含公开字段及 password_hash、token_version 的字典，再构造分页响应。
    输出：无；断言合法公开字段保留、内部字段不出现在模型字段与 JSON 结果中。
    抛出：断言不满足时抛出 AssertionError。
    """
    user = UserPublic.model_validate(
        {**_user_payload(), "password_hash": "secret-hash", "token_version": 7}
    )
    assert set(UserPublic.model_fields) == PUBLIC_USER_KEYS
    assert set(user.model_dump(mode="json")) == PUBLIC_USER_KEYS

    page = UserPublicPage(items=[user], total=1, page=1, page_size=20)
    data = page.model_dump(mode="json")
    assert set(data) == {"items", "total", "page", "page_size"}
    assert set(data["items"][0]) == PUBLIC_USER_KEYS
    assert "password_hash" not in data["items"][0]
    assert "token_version" not in data["items"][0]


def test_pagination_query_defaults_and_constraints():
    """PaginationQuery 默认 page=1、page_size=20，并拒绝越界或非整数分页参数。

    输入：无；分别以默认值、边界值及非法值构造查询模型。
    输出：无；断言默认值、字段名集合与 1–100 约束和原路由 Query 参数一致。
    抛出：断言不满足时抛出 AssertionError；非法值由 pytest.raises 捕获 ValidationError。
    """
    query = PaginationQuery()
    assert (query.page, query.page_size) == (1, 20)
    assert set(PaginationQuery.model_fields) == {"page", "page_size"}
    assert PaginationQuery(page=2, page_size=100).model_dump() == {
        "page": 2,
        "page_size": 100,
    }
    for kwargs in (
        {"page": 0},
        {"page": -1},
        {"page_size": 0},
        {"page_size": 101},
        {"page": "abc"},
        {"page_size": "abc"},
    ):
        with pytest.raises(ValidationError):
            PaginationQuery(**kwargs)


@pytest.mark.parametrize("model", [TenantListRequest, MemberListQuery])
def test_keyword_list_query_defaults_and_constraints(model):
    """租户列表与成员列表查询模型保持分页默认值、空串 keyword 与相同约束。

    输入：model（type[PaginationQuery]），TenantListRequest 或 MemberListQuery。
    输出：无；断言字段名恰为 page/page_size/keyword，默认 keyword 为空串，
    page/page_size 默认值与越界校验沿用分页基类。
    抛出：断言不满足时抛出 AssertionError；非法分页值由 pytest.raises 捕获 ValidationError。
    """
    query = model()
    assert set(model.model_fields) == {"page", "page_size", "keyword"}
    assert (query.page, query.page_size, query.keyword) == (1, 20, "")
    parsed = model(keyword="Alpha", page=3, page_size=50)
    assert (parsed.keyword, parsed.page, parsed.page_size) == ("Alpha", 3, 50)
    for kwargs in ({"page": 0}, {"page_size": 0}, {"page_size": 101}):
        with pytest.raises(ValidationError):
            model(**kwargs)


def test_platform_user_list_request_defaults_and_filters():
    """平台用户列表请求保持 keyword/role/status/tenant_id 的名称、默认值与约束。

    输入：无；以默认值、全部筛选值及非法枚举/UUID/分页值构造 PlatformUserListRequest。
    输出：无；断言默认筛选为 None 与空串，合法 role/status/tenant_id 可解析，非法值被拒绝。
    抛出：断言不满足时抛出 AssertionError；非法值由 pytest.raises 捕获 ValidationError。
    """
    query = PlatformUserListRequest()
    assert set(PlatformUserListRequest.model_fields) == {
        "page",
        "page_size",
        "keyword",
        "role",
        "status",
        "tenant_id",
    }
    assert (query.page, query.page_size, query.keyword) == (1, 20, "")
    assert query.role is None and query.status is None and query.tenant_id is None

    tenant_id = uuid4()
    parsed = PlatformUserListRequest(
        keyword="admin",
        role="TENANT_ADMIN",
        status="DISABLED",
        tenant_id=str(tenant_id),
        page=2,
        page_size=100,
    )
    assert parsed.keyword == "admin"
    assert parsed.role == "TENANT_ADMIN"
    assert parsed.status == "DISABLED"
    assert parsed.tenant_id == tenant_id
    assert (parsed.page, parsed.page_size) == (2, 100)

    for kwargs in (
        {"role": "GUEST"},
        {"status": "PAUSED"},
        {"tenant_id": "not-a-uuid"},
        {"page": 0},
        {"page_size": 101},
    ):
        with pytest.raises(ValidationError):
            PlatformUserListRequest(**kwargs)


def test_list_members_request_combines_path_and_query_fields():
    """租户成员列表请求在同一模型中合并路径 tenant_id 与 query 分页/关键字，并拒绝额外字段。

    输入：无；以默认 query 值、合法 tenant_id 及非法分页值构造 ListMembersRequest，
    并附加未知字段。
    输出：无；断言字段集合、默认值、约束与额外字段拒绝行为。
    抛出：断言不满足时抛出 AssertionError；非法输入由 pytest.raises 捕获 ValidationError。
    """
    tenant_id = uuid4()
    request = ListMembersRequest(tenant_id=str(tenant_id))
    assert set(ListMembersRequest.model_fields) == {"tenant_id", "page", "page_size", "keyword"}
    assert request.tenant_id == tenant_id
    assert (request.page, request.page_size, request.keyword) == (1, 20, "")

    parsed = ListMembersRequest(
        tenant_id=tenant_id, keyword="Alpha", page=3, page_size=50
    )
    assert (parsed.keyword, parsed.page, parsed.page_size) == ("Alpha", 3, 50)
    for kwargs in (
        {"tenant_id": "not-a-uuid"},
        {"tenant_id": tenant_id, "page": 0},
        {"tenant_id": tenant_id, "page_size": 101},
    ):
        with pytest.raises(ValidationError):
            ListMembersRequest(**kwargs)
    with pytest.raises(ValidationError):
        ListMembersRequest(tenant_id=tenant_id, unexpected="x")


def test_auth_response_only_contains_token_and_user():
    """AuthResponse 只包含 token 与公开 user，保持认证接口原有响应字段集合。

    输入：无；以令牌字符串和 UserPublic 实例构造 AuthResponse。
    输出：无；断言模型字段与 JSON 键恰为 token/user，user 仅含公开用户字段且值正确。
    抛出：断言不满足时抛出 AssertionError。
    """
    user = UserPublic.model_validate(_user_payload())
    response = AuthResponse(token="token-value", user=user)
    data = response.model_dump(mode="json")
    assert set(AuthResponse.model_fields) == {"token", "user"}
    assert set(data) == {"token", "user"}
    assert data["token"] == "token-value"
    assert set(data["user"]) == PUBLIC_USER_KEYS
    assert data["user"]["email"] == "user@example.com"


def test_token_response_only_contains_token():
    """TokenResponse 只包含新令牌 token 字段，供修改密码接口使用。

    输入：无；以令牌字符串构造 TokenResponse。
    输出：无；断言模型字段与 JSON 结果恰为 {"token": ...}。
    抛出：断言不满足时抛出 AssertionError。
    """
    response = TokenResponse(token="new-token")
    assert set(TokenResponse.model_fields) == {"token"}
    assert response.model_dump(mode="json") == {"token": "new-token"}


def test_openapi_auth_endpoints_declare_response_models():
    """OpenAPI 中认证接口声明 AuthResponse/TokenResponse/UserPublic 响应模型。

    输入：无；读取 backend.main.app.openapi() 的 paths 与 components.schemas。
    输出：无；断言各认证端点 200 响应引用对应组件，AuthResponse 仅含 token/user，
    TokenResponse 仅含 token，AuthResponse.user 引用 UserPublic。
    抛出：断言不满足时抛出 AssertionError。
    """
    schema = app.openapi()
    components = schema["components"]["schemas"]
    for (method, path), component in AUTH_RESPONSE_MODELS.items():
        operation = schema["paths"][path][method]
        response_schema = operation["responses"]["200"]["content"]["application/json"]["schema"]
        assert response_schema == {"$ref": f"#/components/schemas/{component}"}, (method, path)
    assert set(components["AuthResponse"]["properties"]) == {"token", "user"}
    assert set(components["TokenResponse"]["properties"]) == {"token"}
    assert components["AuthResponse"]["properties"]["user"] == {
        "$ref": "#/components/schemas/UserPublic"
    }


def test_openapi_list_endpoints_keep_query_parameter_names_and_constraints():
    """OpenAPI 中三个列表接口仍暴露原查询参数名、默认值与约束，且均为可选。

    输入：无；读取 backend.main.app.openapi() 中各列表 GET 操作的 parameters。
    输出：无；断言查询参数集合与改造前一致，page/page_size/keyword 的默认值、
    类型与上下界不变，平台用户接口的 role/status/tenant_id 仍为可空的对应类型。
    抛出：断言不满足时抛出 AssertionError。
    """
    schema = app.openapi()
    for path, expected_names in QUERY_ENDPOINTS.items():
        parameters = schema["paths"][path]["get"]["parameters"]
        query_params = {
            parameter["name"]: parameter
            for parameter in parameters
            if parameter["in"] == "query"
        }
        assert set(query_params) == expected_names, path
        assert all(
            parameter.get("required", False) is False for parameter in query_params.values()
        ), path

        page_schema = query_params["page"]["schema"]
        assert page_schema["type"] == "integer"
        assert page_schema["minimum"] == 1
        assert page_schema["default"] == 1

        page_size_schema = query_params["page_size"]["schema"]
        assert page_size_schema["type"] == "integer"
        assert page_size_schema["minimum"] == 1
        assert page_size_schema["maximum"] == 100
        assert page_size_schema["default"] == 20

        keyword_schema = query_params["keyword"]["schema"]
        assert keyword_schema["type"] == "string"
        assert keyword_schema["default"] == ""

    platform_query = {
        parameter["name"]: parameter
        for parameter in schema["paths"]["/api/v1/platform/users"]["get"]["parameters"]
        if parameter["in"] == "query"
    }
    assert platform_query["role"]["schema"]["anyOf"] == [
        {"enum": ["PLATFORM_ADMIN", "TENANT_ADMIN", "TENANT_USER", "USER"], "type": "string"},
        {"type": "null"},
    ]
    assert platform_query["status"]["schema"]["anyOf"] == [
        {"enum": ["ACTIVE", "DISABLED"], "type": "string"},
        {"type": "null"},
    ]
    assert platform_query["tenant_id"]["schema"]["anyOf"] == [
        {"type": "string", "format": "uuid"},
        {"type": "null"},
    ]


def test_split_schema_modules_are_importable():
    """拆分后的每个 schemas 模块可独立导入，并暴露其负责的模型与公共类型。

    输入：无；使用 importlib.import_module 导入 common/tenant/user/auth/requests 五个模块。
    输出：无；断言各模块拥有对应职责的类与类型，auth 只保留响应模型，请求模型集中在 requests。
    抛出：断言不满足时抛出 AssertionError。
    """
    common = import_module("backend.api.schemas.common")
    tenant = import_module("backend.api.schemas.tenant")
    user = import_module("backend.api.schemas.user")
    auth = import_module("backend.api.schemas.auth")
    requests = import_module("backend.api.schemas.requests")

    for name in (
        "RequestBody",
        "Page",
        "ErrorResponse",
        "Name",
        "Email",
        "InviteCode",
        "Role",
        "Status",
        "TenantRole",
    ):
        assert hasattr(common, name), name
    for name in (
        "InviteCodePublic",
        "TenantSummary",
        "TenantPublic",
        "PlatformTenant",
        "MemberPublic",
        "MemberPublicPage",
        "PlatformTenantPage",
    ):
        assert hasattr(tenant, name), name
    for name in ("UserPublic", "UserPublicPage"):
        assert hasattr(user, name), name
    for name in ("AuthResponse", "TokenResponse"):
        assert hasattr(auth, name), name
    for name in (
        "Login",
        "LoginRequest",
        "Register",
        "JoinTenant",
        "EditProfile",
        "ChangePassword",
        "TenantName",
        "SetStatus",
        "SetRole",
        "PaginationQuery",
        "TenantListRequest",
        "PlatformUserListRequest",
        "MemberListQuery",
        "ListMembersRequest",
        "SetTenantStatusRequest",
        "SetUserStatusRequest",
        "SetMemberRoleRequest",
        "RenameTenantRequest",
        "GetInviteCodeRequest",
        "ResetInviteCodeRequest",
        "RemoveMemberRequest",
    ):
        assert hasattr(requests, name), name

    # 请求模型与租户/平台/成员模型已迁出 auth 模块；UserPublic 仅作为 AuthResponse 的依赖导入。
    for name in (
        "Login",
        "LoginRequest",
        "Register",
        "JoinTenant",
        "EditProfile",
        "ChangePassword",
        "TenantName",
        "SetStatus",
        "SetRole",
        "InviteCodePublic",
        "TenantSummary",
        "TenantPublic",
        "PlatformTenant",
        "MemberPublic",
        "MemberPublicPage",
        "PlatformTenantPage",
    ):
        assert not hasattr(auth, name), name
    for name in ("TenantName", "SetStatus", "SetRole"):
        assert not hasattr(tenant, name), name


def test_schema_package_exports_common_models():
    """schemas 包入口统一导出全部常用模型、公共类型与统一请求模型。

    输入：无；导入 backend.api.schemas 并遍历其 __all__。
    输出：无；断言 __all__ 中每个名称都可通过包属性访问，且关键模型为对应类对象。
    抛出：断言不满足时抛出 AssertionError。
    """
    package = import_module("backend.api.schemas")
    assert "Login" in package.__all__ and "Page" in package.__all__
    for name in package.__all__:
        assert hasattr(package, name), name
    assert package.Login is Login
    assert package.Page is Page
    assert package.TenantListRequest is TenantListRequest
    assert package.AuthResponse is AuthResponse


def test_schema_modules_import_without_cycles_in_fresh_interpreter():
    """全新 Python 解释器按依赖方向导入全部 schemas 模块与 backend.main 时无循环导入错误。

    输入：无；以仓库根目录为工作目录启动子进程执行 import 序列。
    输出：无；断言子进程返回码为 0；失败时断言消息包含子进程 stderr。
    抛出：断言不满足时抛出 AssertionError。
    """
    modules = (
        "backend.api.schemas.common",
        "backend.api.schemas.tenant",
        "backend.api.schemas.user",
        "backend.api.schemas.auth",
        "backend.api.schemas.requests",
        "backend.api.schemas",
        "backend.main",
    )
    script = "; ".join(f"import {name}" for name in modules)
    repository_root = Path(__file__).resolve().parents[2]
    completed = subprocess.run(
        [sys.executable, "-c", script],
        cwd=repository_root,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert completed.returncode == 0, completed.stderr
