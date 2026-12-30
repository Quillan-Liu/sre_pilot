"""验收测试共享的 API 辅助函数，只描述文档中的目标契约。

提供测试账号常量、字段集合契约、错误格式断言、登录/注册/租户/成员辅助函数。
所有函数只通过 HTTP 接口与断言工作，不直接改写数据库。
"""

from __future__ import annotations

import re

ROOT_EMAIL = "root@test.com"
ROOT_PASSWORD = "password"
TEST_JWT_SECRET = "test-only-jwt-secret-" + "x" * 64
INVITE_CODE_RE = re.compile(r"^[A-Za-z0-9_-]{22}$")
OMITTED = object()

REQUIRED_PROFILE_KEYS = {
    "id",
    "email",
    "display_name",
    "role",
    "status",
    "tenant",
    "last_login_at",
    "created_at",
}
SENSITIVE_KEYS = {
    "password_hash",
    "password",
    "token_version",
    "invite_code",
    "hashed_password",
}
REQUIRED_TENANT_KEYS = {"id", "name", "status"}
REQUIRED_MEMBER_KEYS = {"id", "display_name", "role", "status"}


def bearer(token: str) -> dict[str, str]:
    """返回携带 Bearer 令牌的请求头。

    输入：token（str），JWT 字符串。
    输出：dict[str, str]，形如 {"Authorization": "Bearer <token>"}。
    """
    return {"Authorization": f"Bearer {token}"}


def assert_error(response, status: int, code: str | None = None, *, www_authenticate: bool = False):
    """校验统一错误格式，可选校验业务码及 401 的 WWW-Authenticate 头。

    输入：response（httpx.Response），接口响应；status（int），期望 HTTP 状态码；
    code（str | None），不为 None 时要求响应 code 等于该值；www_authenticate
    （bool），为 True 时要求响应头 www-authenticate 恰为 Bearer。
    输出：dict，已校验的错误响应体，仅含非空字符串 code 与 message。
    异常：任一断言不满足时抛出 AssertionError，并附带响应文本或响应体。
    """
    assert response.status_code == status, response.text
    body = response.json()
    assert isinstance(body, dict), body
    assert set(body) == {"code", "message"}, body
    assert isinstance(body["code"], str) and body["code"], body
    assert isinstance(body["message"], str) and body["message"], body
    if code is not None:
        assert body["code"] == code, body
    if www_authenticate:
        assert response.headers.get("www-authenticate") == "Bearer"
    return body


def assert_no_sensitive_keys(payload) -> None:
    """断言序列化后的对象不含密码哈希、令牌版本或邀请码字段。

    输入：payload（任意 JSON 可序列化值），递归检查 dict 键与 list 元素。
    输出：None；发现 SENSITIVE_KEYS 中任一键时抛出 AssertionError。
    """
    if isinstance(payload, dict):
        assert not (SENSITIVE_KEYS & set(payload)), payload
        for value in payload.values():
            assert_no_sensitive_keys(value)
    elif isinstance(payload, list):
        for item in payload:
            assert_no_sensitive_keys(item)


def assert_user_profile(user: dict, role: str | None = None, *, tenant=OMITTED) -> None:
    """校验本人资料/用户摘要的字段集合与脱敏要求。

    输入：user（dict），接口返回的用户对象；role（str | None），不为 None 时
    要求 role 字段等于该值；tenant，默认 OMITTED 表示不校验租户，None 表示要求
    tenant 为 None，dict 或字符串表示要求 tenant 存在且 id 匹配（dict 取 id，
    其他取 str）。
    输出：None；缺少必需字段、泄漏敏感字段或租户/角色不符时抛出 AssertionError。
    """
    assert REQUIRED_PROFILE_KEYS <= set(user), user
    assert_no_sensitive_keys(user)
    if role is not None:
        assert user["role"] == role, user
    if tenant is not OMITTED:
        if tenant is None:
            assert user["tenant"] is None, user
        else:
            assert user["tenant"] is not None, user
            assert set(user["tenant"]) == REQUIRED_TENANT_KEYS, user["tenant"]
            expected_id = tenant["id"] if isinstance(tenant, dict) else str(tenant)
            assert user["tenant"]["id"] == expected_id, user["tenant"]


def login(client, email: str, password: str = ROOT_PASSWORD):
    """调用登录接口并返回原始响应。

    输入：client（TestClient），测试客户端；email（str），登录邮箱（可含首尾空白）；
    password（str），明文密码，默认 ROOT_PASSWORD。
    输出：httpx.Response，POST /api/v1/auth/login 的未断言响应。
    """
    return client.post("/api/v1/auth/login", json={"email": email, "password": password})


def login_session(client, email: str, password: str = ROOT_PASSWORD) -> dict:
    """登录成功后返回 token、user 及可直接使用的请求头。

    输入：client（TestClient）；email（str）；password（str），默认 ROOT_PASSWORD。
    输出：dict，键为 token、user、headers；断言状态码 200、响应含 token/user
    且 user 无敏感字段，失败时抛出 AssertionError。
    """
    response = login(client, email, password)
    assert response.status_code == 200, response.text
    data = response.json()
    assert "token" in data and "user" in data, data
    assert_no_sensitive_keys(data["user"])
    return {"token": data["token"], "user": data["user"], "headers": bearer(data["token"])}


def register(
    client,
    email: str,
    display_name: str = "Test User",
    password: str = ROOT_PASSWORD,
    invite_code=OMITTED,
):
    """调用注册接口；invite_code 使用 OMITTED 时完全不提交该字段。

    输入：client（TestClient）；email、display_name（默认 "Test User"）、
    password（默认 ROOT_PASSWORD）；invite_code，默认 OMITTED 表示提交体中不包含
    该键，否则原样加入 JSON（可为 None/空串/字符串）。
    输出：httpx.Response，POST /api/v1/auth/register 的未断言响应。
    """
    payload = {"email": email, "display_name": display_name, "password": password}
    if invite_code is not OMITTED:
        payload["invite_code"] = invite_code
    return client.post("/api/v1/auth/register", json=payload)


def register_ok(
    client,
    email: str,
    display_name: str = "Test User",
    password: str = ROOT_PASSWORD,
    invite_code=OMITTED,
):
    """注册成功后的会话对象。

    输入：参数同 register。
    输出：dict，包含 token、user、headers；断言状态码为 200/201、响应含
    token/user 且 user 无敏感字段，失败时抛出 AssertionError。
    """
    response = register(client, email, display_name, password, invite_code)
    assert response.status_code in (200, 201), response.text
    data = response.json()
    assert "token" in data and "user" in data, data
    assert_no_sensitive_keys(data["user"])
    return {"token": data["token"], "user": data["user"], "headers": bearer(data["token"])}


def create_tenant_response(client, platform_headers: dict, name: str):
    """提交仅含名称的创建租户请求并返回原始响应。

    输入：client（TestClient）；platform_headers（dict），平台管理员请求头；
    name（str），租户名称（允许首尾空白，由接口规范化）。
    输出：httpx.Response，POST /api/v1/platform/tenants 的未断言响应。
    """
    return client.post("/api/v1/platform/tenants", headers=platform_headers, json={"name": name})


def create_tenant(client, platform_headers: dict, name: str) -> dict:
    """创建租户并校验返回的邀请码格式。

    输入：client（TestClient）；platform_headers（dict）；name（str）。
    输出：dict，创建成功的租户对象；断言状态码 200/201、名称等于去空白后的
    name、状态为 ACTIVE、邀请码匹配 INVITE_CODE_RE，失败时抛出 AssertionError。
    """
    response = create_tenant_response(client, platform_headers, name)
    assert response.status_code in (200, 201), response.text
    tenant = response.json()
    assert tenant.get("name") == name.strip(), tenant
    assert tenant.get("status") == "ACTIVE", tenant
    assert INVITE_CODE_RE.match(tenant.get("invite_code", "")), tenant
    return tenant


def tenant_user(client, tenant: dict, email: str, display_name: str = "Tenant User", password: str = ROOT_PASSWORD) -> dict:
    """凭租户邀请码注册租户用户并返回会话。

    输入：client（TestClient）；tenant（dict），至少含 invite_code；email（str）；
    display_name（默认 "Tenant User"）；password（默认 ROOT_PASSWORD）。
    输出：dict，token/user/headers 会话对象；注册失败时由 register_ok 断言报错。
    """
    return register_ok(client, email, display_name, password, invite_code=tenant["invite_code"])


def appoint_admin(client, platform_headers: dict, tenant_id: str, user_id: str):
    """以平台管理员身份把已有成员任命为租户管理员。

    输入：client（TestClient）；platform_headers（dict）；tenant_id（str）；
    user_id（str）。
    输出：httpx.Response，PATCH 任命接口的未断言响应（请求体固定 role=TENANT_ADMIN）。
    """
    return client.patch(
        f"/api/v1/platform/tenants/{tenant_id}/users/{user_id}/role",
        headers=platform_headers,
        json={"role": "TENANT_ADMIN"},
    )


def tenant_admin(client, platform_headers: dict, tenant: dict, email: str, display_name: str = "Tenant Admin", password: str = ROOT_PASSWORD) -> dict:
    """创建成员、任命为管理员，并返回重新登录后的管理员会话。

    输入：client（TestClient）；platform_headers（dict）；tenant（dict）；email（str）；
    display_name（默认 "Tenant Admin"）；password（默认 ROOT_PASSWORD）。
    输出：dict，重新登录后的 token/user/headers；任命响应非 200 时抛出
    AssertionError（任命会使旧令牌失效，故必须重新登录）。
    """
    member = tenant_user(client, tenant, email, display_name, password)
    response = appoint_admin(client, platform_headers, tenant["id"], member["user"]["id"])
    assert response.status_code == 200, response.text
    return login_session(client, email, password)


def plain_user(client, email: str, display_name: str = "Plain User", password: str = ROOT_PASSWORD) -> dict:
    """注册无邀请码的普通用户并返回会话。

    输入：client（TestClient）；email（str）；display_name（默认 "Plain User"）；
    password（默认 ROOT_PASSWORD）。
    输出：dict，token/user/headers 会话对象；注册失败时由 register_ok 断言报错。
    """
    return register_ok(client, email, display_name, password)


def assert_member_summary(item: dict) -> None:
    """校验成员摘要只含文档列出的四个字段。

    输入：item（dict），租户成员列表中的单项。
    输出：None；字段集合必须恰为 REQUIRED_MEMBER_KEYS（id、display_name、role、
    status），否则抛出 AssertionError。
    """
    assert set(item) == REQUIRED_MEMBER_KEYS, item
