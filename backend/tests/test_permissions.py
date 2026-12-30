"""四角色权限矩阵与业务边界验收测试。

覆盖平台接口仅平台管理员可用、认证接口的角色矩阵、受保护接口必须认证，
以及平台管理员/停用租户成员访问租户业务接口（若已存在）的边界行为。
当代码尚未提供业务接口时，相关两个用例按设计跳过。
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from backend.main import app
from backend.tests.support import (
    assert_error,
    assert_user_profile,
    create_tenant,
    plain_user,
    tenant_admin,
    tenant_user,
)


@pytest.fixture()
def actors(client, root):
    """构造权限矩阵所需的两个租户与多角色账号。

    输入：client 与 root 夹具；创建租户 A/B 及各自管理员、成员与一个普通用户。
    输出：SimpleNamespace，包含 root、tenant_a、tenant_b、a_admin、a_user、
    a_user2、b_admin、b_user、plain 的会话或租户对象；全部数据位于用例级
    内存库，由 env 夹具统一清理。
    """
    headers = root["headers"]
    tenant_a = create_tenant(client, headers, "Permission A")
    tenant_b = create_tenant(client, headers, "Permission B")
    return SimpleNamespace(
        root=root,
        tenant_a=tenant_a,
        tenant_b=tenant_b,
        a_admin=tenant_admin(client, headers, tenant_a, "perm.a.admin@test.com"),
        a_user=tenant_user(client, tenant_a, "perm.a.user@test.com", "Perm A User"),
        a_user2=tenant_user(client, tenant_a, "perm.a.user2@test.com", "Perm A User Two"),
        b_admin=tenant_admin(client, headers, tenant_b, "perm.b.admin@test.com"),
        b_user=tenant_user(client, tenant_b, "perm.b.user@test.com", "Perm B User"),
        plain=plain_user(client, "perm.plain@test.com", "Perm Plain"),
    )


def _send(client, method: str, path: str, headers: dict | None = None, body=None):
    """按指定 HTTP 方法发送请求，按需附带认证头与 JSON 请求体。

    输入：client（TestClient）；method（str），如 get/post/patch/delete；
    path（str），请求路径；headers（dict | None），None 时不传认证头；
    body（任意可 JSON 序列化值 | None），None 时不传请求体。
    输出：httpx.Response，直接调用 TestClient 对应方法得到的响应。
    """
    kwargs = {}
    if headers is not None:
        kwargs["headers"] = headers
    if body is not None:
        kwargs["json"] = body
    return getattr(client, method)(path, **kwargs)


# ---------------------------------------------------------------------------
# 平台接口仅平台管理员可用
# ---------------------------------------------------------------------------

PLATFORM_ENDPOINTS = [
    ("list-tenants", lambda a: ("get", "/api/v1/platform/tenants", None, (200,))),
    (
        "create-tenant",
        lambda a: (
            "post",
            "/api/v1/platform/tenants",
            {"name": "Matrix Denied Tenant"},
            (200, 201),
        ),
    ),
    (
        "tenant-status",
        lambda a: (
            "patch",
            f"/api/v1/platform/tenants/{a.tenant_a['id']}/status",
            {"status": "DISABLED"},
            (200,),
        ),
    ),
    ("list-users", lambda a: ("get", "/api/v1/platform/users", None, (200,))),
    (
        "user-status",
        lambda a: (
            "patch",
            f"/api/v1/platform/users/{a.plain['user']['id']}/status",
            {"status": "DISABLED"},
            (200,),
        ),
    ),
    (
        "user-role",
        lambda a: (
            "patch",
            f"/api/v1/platform/tenants/{a.tenant_a['id']}/users/{a.a_user['user']['id']}/role",
            {"role": "TENANT_ADMIN"},
            (200,),
        ),
    ),
]


@pytest.mark.parametrize(
    ("endpoint", "build"),
    PLATFORM_ENDPOINTS,
    ids=[name for name, _ in PLATFORM_ENDPOINTS],
)
def test_platform_endpoints_require_platform_admin(client, actors, endpoint, build):
    """全部平台管理接口仅平台管理员可调用，其他角色 403、未认证 401。

    输入：client 与 actors 夹具；endpoint/build 参数化为列表租户、创建租户、
    改租户状态、列表用户、改账号状态、任免租户角色六个接口及其请求构造器。
    输出：租户管理员、租户用户、跨租户管理员/成员与普通用户调用均 403
    FORBIDDEN；未认证调用 401 AUTHENTICATION_FAILED 且带 Bearer 质询；平台
    管理员调用返回预期的 200/201，证明拒绝来自角色而非请求错误。
    """
    method, path, body, expected = build(actors)

    # 租户管理员、租户用户、跨租户管理员和普通用户一律 403。
    for actor in (
        actors.a_admin,
        actors.a_user,
        actors.b_admin,
        actors.b_user,
        actors.plain,
    ):
        response = _send(client, method, path, actor["headers"], body)
        assert_error(response, 403, "FORBIDDEN")

    unauthenticated = _send(client, method, path, None, body)
    assert_error(unauthenticated, 401, "AUTHENTICATION_FAILED", www_authenticate=True)

    # 平台管理员成功，证明上述拒绝来自角色而不是路径或请求体错误。
    allowed = _send(client, method, path, actors.root["headers"], body)
    assert allowed.status_code in expected, allowed.text


# ---------------------------------------------------------------------------
# 认证接口的角色矩阵
# ---------------------------------------------------------------------------


def test_me_endpoints_allowed_for_all_roles(client, actors):
    """四种角色均可读取并修改自己的显示名，资料字段与角色/租户保持一致。

    输入：client 与 actors 夹具；平台管理员、普通用户、租户管理员、租户用户
    依次 GET 与 PATCH /auth/me（仅提交 display_name）。
    输出：两次请求均 200，用户资料字段与脱敏校验通过，角色与租户符合预期，
    PATCH 后显示名恰为新值。
    """
    for role, actor, tenant in (
        ("PLATFORM_ADMIN", actors.root, None),
        ("USER", actors.plain, None),
        ("TENANT_ADMIN", actors.a_admin, actors.tenant_a),
        ("TENANT_USER", actors.a_user, actors.tenant_a),
    ):
        read = client.get("/api/v1/auth/me", headers=actor["headers"])
        assert read.status_code == 200, read.text
        assert_user_profile(read.json(), role, tenant=tenant)

        patched = client.patch(
            "/api/v1/auth/me",
            headers=actor["headers"],
            json={"display_name": f"{role} Matrix Name"},
        )
        assert patched.status_code == 200, patched.text
        assert_user_profile(patched.json(), role, tenant=tenant)
        assert patched.json()["display_name"] == f"{role} Matrix Name"


def test_join_tenant_allowed_only_for_plain_user(client, actors):
    """加入租户接口只允许普通用户成功，其他角色均 403 且角色不变。

    输入：client 与 actors 夹具；平台管理员、两租户的租户管理员与租户用户共 5 个
    非普通用户尝试加入，随后普通用户凭租户 B 邀请码加入。
    输出：5 次非法角色调用均 403 FORBIDDEN；之后平台管理员/管理员/成员的角色
    与成员租户保持原值；普通用户加入 200，角色 TENANT_USER 且归属租户 B。
    """
    for actor in (
        actors.root,
        actors.a_admin,
        actors.a_user,
        actors.b_admin,
        actors.b_user,
    ):
        response = client.post(
            "/api/v1/auth/join-tenant",
            headers=actor["headers"],
            json={"invite_code": actors.tenant_a["invite_code"]},
        )
        assert_error(response, 403, "FORBIDDEN")

    assert client.get("/api/v1/auth/me", headers=actors.root["headers"]).json()["role"] == "PLATFORM_ADMIN"
    assert client.get("/api/v1/auth/me", headers=actors.a_admin["headers"]).json()["role"] == "TENANT_ADMIN"
    assert client.get("/api/v1/auth/me", headers=actors.a_user["headers"]).json()["role"] == "TENANT_USER"
    assert (
        client.get("/api/v1/auth/me", headers=actors.a_user["headers"]).json()["tenant"]["id"]
        == actors.tenant_a["id"]
    )

    joined = client.post(
        "/api/v1/auth/join-tenant",
        headers=actors.plain["headers"],
        json={"invite_code": actors.tenant_b["invite_code"]},
    )
    assert joined.status_code == 200, joined.text
    assert joined.json()["user"]["role"] == "TENANT_USER"
    assert joined.json()["user"]["tenant"]["id"] == actors.tenant_b["id"]


def test_leave_tenant_allowed_only_for_tenant_user(client, actors):
    """退出接口只允许租户用户成功，其他角色 403 且不受影响；成员退出后变为普通用户。

    输入：client 与 actors 夹具；平台管理员、租户管理员、普通用户先尝试退出；
    两租户的 TENANT_USER 再各调用一次退出。
    输出：前三种角色 403 FORBIDDEN 且 /auth/me 仍 200；两名成员退出 200，
    返回用户角色 USER、无租户且 ID 不变。
    """
    for actor in (actors.root, actors.a_admin, actors.plain):
        response = client.post("/api/v1/auth/leave-tenant", headers=actor["headers"])
        assert_error(response, 403, "FORBIDDEN")
        assert client.get("/api/v1/auth/me", headers=actor["headers"]).status_code == 200

    for actor, tenant in ((actors.a_user, actors.tenant_a), (actors.b_user, actors.tenant_b)):
        before = client.get("/api/v1/auth/me", headers=actor["headers"]).json()
        assert before["role"] == "TENANT_USER"
        assert before["tenant"]["id"] == tenant["id"]
        response = client.post("/api/v1/auth/leave-tenant", headers=actor["headers"])
        assert response.status_code == 200, response.text
        assert response.json()["user"]["role"] == "USER"
        assert response.json()["user"]["tenant"] is None
        assert response.json()["user"]["id"] == before["id"]


# ---------------------------------------------------------------------------
# 未认证访问与业务边界
# ---------------------------------------------------------------------------


def test_protected_endpoints_require_authentication(client, actors):
    """所有受保护接口在未认证时统一返回 401，且不产生副作用。

    输入：client 与 actors 夹具；不带认证头依次调用 /auth/me 读写、改密、加入/
    退出租户、改租户名、读取/重置邀请码、成员列表与移除成员共 10 个接口。
    输出：每次均 401 AUTHENTICATION_FAILED 且带 Bearer 质询；之后验证租户邀请码
    未变、成员角色与租户归属未变。
    """
    a = actors.tenant_a
    calls = [
        ("get", "/api/v1/auth/me", None),
        ("patch", "/api/v1/auth/me", {"display_name": "Anonymous"}),
        (
            "post",
            "/api/v1/auth/change-password",
            {"old_password": "password", "new_password": "new-password"},
        ),
        ("post", "/api/v1/auth/join-tenant", {"invite_code": a["invite_code"]}),
        ("post", "/api/v1/auth/leave-tenant", None),
        ("patch", f"/api/v1/tenants/{a['id']}", {"name": "Anonymous Tenant"}),
        ("get", f"/api/v1/tenants/{a['id']}/invite-code", None),
        ("post", f"/api/v1/tenants/{a['id']}/invite-code/reset", None),
        ("get", f"/api/v1/tenants/{a['id']}/users", None),
        (
            "delete",
            f"/api/v1/tenants/{a['id']}/users/{actors.a_user['user']['id']}/membership",
            None,
        ),
    ]
    for method, path, body in calls:
        response = _send(client, method, path, None, body)
        assert_error(response, 401, "AUTHENTICATION_FAILED", www_authenticate=True)

    # 未认证调用没有产生任何副作用。
    assert (
        client.get(
            f"/api/v1/tenants/{a['id']}/invite-code", headers=actors.root["headers"]
        ).json()["invite_code"]
        == a["invite_code"]
    )
    me = client.get("/api/v1/auth/me", headers=actors.a_user["headers"])
    assert me.status_code == 200, me.text
    assert me.json()["role"] == "TENANT_USER"
    assert me.json()["tenant"]["id"] == a["id"]


CORE_PREFIXES = (
    "/api/v1/auth",
    "/api/v1/platform",
    "/api/v1/tenants",
    "/api/v1/openapi",
    "/api/v1/docs",
    "/api/v1/redoc",
)
BUSINESS_HINTS = (
    "agent",
    "incident",
    "knowledge",
    "approval",
    "article",
    "document",
    "kb",
)


def _business_get_routes() -> list[str]:
    """发现当前已注册、无需路径参数的租户业务 GET 路由。

    输入：无，读取全局 FastAPI app.routes。
    输出：list[str]，排序后的路径列表；仅包含 /api/v1 前缀、GET 方法、路径不含
    路径参数、不属于 CORE_PREFIXES 且命中 BUSINESS_HINTS 的路由；当前未提供
    业务接口时返回空列表。
    """
    paths = set()
    for route in app.routes:
        path = getattr(route, "path", "")
        methods = getattr(route, "methods", None) or set()
        if "GET" not in methods or "{" in path:
            continue
        if not path.startswith("/api/v1/"):
            continue
        if path.startswith(CORE_PREFIXES):
            continue
        if any(hint in path.lower() for hint in BUSINESS_HINTS):
            paths.add(path)
    return sorted(paths)


def test_platform_admin_cannot_access_tenant_business_endpoints_if_present(client, actors):
    """若已注册租户业务 GET 接口，平台管理员访问它们应被拒绝为 403。

    输入：client 与 actors 夹具；通过 _business_get_routes 发现可探测路径，并以
    平台管理员请求头访问每个路径；无路径时 pytest.skip。
    输出：每个业务接口返回 403 FORBIDDEN（统一错误格式）。
    """
    paths = _business_get_routes()
    if not paths:
        pytest.skip("当前代码尚未提供 Agent/事故/知识库/审批等租户业务接口")
    for path in paths:
        response = client.get(path, headers=actors.root["headers"])
        assert_error(response, 403, "FORBIDDEN")


def test_disabled_tenant_member_cannot_access_tenant_business_endpoints_if_present(client, actors):
    """若已注册租户业务 GET 接口，停用租户的成员访问它们应返回 403 TENANT_DISABLED。

    输入：client 与 actors 夹具；发现业务路径后停用租户 A，再以租户 A 成员请求
    每个路径；无路径时 pytest.skip。
    输出：停用租户接口返回 200；每个业务接口均返回 403 且 code=TENANT_DISABLED。
    """
    paths = _business_get_routes()
    if not paths:
        pytest.skip("当前代码尚未提供 Agent/事故/知识库/审批等租户业务接口")
    disable = client.patch(
        f"/api/v1/platform/tenants/{actors.tenant_a['id']}/status",
        headers=actors.root["headers"],
        json={"status": "DISABLED"},
    )
    assert disable.status_code == 200, disable.text
    for path in paths:
        response = client.get(path, headers=actors.a_user["headers"])
        assert_error(response, 403, "TENANT_DISABLED")
