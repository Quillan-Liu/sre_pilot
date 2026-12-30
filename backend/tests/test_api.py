"""通用错误契约与旧管理接口移除的验收测试。

覆盖 401/404/405/422 的统一错误格式、校验错误不回显提交值，以及旧用户管理
入口完全下线且不产生副作用。所有用例使用 conftest 提供的隔离内存库。
"""

from __future__ import annotations

from backend.tests.support import (
    assert_error,
    create_tenant,
    login_session,
    tenant_admin,
    tenant_user,
)


def test_missing_or_invalid_token_returns_401_with_bearer_challenge(client):
    """缺失或非法凭证访问受保护接口必须返回统一的 401 与 Bearer 质询。

    输入：client（TestClient）；分别不带 Authorization、携带非法令牌、三段式伪造
    令牌与 Basic 认证头访问 GET /api/v1/auth/me。
    输出：每次响应断言状态码 401、code=AUTHENTICATION_FAILED、响应头
    www-authenticate=Bearer，且响应文本不得出现 password。
    """
    headers_list = [
        {},
        {"Authorization": "Bearer not-a-token"},
        {"Authorization": "Bearer a.b.c"},
        {"Authorization": "Basic dXNlcjpwYXNz"},
    ]
    for headers in headers_list:
        response = client.get("/api/v1/auth/me", headers=headers)
        assert_error(response, 401, "AUTHENTICATION_FAILED", www_authenticate=True)
        assert "password" not in response.text.lower()


def test_validation_error_does_not_echo_submitted_values(client):
    """校验错误响应使用固定文案，不回显提交字段名/值或堆栈信息。

    输入：client（TestClient）；向登录接口提交包含额外 role 字段且缺少密码校验
    路径的 JSON，其中 password 含可识别字符串。
    输出：断言 422、code=VALIDATION_ERROR，响应体恰为固定 code/message，且
    提交的密码、角色值与 traceback 均不出现在响应文本中。
    """
    payload = {
        "email": "demo@test.com",
        "password": "never-echo-this",
        "role": "PLATFORM_ADMIN",
    }
    response = client.post("/api/v1/auth/login", json=payload)
    body = assert_error(response, 422, "VALIDATION_ERROR")
    assert body == {"code": "VALIDATION_ERROR", "message": "参数不合法"}
    assert "never-echo-this" not in response.text
    assert "PLATFORM_ADMIN" not in response.text
    assert "traceback" not in response.text.lower()


def test_missing_required_field_returns_validation_error(client):
    """缺少必填字段时返回固定文案的 422 校验错误。

    输入：client（TestClient）；向登录接口仅提交 email，缺少 password。
    输出：断言 422、code=VALIDATION_ERROR，响应体恰为固定 code/message，
    且不回显任何提交内容。
    """
    response = client.post("/api/v1/auth/login", json={"email": "demo@test.com"})
    body = assert_error(response, 422, "VALIDATION_ERROR")
    assert body == {"code": "VALIDATION_ERROR", "message": "参数不合法"}
    assert "never-echo" not in response.text


def _assert_fixed_validation_error(response, forbidden_texts):
    """断言响应为固定文案的 422 校验错误，且不包含禁止出现的文本。

    输入：response（httpx.Response），待检查响应；forbidden_texts（Iterable[str]），
    不得出现在响应的 message 或完整文本中的字段名/值。
    输出：None；状态码、code、固定响应体任一不符，或命中 forbidden_texts 时
    抛出 AssertionError。
    """
    body = assert_error(response, 422, "VALIDATION_ERROR")
    assert body == {"code": "VALIDATION_ERROR", "message": "参数不合法"}
    for text in forbidden_texts:
        assert text not in body["message"], (text, body)
        assert text not in response.text, (text, response.text)


def test_validation_errors_use_fixed_message_without_field_names_or_values(client, root):
    """各类 422 校验错误统一返回固定文案，不泄漏字段名、提交值或额外字段内容。

    输入：client 与 root 夹具；依次触发登录缺字段、创建租户额外字段、租户名过短、
    修改本人资料额外字段及租户状态非法值。
    输出：每个响应都断言 422、code=VALIDATION_ERROR、响应体为固定
    {"code": "VALIDATION_ERROR", "message": "参数不合法"}，且不出现相应的
    字段名、提交值、额外字段名/值。
    """
    headers = root["headers"]

    # 缺必填字段：不得回显已有字段名/值或缺失字段名。
    missing = client.post(
        "/api/v1/auth/login",
        json={"email": "missing.password@test.com"},
    )
    _assert_fixed_validation_error(
        missing,
        ("email", "missing.password@test.com", "password"),
    )

    # 额外字段：admin_email/status 等自选字段名和值都不得出现在 422 响应中。
    extra = client.post(
        "/api/v1/platform/tenants",
        headers=headers,
        json={
            "name": "Valid Extra Tenant",
            "admin_email": "leak@example.test",
            "status": "DISABLED",
        },
    )
    _assert_fixed_validation_error(
        extra,
        (
            "name",
            "Valid Extra Tenant",
            "admin_email",
            "leak@example.test",
            "status",
            "DISABLED",
        ),
    )

    # 非法值：字段名和非法值均不得回显。
    invalid = client.post(
        "/api/v1/platform/tenants",
        headers=headers,
        json={"name": "z"},
    )
    _assert_fixed_validation_error(invalid, ("name", "z"))

    # 其他管理/本人资料接口同样使用固定文案。
    profile = client.patch(
        "/api/v1/auth/me",
        headers=headers,
        json={"display_name": "Valid Display", "role": "PLATFORM_ADMIN"},
    )
    _assert_fixed_validation_error(
        profile,
        ("display_name", "Valid Display", "role", "PLATFORM_ADMIN"),
    )

    tenant = create_tenant(client, headers, "Validation Status Tenant")
    invalid_status = client.patch(
        f"/api/v1/platform/tenants/{tenant['id']}/status",
        headers=headers,
        json={"status": "PAUSED"},
    )
    _assert_fixed_validation_error(invalid_status, ("status", "PAUSED"))


def test_method_not_allowed_keeps_error_shape_and_allow_header(client):
    """方法不允许时仍返回统一错误格式，并保留 Allow 响应头。

    输入：client（TestClient）；以 GET 访问仅支持 POST 的登录接口。
    输出：断言 405 且响应体符合统一错误格式，Allow 头包含 POST。
    """
    response = client.get("/api/v1/auth/login")
    assert_error(response, 405)
    assert "POST" in response.headers.get("allow", "")


def test_unknown_route_uses_unified_error_shape(client):
    """未知路由返回统一错误格式的 404。

    输入：client（TestClient）；访问不存在的 /api/v1 路径。
    输出：断言 404 且响应体仅含非空 code/message。
    """
    response = client.get("/api/v1/definitely-not-a-real-route")
    assert_error(response, 404)


def test_old_user_management_endpoints_are_not_exposed(client, root):
    """旧的代建账号、改成员、代重置密码、旧邀请码与旧用户列表必须全部下线。

    输入：client 与 root 夹具；先创建租户、管理员与目标成员，然后分别以平台
    管理员和租户管理员身份调用五个旧入口（POST /users、PATCH /users/{id}、
    POST /users/{id}/reset-password、GET /users/invite-code、GET /users）。
    输出：所有旧入口返回 404 或 405；目标成员仍可用原密码登录且显示名/角色
    不变；平台用户列表按该次尝试新建的邮箱查询总数为 0，证明无副作用。
    """
    platform_headers = root["headers"]
    tenant = create_tenant(client, platform_headers, "Legacy Tenant")
    admin = tenant_admin(client, platform_headers, tenant, "legacy.admin@test.com")
    target = tenant_user(
        client, tenant, "legacy.target@test.com", "Legacy Target", password="password"
    )
    target_id = target["user"]["id"]

    calls = [
        (
            "post",
            "/api/v1/users",
            {
                "email": "legacy.new@test.com",
                "display_name": "New Legacy",
                "password": "password",
                "role": "TENANT_USER",
            },
        ),
        ("patch", f"/api/v1/users/{target_id}", {"display_name": "Changed By Legacy"}),
        ("post", f"/api/v1/users/{target_id}/reset-password", {"new_password": "new-password"}),
        ("get", "/api/v1/users/invite-code", None),
        ("get", "/api/v1/users", None),
    ]

    for caller in (platform_headers, admin["headers"]):
        for method, path, body in calls:
            kwargs = {"headers": caller}
            if body is not None:
                kwargs["json"] = body
            response = getattr(client, method)(path, **kwargs)
            assert response.status_code in (404, 405), (
                path,
                caller is platform_headers,
                response.status_code,
                response.text,
            )

    # 旧入口不得产生任何副作用：目标账号密码与显示名保持原样，没有新建账号。
    again = login_session(client, "legacy.target@test.com", "password")
    assert again["user"]["display_name"] == "Legacy Target"
    assert again["user"]["role"] == "TENANT_USER"
    all_users = client.get(
        "/api/v1/platform/users",
        headers=platform_headers,
        params={"keyword": "legacy.new@test.com"},
    )
    assert all_users.status_code == 200, all_users.text
    assert all_users.json()["total"] == 0
