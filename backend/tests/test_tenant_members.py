"""共享租户与成员接口验收测试。

覆盖租户资料修改、邀请码读取/重置、成员列表权限/分页/关键词搜索、
停用租户下的管理能力以及移除成员关系。测试通过 HTTP 接口与 PostgreSQL
异步临时数据库验证契约，夹具 world 提供固定的两租户多角色基础数据。
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select, update

from backend.infra.models import User
from backend.tests.support import (
    INVITE_CODE_RE,
    assert_error,
    assert_member_summary,
    assert_no_sensitive_keys,
    assert_user_profile,
    bearer,
    create_tenant,
    login,
    login_session,
    plain_user,
    register,
    tenant_admin,
    tenant_user,
)


def _me(client, headers):
    """调用 GET /api/v1/auth/me 获取当前登录用户资料。

    输入：client（TestClient）；headers（dict），认证请求头。
    输出：httpx.Response，未断言的响应对象。
    """
    return client.get("/api/v1/auth/me", headers=headers)


async def _account_count(env, email: str) -> int:
    """统计临时库中指定邮箱的账号数量，用于验证失败请求未残留账号。

    输入：env（fixture），提供 session_factory；email（str），精确匹配的邮箱。
    输出：int，users 表中该邮箱的记录数。
    """
    async with env.session_factory() as db:
        return await db.scalar(
            select(func.count()).select_from(User).where(User.email == email)
        )


@pytest.fixture()
def world(client, root):
    """构造包含两个租户及管理员/成员/普通用户的基础测试数据。

    输入：client 与 root 夹具，用于创建租户、账号与登录会话。
    输出：SimpleNamespace，包含 root、tenant_a、tenant_b、a_admin、a_user、
    a_user2、b_admin、b_user、plain 及其会话/租户对象。
    清理：无额外状态，所有数据位于用例级 PostgreSQL 临时库，由 env/pg_env 夹具随
    用例结束删除；本夹具仅创建账号，不修改全局配置。
    """
    headers = root["headers"]
    tenant_a = create_tenant(client, headers, "Tenant Alpha")
    tenant_b = create_tenant(client, headers, "Tenant Beta")
    return SimpleNamespace(
        root=root,
        tenant_a=tenant_a,
        tenant_b=tenant_b,
        a_admin=tenant_admin(client, headers, tenant_a, "alpha.admin@test.com"),
        a_user=tenant_user(client, tenant_a, "alpha.user@test.com", "Alpha User"),
        a_user2=tenant_user(client, tenant_a, "alpha.user2@test.com", "Alpha User Two"),
        b_admin=tenant_admin(client, headers, tenant_b, "beta.admin@test.com"),
        b_user=tenant_user(client, tenant_b, "beta.user@test.com", "Beta User"),
        plain=plain_user(client, "plain.member@test.com", "Plain Member"),
    )


# ---------------------------------------------------------------------------
# 修改租户资料
# ---------------------------------------------------------------------------


def test_patch_tenant_name_permissions_and_no_extra_fields(client, world):
    """修改租户名称按角色与租户范围鉴权，且请求体只允许 name 字段。

    输入：client 与 world 夹具；依次以无权限成员/跨租户管理员/普通用户/跨租户
    用户、未认证请求尝试改名；再由平台管理员与本租户管理员合法改名；随后提交
    带 status/invite_code/admin_email/id/owner_id 的额外字段、非法名称与合法
    边界名称，并访问不存在的租户。
    输出：无权限 403 FORBIDDEN、跨租户 404 NOT_FOUND、未认证 401 且带 Bearer
    质询；所有失败尝试后名称/状态/租户总数不变；平台可改任意租户、本租户管理员
    可改本租户；额外字段与非法名称均 422 VALIDATION_ERROR；合法边界（2 与 100
    字符）返回 200；不存在的租户对平台与管理员均 404 NOT_FOUND。
    """
    tenant = world.tenant_a
    path = f"/api/v1/tenants/{tenant['id']}"
    count_before = client.get(
        "/api/v1/platform/tenants", headers=world.root["headers"]
    ).json()["total"]

    # 无权限和被限制的尝试先执行，随后确认名称/状态没有变化。
    denied = [
        (path, world.a_user["headers"], {"name": "User Renamed"}, 403),
        (path, world.b_admin["headers"], {"name": "Cross Tenant Renamed"}, 404),
        (path, world.plain["headers"], {"name": "Plain Renamed"}, 403),
        (
            f"/api/v1/tenants/{world.tenant_b['id']}",
            world.b_user["headers"],
            {"name": "Beta User Renamed"},
            403,
        ),
    ]
    for denied_path, headers, body, status in denied:
        response = client.patch(denied_path, headers=headers, json=body)
        assert_error(response, status, "FORBIDDEN" if status == 403 else "NOT_FOUND")
    unauthenticated = client.patch(path, json={"name": "Anonymous Renamed"})
    assert_error(unauthenticated, 401, "AUTHENTICATION_FAILED", www_authenticate=True)

    unchanged = client.get(
        "/api/v1/platform/tenants",
        headers=world.root["headers"],
        params={"keyword": "Tenant Alpha"},
    )
    assert unchanged.status_code == 200, unchanged.text
    assert unchanged.json()["total"] == 1
    assert unchanged.json()["items"][0]["name"] == "Tenant Alpha"
    for keyword in ("User Renamed", "Cross Tenant Renamed", "Plain Renamed", "Beta User Renamed"):
        listed = client.get(
            "/api/v1/platform/tenants",
            headers=world.root["headers"],
            params={"keyword": keyword},
        )
        assert listed.json()["total"] == 0, listed.text

    # 平台可修改任意租户，本租户管理员可修改本租户。
    platform_rename = client.patch(
        path, headers=world.root["headers"], json={"name": "  Platform Renamed  "}
    )
    assert platform_rename.status_code == 200, platform_rename.text
    assert platform_rename.json()["name"] == "Platform Renamed"
    assert platform_rename.json()["status"] == "ACTIVE"
    assert platform_rename.json()["id"] == tenant["id"]

    admin_rename = client.patch(
        path, headers=world.a_admin["headers"], json={"name": "Admin Renamed"}
    )
    assert admin_rename.status_code == 200, admin_rename.text
    assert admin_rename.json()["name"] == "Admin Renamed"

    own_b = client.patch(
        f"/api/v1/tenants/{world.tenant_b['id']}",
        headers=world.b_admin["headers"],
        json={"name": "Beta Admin Renamed"},
    )
    assert own_b.status_code == 200, own_b.text
    assert own_b.json()["name"] == "Beta Admin Renamed"

    platform_b = client.patch(
        f"/api/v1/tenants/{world.tenant_b['id']}",
        headers=world.root["headers"],
        json={"name": "Beta Platform Renamed"},
    )
    assert platform_b.status_code == 200, platform_b.text
    assert platform_b.json()["name"] == "Beta Platform Renamed"

    # 不允许借改名修改状态、邀请码或其他字段。
    forbidden_bodies = [
        {"name": "Should Not Apply", "status": "DISABLED"},
        {"status": "DISABLED"},
        {"name": "Should Not Apply", "invite_code": "B" * 22},
        {"name": "Should Not Apply", "admin_email": "injected@test.com"},
        {"name": "Should Not Apply", "id": str(uuid.uuid4())},
        {"name": "Should Not Apply", "owner_id": str(uuid.uuid4())},
    ]
    for body in forbidden_bodies:
        response = client.patch(path, headers=world.root["headers"], json=body)
        assert_error(response, 422, "VALIDATION_ERROR")

    for body in (
        {"name": ""},
        {"name": "   "},
        {"name": "a"},
        {"name": " a "},
        {"name": "x" * 101},
        {},
    ):
        response = client.patch(path, headers=world.a_admin["headers"], json=body)
        assert_error(response, 422, "VALIDATION_ERROR")

    current = client.get(
        "/api/v1/platform/tenants",
        headers=world.root["headers"],
        params={"keyword": "Admin Renamed"},
    )
    assert current.status_code == 200, current.text
    assert current.json()["total"] == 1
    assert current.json()["items"][0]["name"] == "Admin Renamed"
    assert current.json()["items"][0]["status"] == "ACTIVE"
    # 租户总数未因失败请求变化。
    assert (
        client.get("/api/v1/platform/tenants", headers=world.root["headers"]).json()["total"]
        == count_before
    )

    # 合法边界（2 与 100 个字符）。
    for value in ("AB", "y" * 100):
        response = client.patch(path, headers=world.a_admin["headers"], json={"name": value})
        assert response.status_code == 200, response.text
        assert response.json()["name"] == value

    for headers in (world.root["headers"], world.a_admin["headers"]):
        missing = client.patch(
            f"/api/v1/tenants/{uuid.uuid4()}", headers=headers, json={"name": "Missing Tenant"}
        )
        assert_error(missing, 404, "NOT_FOUND")


# ---------------------------------------------------------------------------
# 邀请码
# ---------------------------------------------------------------------------


def test_invite_code_read_permissions_and_shape(client, world):
    """读取邀请码仅限平台管理员与本租户管理员，响应体仅含 invite_code 且格式一致。

    输入：client 与 world 夹具；分别以平台管理员、本租户管理员、本租户成员、
    普通用户、跨租户成员/管理员及未认证访问邀请码接口，再验证其他租户管理员
    与平台管理员读取自己的目标租户，以及对不存在租户的请求。
    输出：平台与本租户管理员返回 200 且响应体恰为 {"invite_code": 原码}；本租户
    成员与普通用户 403 FORBIDDEN；跨租户路径 404 NOT_FOUND；未认证 401
    AUTHENTICATION_FAILED；不存在租户 404。
    """
    tenant = world.tenant_a
    path = f"/api/v1/tenants/{tenant['id']}/invite-code"

    for headers in (world.root["headers"], world.a_admin["headers"]):
        response = client.get(path, headers=headers)
        assert response.status_code == 200, response.text
        assert response.json() == {"invite_code": tenant["invite_code"]}

    assert_error(client.get(path, headers=world.a_user["headers"]), 403, "FORBIDDEN")
    assert_error(client.get(path, headers=world.plain["headers"]), 403, "FORBIDDEN")
    # 跨租户路径优先返回 404（即使该角色本来也无权读取邀请码）。
    assert_error(client.get(path, headers=world.b_user["headers"]), 404, "NOT_FOUND")
    assert_error(client.get(path, headers=world.b_admin["headers"]), 404, "NOT_FOUND")
    assert_error(client.get(path), 401, "AUTHENTICATION_FAILED", www_authenticate=True)

    own_b = client.get(
        f"/api/v1/tenants/{world.tenant_b['id']}/invite-code", headers=world.b_admin["headers"]
    )
    assert own_b.status_code == 200, own_b.text
    assert own_b.json() == {"invite_code": world.tenant_b["invite_code"]}

    by_platform_b = client.get(
        f"/api/v1/tenants/{world.tenant_b['id']}/invite-code", headers=world.root["headers"]
    )
    assert by_platform_b.status_code == 200, by_platform_b.text
    assert by_platform_b.json() == {"invite_code": world.tenant_b["invite_code"]}

    for headers in (world.root["headers"], world.a_admin["headers"]):
        missing = client.get(
            f"/api/v1/tenants/{uuid.uuid4()}/invite-code", headers=headers
        )
        assert_error(missing, 404, "NOT_FOUND")


@pytest.mark.anyio
async def test_reset_invite_code_invalidates_old_code_and_keeps_members(client, world, env):
    """重置邀请码会立即替换旧码，旧码失效但已有成员与令牌保持不变。

    输入：client、world、env 夹具；先以无权限/跨租户/未认证身份尝试重置并确认
    旧码未变；再由本租户管理员无请求体重置，验证旧码注册/加入失败、新码可用、
    已有成员资料不变；最后由平台管理员重置租户 B 与租户 A。
    输出：无权限 403、跨租户 404、未认证 401；重置返回 200 且响应体仅含
    invite_code、新码不同于旧码并符合格式；旧码注册 400 INVALID_INVITE_CODE 且
    无账号残留，旧码加入 400 且普通用户仍为 USER；新码可加入/注册；管理员与
    成员 /auth/me 角色与租户不变；平台重置任意租户均成功并更换邀请码。
    """
    tenant = world.tenant_a
    old_code = tenant["invite_code"]
    path = f"/api/v1/tenants/{tenant['id']}/invite-code/reset"

    # 无权调用者不能改变邀请码；跨租户的租户用户同样得到 404。
    for headers in (world.a_user["headers"], world.plain["headers"]):
        assert_error(client.post(path, headers=headers), 403, "FORBIDDEN")
    assert_error(client.post(path, headers=world.b_user["headers"]), 404, "NOT_FOUND")
    assert_error(client.post(path, headers=world.b_admin["headers"]), 404, "NOT_FOUND")
    assert_error(client.post(path), 401, "AUTHENTICATION_FAILED", www_authenticate=True)
    assert (
        client.get(
            f"/api/v1/tenants/{tenant['id']}/invite-code", headers=world.a_admin["headers"]
        ).json()["invite_code"]
        == old_code
    )

    # 本租户管理员无请求体重置。
    reset = client.post(path, headers=world.a_admin["headers"])
    assert reset.status_code == 200, reset.text
    body = reset.json()
    assert set(body) == {"invite_code"}
    new_code = body["invite_code"]
    assert new_code != old_code
    assert INVITE_CODE_RE.match(new_code)
    assert (
        client.get(
            f"/api/v1/tenants/{tenant['id']}/invite-code", headers=world.a_admin["headers"]
        ).json()["invite_code"]
        == new_code
    )

    # 已有成员不受影响：令牌、角色、归属保持不变。
    for actor, role in ((world.a_admin, "TENANT_ADMIN"), (world.a_user, "TENANT_USER")):
        me = _me(client, actor["headers"])
        assert me.status_code == 200, me.text
        assert me.json()["role"] == role
        assert me.json()["tenant"]["id"] == tenant["id"]
        assert me.json()["tenant"]["name"] == tenant["name"]

    # 旧码注册失败且不残留账号。
    old_register = register(
        client, "old.reset.code@test.com", "Old Reset Code", "password", invite_code=old_code
    )
    assert_error(old_register, 400, "INVALID_INVITE_CODE")
    assert await _account_count(env, "old.reset.code@test.com") == 0

    # 旧码加入失败，普通用户保持普通用户且令牌仍有效。
    old_join = client.post(
        "/api/v1/auth/join-tenant",
        headers=world.plain["headers"],
        json={"invite_code": old_code},
    )
    assert_error(old_join, 400, "INVALID_INVITE_CODE")
    still_plain = _me(client, world.plain["headers"])
    assert still_plain.status_code == 200, still_plain.text
    assert still_plain.json()["role"] == "USER"
    assert still_plain.json()["tenant"] is None

    # 新码可加入，新码可注册。
    new_join = client.post(
        "/api/v1/auth/join-tenant",
        headers=world.plain["headers"],
        json={"invite_code": new_code},
    )
    assert new_join.status_code == 200, new_join.text
    assert new_join.json()["user"]["role"] == "TENANT_USER"
    assert new_join.json()["user"]["tenant"]["id"] == tenant["id"]

    new_register = register(
        client, "new.reset.code@test.com", "New Reset Code", "password", invite_code=new_code
    )
    assert new_register.status_code in (200, 201), new_register.text
    assert new_register.json()["user"]["role"] == "TENANT_USER"

    # 平台可重置任意租户的邀请码，同样无请求体可用。
    old_b = world.tenant_b["invite_code"]
    platform_reset = client.post(
        f"/api/v1/tenants/{world.tenant_b['id']}/invite-code/reset",
        headers=world.root["headers"],
    )
    assert platform_reset.status_code == 200, platform_reset.text
    assert platform_reset.json()["invite_code"] != old_b
    assert INVITE_CODE_RE.match(platform_reset.json()["invite_code"])

    # 平台重置 A 也可行。
    second_platform_reset = client.post(path, headers=world.root["headers"])
    assert second_platform_reset.status_code == 200, second_platform_reset.text
    assert second_platform_reset.json()["invite_code"] != new_code


# ---------------------------------------------------------------------------
# 成员列表
# ---------------------------------------------------------------------------


def test_member_list_permissions_and_summary_fields(client, world):
    """成员列表按角色与租户范围鉴权，返回最小摘要字段且不泄漏邮箱/邀请码/敏感字段。

    输入：client 与 world 夹具；平台、管理员与成员分别查询租户 A 名单，跨租户
    与普通用户/未认证尝试，其他租户成员查询自己的名单，最后停用一名成员后再查。
    输出：平台查询 total=3、默认 page=1/page_size=20、成员摘要恰含四字段且角色
    为 TENANT_ADMIN/TENANT_USER、无敏感字段/邀请码/邮箱/密码文本；本租户管理员
    与成员可查询相同名单；跨租户 404、普通用户 403、未认证 401；其他租户成员
    可查自己的 2 人名单；停用后名单仍含该成员但状态为 DISABLED、角色不变。
    """
    tenant = world.tenant_a
    path = f"/api/v1/tenants/{tenant['id']}/users"

    platform_list = client.get(path, headers=world.root["headers"])
    assert platform_list.status_code == 200, platform_list.text
    body = platform_list.json()
    assert {"items", "total", "page", "page_size"} <= set(body)
    assert body["total"] == 3
    assert body["page"] == 1
    assert body["page_size"] == 20
    assert {item["id"] for item in body["items"]} == {
        world.a_admin["user"]["id"],
        world.a_user["user"]["id"],
        world.a_user2["user"]["id"],
    }
    for item in body["items"]:
        assert_member_summary(item)
        assert_no_sensitive_keys(item)
        assert item["status"] == "ACTIVE"
    assert {item["role"] for item in body["items"]} == {"TENANT_ADMIN", "TENANT_USER"}
    assert "invite_code" not in platform_list.text
    assert "@" not in platform_list.text
    assert "password" not in platform_list.text.lower()

    # 平台、本租户管理员、本租户租户用户均可查询本租户名单。
    for headers in (world.a_admin["headers"], world.a_user["headers"]):
        response = client.get(path, headers=headers)
        assert response.status_code == 200, response.text
        assert {item["id"] for item in response.json()["items"]} == {
            item["id"] for item in body["items"]
        }

    # 越租户路径对可读角色返回 404；普通用户 403。
    assert_error(
        client.get(path, headers=world.b_admin["headers"]), 404, "NOT_FOUND"
    )
    assert_error(client.get(path, headers=world.b_user["headers"]), 404, "NOT_FOUND")
    assert_error(client.get(path, headers=world.plain["headers"]), 403, "FORBIDDEN")
    assert_error(client.get(path), 401, "AUTHENTICATION_FAILED", www_authenticate=True)

    # 各角色查询自己所属租户的名单。
    for headers, tenant in (
        (world.b_admin["headers"], world.tenant_b),
        (world.b_user["headers"], world.tenant_b),
    ):
        response = client.get(f"/api/v1/tenants/{tenant['id']}/users", headers=headers)
        assert response.status_code == 200, response.text
        assert {item["id"] for item in response.json()["items"]} == {
            world.b_admin["user"]["id"],
            world.b_user["user"]["id"],
        }

    # 账号被停用后名单仍显示该成员，只是摘要状态变为 DISABLED。
    disable = client.patch(
        f"/api/v1/platform/users/{world.a_user['user']['id']}/status",
        headers=world.root["headers"],
        json={"status": "DISABLED"},
    )
    assert disable.status_code == 200, disable.text
    after_disable = client.get(path, headers=world.root["headers"])
    assert after_disable.status_code == 200, after_disable.text
    by_id = {item["id"]: item for item in after_disable.json()["items"]}
    assert by_id[world.a_user["user"]["id"]]["status"] == "DISABLED"
    assert by_id[world.a_user["user"]["id"]]["role"] == "TENANT_USER"
    assert by_id[world.a_admin["user"]["id"]]["status"] == "ACTIVE"


@pytest.mark.anyio
async def test_member_list_pagination_and_order(client, root, env):
    """成员列表按创建时间倒序分页，相同时间下稳定且参数边界受校验。

    输入：client、root、env 夹具；创建 1 个租户与 4 名成员（最后一名任命为管理员），
    调整库中 created_at 形成已知顺序后用 page_size=2 遍历两页，再测试 page_size=100
    与非法分页参数，最后将成员 created_at 置为相同值重复遍历。
    输出：各页 total=4、条数为 2 且按 id 映射的邮箱顺序符合预期；page_size=100
    返回 200 且 total=4；非法分页参数均 422 VALIDATION_ERROR；相同时间下两次
    遍历 id 页列表一致且 4 个 id 不重不漏。
    """
    headers = root["headers"]
    tenant = create_tenant(client, headers, "Paginated Members")
    # 最后一个创建的用户作为管理员，其余为普通成员。
    extras = [
        tenant_user(client, tenant, f"member{index}@test.com", f"Member {index}")
        for index in range(3)
    ]
    admin = tenant_user(client, tenant, "paged.admin@test.com", "Paged Admin")
    promoted = client.patch(
        f"/api/v1/platform/tenants/{tenant['id']}/users/{admin['user']['id']}/role",
        headers=headers,
        json={"role": "TENANT_ADMIN"},
    )
    assert promoted.status_code == 200, promoted.text

    base = datetime.now(timezone.utc)
    ordered = [
        ("member0@test.com", 6),
        ("member1@test.com", 5),
        ("member2@test.com", 4),
        ("paged.admin@test.com", 3),
    ]
    async with env.session_factory() as db:
        for email, minutes_ago in ordered:
            await db.execute(
                update(User)
                .where(User.email == email)
                .values(created_at=base - timedelta(minutes=minutes_ago))
            )
        await db.commit()
    expected_order = [email for email, _ in reversed(ordered)]

    path = f"/api/v1/tenants/{tenant['id']}/users"
    pages = []
    for page in (1, 2):
        response = client.get(path, headers=headers, params={"page": page, "page_size": 2})
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["total"] == 4
        assert body["page"] == page
        assert body["page_size"] == 2
        pages.append(body["items"])
    email_by_id = {
        extras[0]["user"]["id"]: "member0@test.com",
        extras[1]["user"]["id"]: "member1@test.com",
        extras[2]["user"]["id"]: "member2@test.com",
        admin["user"]["id"]: "paged.admin@test.com",
    }
    walked_emails = [
        email_by_id[item["id"]] for page in pages for item in page
    ]
    assert walked_emails == expected_order

    # 分页参数边界。
    accepted = client.get(path, headers=headers, params={"page_size": 100})
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["total"] == 4
    for params in (
        {"page": 0},
        {"page": -1},
        {"page_size": 0},
        {"page_size": 101},
        {"page": "abc"},
    ):
        response = client.get(path, headers=headers, params=params)
        assert_error(response, 422, "VALIDATION_ERROR")

    # 创建时间相同时分页稳定、不重不漏。
    async with env.session_factory() as db:
        await db.execute(
            update(User).where(User.tenant_id == uuid.UUID(tenant["id"])).values(created_at=base)
        )
        await db.commit()
    first_walk = [
        [
            item["id"]
            for item in client.get(
                path, headers=headers, params={"page": page, "page_size": 2}
            ).json()["items"]
        ]
        for page in (1, 2)
    ]
    second_walk = [
        [
            item["id"]
            for item in client.get(
                path, headers=headers, params={"page": page, "page_size": 2}
            ).json()["items"]
        ]
        for page in (1, 2)
    ]
    assert first_walk == second_walk
    flat = [item_id for page in first_walk for item_id in page]
    assert len(flat) == 4 and len(set(flat)) == 4


def test_member_list_keyword_matches_display_name_not_email_but_platform_users_matches_email(
    client, world
):
    """租户成员列表的关键词只匹配显示名而不匹配邮箱；平台用户列表仍可匹配邮箱。

    输入：client 与 world 夹具；取租户 A 某成员的邮箱与显示名，分别以平台管理员、
    本租户管理员、本租户成员身份用关键词筛选成员列表，再由平台管理员在
    /api/v1/platform/users 用邮箱筛选。
    输出：成员列表按邮箱关键词查询 total=0 且 items 为空、按显示名命中 1 条且
    该条目通过成员摘要校验；平台用户列表按邮箱命中 1 条且邮箱一致。
    """
    tenant = world.tenant_a
    path = f"/api/v1/tenants/{tenant['id']}/users"
    target = world.a_user2
    email_keyword = target["user"]["email"]
    display_keyword = target["user"]["display_name"]
    assert "@" in email_keyword

    # 平台管理员、租户管理员、租户用户查询成员时都只按显示名筛选。
    for headers in (
        world.root["headers"],
        world.a_admin["headers"],
        world.a_user["headers"],
    ):
        by_email = client.get(path, headers=headers, params={"keyword": email_keyword})
        assert by_email.status_code == 200, by_email.text
        assert by_email.json()["total"] == 0, by_email.text
        assert by_email.json()["items"] == []

        by_name = client.get(path, headers=headers, params={"keyword": display_keyword})
        assert by_name.status_code == 200, by_name.text
        assert by_name.json()["total"] == 1, by_name.text
        assert by_name.json()["items"][0]["id"] == target["user"]["id"]
        assert_member_summary(by_name.json()["items"][0])

    # 平台用户列表仍支持邮箱关键词。
    platform_by_email = client.get(
        "/api/v1/platform/users",
        headers=world.root["headers"],
        params={"keyword": email_keyword},
    )
    assert platform_by_email.status_code == 200, platform_by_email.text
    assert platform_by_email.json()["total"] == 1, platform_by_email.text
    assert platform_by_email.json()["items"][0]["email"] == email_keyword


@pytest.mark.anyio
async def test_disabled_tenant_admin_keeps_management_and_member_read_and_join_is_rejected(
    client, world, env
):
    """租户停用后本租户管理员仍可改名/管理邀请码/查看成员与移除成员，但邀请码不能再加入或注册。

    输入：client、world、env 夹具；停用租户 A 后，管理员修改租户名、读取并重置
    邀请码、查看成员列表、移除普通成员 a_user2；普通用户尝试用旧/新码加入，
    再用新码注册新账号。
    输出：停用 200；改名 200 且租户状态仍 DISABLED；读取邀请码返回旧码，重置
    200 并产生符合格式的新码；成员列表 total 仍为 3 且管理员与成员均可查询；
    移除返回 204 空响应、被移除者旧令牌 401 且名单变为 2 人；停用期间旧/新码
    加入均 400 INVALID_INVITE_CODE 且普通用户角色不变；用新码注册同样 400
    且无账号残留。
    """
    tenant = world.tenant_a
    admin_headers = world.a_admin["headers"]
    user_headers = world.a_user["headers"]
    old_code = tenant["invite_code"]
    disable = client.patch(
        f"/api/v1/platform/tenants/{tenant['id']}/status",
        headers=world.root["headers"],
        json={"status": "DISABLED"},
    )
    assert disable.status_code == 200, disable.text
    assert disable.json()["status"] == "DISABLED"

    # 本租户管理员仍可修改名称。
    renamed = client.patch(
        f"/api/v1/tenants/{tenant['id']}",
        headers=admin_headers,
        json={"name": "Disabled Renamed"},
    )
    assert renamed.status_code == 200, renamed.text
    assert renamed.json()["name"] == "Disabled Renamed"
    assert renamed.json()["status"] == "DISABLED"

    # 本租户管理员仍可查看和重置邀请码（无请求体）。
    current = client.get(
        f"/api/v1/tenants/{tenant['id']}/invite-code", headers=admin_headers
    )
    assert current.status_code == 200, current.text
    assert current.json() == {"invite_code": old_code}
    reset = client.post(
        f"/api/v1/tenants/{tenant['id']}/invite-code/reset", headers=admin_headers
    )
    assert reset.status_code == 200, reset.text
    new_code = reset.json()["invite_code"]
    assert new_code != old_code
    assert INVITE_CODE_RE.match(new_code)
    refreshed = client.get(
        f"/api/v1/tenants/{tenant['id']}/invite-code", headers=admin_headers
    )
    assert refreshed.status_code == 200, refreshed.text
    assert refreshed.json() == {"invite_code": new_code}

    # 管理员与租户用户仍可查看本租户成员。
    expected_ids = {
        world.a_admin["user"]["id"],
        world.a_user["user"]["id"],
        world.a_user2["user"]["id"],
    }
    for headers in (admin_headers, user_headers):
        members = client.get(f"/api/v1/tenants/{tenant['id']}/users", headers=headers)
        assert members.status_code == 200, members.text
        assert members.json()["total"] == 3
        assert {item["id"] for item in members.json()["items"]} == expected_ids

    # 管理员仍可移除普通成员，账号保留并转为普通用户。
    removed = client.delete(
        f"/api/v1/tenants/{tenant['id']}/users/{world.a_user2['user']['id']}/membership",
        headers=admin_headers,
    )
    assert removed.status_code == 204, removed.text
    assert removed.content == b""
    assert_error(
        _me(client, world.a_user2["headers"]),
        401,
        "AUTHENTICATION_FAILED",
        www_authenticate=True,
    )
    after_remove = client.get(f"/api/v1/tenants/{tenant['id']}/users", headers=user_headers)
    assert after_remove.status_code == 200, after_remove.text
    assert after_remove.json()["total"] == 2
    assert {item["id"] for item in after_remove.json()["items"]} == {
        world.a_admin["user"]["id"],
        world.a_user["user"]["id"],
    }

    # 停用租户期间，即使使用最新邀请码，普通用户加入仍被拒绝且角色不变。
    for code in (old_code, new_code):
        join = client.post(
            "/api/v1/auth/join-tenant",
            headers=world.plain["headers"],
            json={"invite_code": code},
        )
        assert_error(join, 400, "INVALID_INVITE_CODE")
        still_plain = _me(client, world.plain["headers"])
        assert still_plain.status_code == 200, still_plain.text
        assert still_plain.json()["role"] == "USER"
        assert still_plain.json()["tenant"] is None

    # 停用租户的邀请码也不能用于新注册，且不残留账号。
    registration = register(
        client,
        "disabled.management@test.com",
        "Disabled Management",
        "password",
        invite_code=new_code,
    )
    assert_error(registration, 400, "INVALID_INVITE_CODE")
    assert await _account_count(env, "disabled.management@test.com") == 0


# ---------------------------------------------------------------------------
# 移除成员关系
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("caller", ["platform", "tenant_admin"])
def test_remove_membership_success_preserves_account_and_allows_rejoin(client, world, caller):
    """平台管理员或本租户管理员移除成员成功时返回 204，保留账号并允许其重新凭码加入。

    输入：client 与 world 夹具；caller 参数化为 platform 或 tenant_admin，决定调用者；
    移除租户 A 的普通成员 a_user。
    输出：响应 204 且内容为空；被移除者旧令牌 401 AUTHENTICATION_FAILED；成员
    列表不再包含该 ID；用原密码登录成功、角色为 USER 且无租户、ID/邮箱/显示名/
    状态保留；平台用户列表显示 USER/ACTIVE/无租户；凭租户 A 邀请码重新加入成功，
    ID 不变且角色为 TENANT_USER、租户恢复。
    """
    target = world.a_user
    target_id = target["user"]["id"]
    headers = (
        world.root["headers"] if caller == "platform" else world.a_admin["headers"]
    )
    response = client.delete(
        f"/api/v1/tenants/{world.tenant_a['id']}/users/{target_id}/membership",
        headers=headers,
    )
    assert response.status_code == 204, response.text
    assert response.content == b""
    assert response.text == ""

    # 旧令牌立即失效；成员列表不再包含该账号。
    assert_error(
        _me(client, target["headers"]), 401, "AUTHENTICATION_FAILED", www_authenticate=True
    )
    members = client.get(
        f"/api/v1/tenants/{world.tenant_a['id']}/users", headers=world.root["headers"]
    )
    assert members.status_code == 200, members.text
    assert target_id not in {item["id"] for item in members.json()["items"]}

    # 账号、邮箱、密码和状态保留，角色转为普通用户并清空租户归属。
    fresh = login_session(client, "alpha.user@test.com", "password")
    assert fresh["user"]["id"] == target_id
    assert_user_profile(fresh["user"], "USER", tenant=None)
    assert fresh["user"]["email"] == "alpha.user@test.com"
    assert fresh["user"]["display_name"] == "Alpha User"
    assert fresh["user"]["status"] == "ACTIVE"

    platform_view = client.get(
        "/api/v1/platform/users",
        headers=world.root["headers"],
        params={"keyword": "alpha.user@test.com"},
    )
    assert platform_view.status_code == 200, platform_view.text
    found = platform_view.json()["items"]
    assert len(found) == 1
    assert found[0]["status"] == "ACTIVE"
    assert found[0]["role"] == "USER"
    assert found[0]["tenant"] is None

    # 可以重新凭码加入，账号 ID 保持不变。
    rejoin = client.post(
        "/api/v1/auth/join-tenant",
        headers=fresh["headers"],
        json={"invite_code": world.tenant_a["invite_code"]},
    )
    assert rejoin.status_code == 200, rejoin.text
    assert rejoin.json()["user"]["id"] == target_id
    assert rejoin.json()["user"]["role"] == "TENANT_USER"
    assert rejoin.json()["user"]["tenant"]["id"] == world.tenant_a["id"]


def test_remove_membership_preserves_disabled_status(client, world):
    """移除已停用成员的成员关系不会启用账号，只将其转为无租户的普通用户。

    输入：client 与 world 夹具；先停用租户 A 成员 a_user2，再由平台管理员移除其
    成员关系。
    输出：移除返回 204；平台用户列表显示该账号仍 DISABLED、角色 USER、tenant
    为 None；停用期间登录 401；之后平台启用账号，重新登录仍为 USER 且无租户。
    """
    target = world.a_user2
    target_id = target["user"]["id"]
    disable = client.patch(
        f"/api/v1/platform/users/{target_id}/status",
        headers=world.root["headers"],
        json={"status": "DISABLED"},
    )
    assert disable.status_code == 200, disable.text

    response = client.delete(
        f"/api/v1/tenants/{world.tenant_a['id']}/users/{target_id}/membership",
        headers=world.root["headers"],
    )
    assert response.status_code == 204, response.text

    listed = client.get(
        "/api/v1/platform/users",
        headers=world.root["headers"],
        params={"keyword": "alpha.user2@test.com"},
    )
    assert listed.status_code == 200, listed.text
    found = listed.json()["items"]
    assert len(found) == 1
    assert found[0]["status"] == "DISABLED"
    assert found[0]["role"] == "USER"
    assert found[0]["tenant"] is None
    assert login(client, "alpha.user2@test.com", "password").status_code == 401

    # 之后启用账号也只恢复为普通用户，不恢复原租户归属。
    enable = client.patch(
        f"/api/v1/platform/users/{target_id}/status",
        headers=world.root["headers"],
        json={"status": "ACTIVE"},
    )
    assert enable.status_code == 200, enable.text
    restored = login_session(client, "alpha.user2@test.com", "password")
    assert restored["user"]["role"] == "USER"
    assert restored["user"]["tenant"] is None


def test_platform_can_remove_tenant_user_in_any_tenant(client, world):
    """平台管理员可移除任意租户中的普通成员，效果与租户管理员移除一致。

    输入：client 与 world 夹具；平台管理员移除租户 B 的成员 b_user。
    输出：移除返回 204；该成员旧令牌 401；重新登录为 USER 且 tenant 为 None。
    """
    target = world.b_user
    response = client.delete(
        f"/api/v1/tenants/{world.tenant_b['id']}/users/{target['user']['id']}/membership",
        headers=world.root["headers"],
    )
    assert response.status_code == 204, response.text
    assert_error(_me(client, target["headers"]), 401, "AUTHENTICATION_FAILED", www_authenticate=True)
    fresh = login_session(client, "beta.user@test.com", "password")
    assert fresh["user"]["role"] == "USER"
    assert fresh["user"]["tenant"] is None


def test_remove_membership_rejects_admin_targets(client, world):
    """成员移除接口拒绝直接移除租户管理员（包括自己与另一管理员），要求先解除任命。

    输入：client 与 world 夹具；租户管理员尝试移除自己，平台管理员尝试移除该
    管理员，平台先任命 a_user2 为管理员后租户管理员再尝试移除 a_user2。
    输出：三次均 409 ADMIN_REMOVAL_REQUIRES_DEMOTION；管理员角色未改变，且两
    名管理员重新登录后仍是租户 A 的 TENANT_ADMIN。
    """
    admin = world.a_admin
    platform_headers = world.root["headers"]

    # 租户管理员不能移除自己（管理员目标须先解除任命）。
    self_attempt = client.delete(
        f"/api/v1/tenants/{world.tenant_a['id']}/users/{admin['user']['id']}/membership",
        headers=admin["headers"],
    )
    assert_error(self_attempt, 409, "ADMIN_REMOVAL_REQUIRES_DEMOTION")
    assert _me(client, admin["headers"]).json()["role"] == "TENANT_ADMIN"

    # 平台也不能直接移除管理员，必须先解除任命。
    platform_attempt = client.delete(
        f"/api/v1/tenants/{world.tenant_a['id']}/users/{admin['user']['id']}/membership",
        headers=platform_headers,
    )
    assert_error(platform_attempt, 409, "ADMIN_REMOVAL_REQUIRES_DEMOTION")

    # 租户管理员不能移除另一名管理员。
    promote = client.patch(
        f"/api/v1/platform/tenants/{world.tenant_a['id']}/users/{world.a_user2['user']['id']}/role",
        headers=platform_headers,
        json={"role": "TENANT_ADMIN"},
    )
    assert promote.status_code == 200, promote.text
    other_attempt = client.delete(
        f"/api/v1/tenants/{world.tenant_a['id']}/users/{world.a_user2['user']['id']}/membership",
        headers=admin["headers"],
    )
    assert_error(other_attempt, 409, "ADMIN_REMOVAL_REQUIRES_DEMOTION")

    # 失败尝试后所有管理员仍是原租户的租户管理员。
    for email in ("alpha.admin@test.com", "alpha.user2@test.com"):
        fresh = login_session(client, email, "password")
        assert fresh["user"]["role"] == "TENANT_ADMIN"
        assert fresh["user"]["tenant"]["id"] == world.tenant_a["id"]


def test_remove_membership_scope_and_permissions(client, world):
    """成员移除接口按角色与租户范围鉴权，跨租户/目标不匹配/不存在均返回 404 且无副作用。

    输入：client 与 world 夹具；以租户成员、普通用户尝试移除、以跨租户成员尝试、
    未认证调用；再以跨租户管理员、目标为普通用户、不存在用户/租户等组合调用。
    输出：本租户无权限角色 403 FORBIDDEN；未认证 401 AUTHENTICATION_FAILED；
    跨租户管理员及目标不匹配/不存在（无论调用者是平台还是租户管理员）均 404
    NOT_FOUND；失败尝试后目标成员仍保持原角色/租户且原令牌可用。
    """
    tenant_a = world.tenant_a
    tenant_b = world.tenant_b
    target = world.a_user
    target_id = target["user"]["id"]

    # 无权限角色返回 403；跨租户路径优先返回 404。
    for headers in (world.a_user["headers"], world.plain["headers"]):
        response = client.delete(
            f"/api/v1/tenants/{tenant_a['id']}/users/{target_id}/membership",
            headers=headers,
        )
        assert_error(response, 403, "FORBIDDEN")
    cross_role = client.delete(
        f"/api/v1/tenants/{tenant_b['id']}/users/{world.b_user['user']['id']}/membership",
        headers=world.b_user["headers"],
    )
    assert_error(cross_role, 403, "FORBIDDEN")

    assert_error(
        client.delete(f"/api/v1/tenants/{tenant_a['id']}/users/{target_id}/membership"),
        401,
        "AUTHENTICATION_FAILED",
        www_authenticate=True,
    )

    # 跨租户路径返回 404，目标保持原角色与归属。
    cross = client.delete(
        f"/api/v1/tenants/{tenant_a['id']}/users/{target_id}/membership",
        headers=world.b_admin["headers"],
    )
    assert_error(cross, 404, "NOT_FOUND")
    other_cross = client.delete(
        f"/api/v1/tenants/{tenant_b['id']}/users/{world.b_user['user']['id']}/membership",
        headers=world.a_admin["headers"],
    )
    assert_error(other_cross, 404, "NOT_FOUND")

    # 目标不属于指定租户或不存在均返回 404。
    plain_attempt = client.delete(
        f"/api/v1/tenants/{tenant_a['id']}/users/{world.plain['user']['id']}/membership",
        headers=world.root["headers"],
    )
    assert_error(plain_attempt, 404, "NOT_FOUND")
    missing_user = client.delete(
        f"/api/v1/tenants/{tenant_a['id']}/users/{uuid.uuid4()}/membership",
        headers=world.root["headers"],
    )
    assert_error(missing_user, 404, "NOT_FOUND")
    missing_user_admin = client.delete(
        f"/api/v1/tenants/{tenant_a['id']}/users/{uuid.uuid4()}/membership",
        headers=world.a_admin["headers"],
    )
    assert_error(missing_user_admin, 404, "NOT_FOUND")
    missing_tenant = client.delete(
        f"/api/v1/tenants/{uuid.uuid4()}/users/{target_id}/membership",
        headers=world.root["headers"],
    )
    assert_error(missing_tenant, 404, "NOT_FOUND")
    missing_tenant_admin = client.delete(
        f"/api/v1/tenants/{uuid.uuid4()}/users/{target_id}/membership",
        headers=world.a_admin["headers"],
    )
    assert_error(missing_tenant_admin, 404, "NOT_FOUND")

    # 失败尝试后目标仍是原租户的原角色，原令牌仍可用。
    for actor, role, tenant in (
        (target, "TENANT_USER", tenant_a),
        (world.b_user, "TENANT_USER", tenant_b),
        (world.plain, "USER", None),
    ):
        me = _me(client, actor["headers"])
        assert me.status_code == 200, me.text
        assert me.json()["role"] == role
        if tenant is None:
            assert me.json()["tenant"] is None
        else:
            assert me.json()["tenant"]["id"] == tenant["id"]
