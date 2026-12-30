"""平台管理接口验收测试：租户、平台用户、账号状态与角色任免。

覆盖平台创建/查询租户、创建租户时禁止附带账号字段、租户与用户的搜索排序分页、
账号停用/启用对令牌的影响、租户状态切换以及租户管理员任免。所有用例仅使用
conftest 提供的隔离内存库与平台管理员会话。
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import func, select, update

from backend.infra.models import Tenant, User
from backend.tests.support import (
    ROOT_EMAIL,
    ROOT_PASSWORD,
    assert_error,
    assert_no_sensitive_keys,
    assert_user_profile,
    appoint_admin,
    bearer,
    create_tenant,
    create_tenant_response,
    login,
    login_session,
    plain_user,
    tenant_admin,
    tenant_user,
)


def _login_headers(client, email: str, password: str = "password") -> dict:
    """登录指定账号并仅返回其认证请求头。

    输入：client（TestClient）；email（str）；password（str），默认 "password"。
    输出：dict，Bearer 认证请求头；登录失败时由 login_session 断言报错。
    """
    return login_session(client, email, password)["headers"]


def _tenant_filter_param(client, root_headers, tenant_id: str, total_before: int) -> str | None:
    """从 OpenAPI 或行为探测发现平台用户列表的租户筛选参数名。

    输入：client（TestClient）；root_headers（dict），平台管理员请求头；
    tenant_id（str），用于筛选的租户 ID；total_before（int），筛选前的用户总数，
    作为"筛选生效"的对照。
    输出：str | None，使结果总数减少且所有条目均属于该租户的查询参数名；
    未找到返回 None。候选来自 OpenAPI 中名称含 tenant 的 query 参数，并补充
    tenant_id/tenant/tenantId 回退探测。
    """
    candidates: list[str] = []
    schema = client.get("/openapi.json")
    if schema.status_code == 200:
        operation = (
            schema.json().get("paths", {}).get("/api/v1/platform/users", {}).get("get", {})
        )
        for parameter in operation.get("parameters", []):
            name = parameter.get("name", "")
            if parameter.get("in") == "query" and "tenant" in name.lower():
                candidates.append(name)
    for fallback in ("tenant_id", "tenant", "tenantId"):
        if fallback not in candidates:
            candidates.append(fallback)
    for name in candidates:
        response = client.get(
            "/api/v1/platform/users",
            headers=root_headers,
            params={name: tenant_id, "page_size": 100},
        )
        if (
            response.status_code == 200
            and response.json().get("total", total_before) < total_before
            and all(
                (item["tenant"] or {}).get("id") == tenant_id
                for item in response.json().get("items", [])
            )
        ):
            return name
    return None


# ---------------------------------------------------------------------------
# 平台租户
# ---------------------------------------------------------------------------


def test_create_tenant_accepts_only_name_and_creates_no_account(client, root):
    """创建租户只接受 name，返回新租户与邀请码，且不自动创建任何账号。

    输入：client 与 root 夹具；平台管理员提交名称 "  Core Tenant  "。
    输出：断言 200/201、响应含 id/name/status/invite_code 且无 admin_email/
    users/password 等账号字段、名称去空白为 "Core Tenant"、状态 ACTIVE、邀请码
    长度 22；平台用户总数不变且响应不含 password；新租户成员总数为 0；
    平台租户列表可按名称查到该租户且邀请码一致。
    """
    headers = root["headers"]
    before = client.get("/api/v1/platform/users", headers=headers, params={"page_size": 100})
    assert before.status_code == 200, before.text
    total_before = before.json()["total"]

    response = create_tenant_response(client, headers, "  Core Tenant  ")
    assert response.status_code in (200, 201), response.text
    tenant = response.json()
    assert {"id", "name", "status", "invite_code"} <= set(tenant)
    assert tenant["name"] == "Core Tenant"
    assert tenant["status"] == "ACTIVE"
    assert tenant["invite_code"]
    assert len(tenant["invite_code"]) == 22
    for forbidden in (
        "admin_email",
        "admin_name",
        "initial_password",
        "password",
        "users",
        "members",
        "owner",
        "user_id",
    ):
        assert forbidden not in tenant, (forbidden, tenant)

    after = client.get("/api/v1/platform/users", headers=headers, params={"page_size": 100})
    assert after.status_code == 200, after.text
    assert after.json()["total"] == total_before
    assert "password" not in response.text.lower()

    # 新租户初始成员为零，没有自动创建管理员。
    members = client.get(f"/api/v1/tenants/{tenant['id']}/users", headers=headers)
    assert members.status_code == 200, members.text
    assert members.json()["total"] == 0

    listed = client.get(
        "/api/v1/platform/tenants", headers=headers, params={"keyword": "Core Tenant"}
    )
    assert listed.status_code == 200, listed.text
    assert listed.json()["total"] == 1
    assert listed.json()["items"][0]["id"] == tenant["id"]
    assert listed.json()["items"][0]["invite_code"] == tenant["invite_code"]


@pytest.mark.parametrize(
    "extra",
    [
        {"admin_email": "admin@test.com"},
        {"admin_name": "Admin"},
        {"initial_password": "password"},
        {"role": "TENANT_ADMIN"},
        {"status": "DISABLED"},
        {"invite_code": "A" * 22},
        {"id": "00000000-0000-0000-0000-000000000001"},
        {"created_at": "2020-01-01T00:00:00Z"},
    ],
    ids=[
        "admin-email",
        "admin-name",
        "initial-password",
        "role",
        "status",
        "invite-code",
        "id",
        "created-at",
    ],
)
def test_create_tenant_rejects_any_field_other_than_name(client, root, request, extra):
    """创建租户拒绝 name 之外的任何字段，且不创建租户。

    输入：client、root、request 夹具；extra 参数化包含 admin_email、admin_name、
    initial_password、role、status、invite_code、id、created_at。
    输出：断言 422 VALIDATION_ERROR，且按本次名称查询平台租户列表总数为 0。
    """
    headers = root["headers"]
    name = f"Rejected {request.node.callspec.id}"
    response = client.post(
        "/api/v1/platform/tenants", headers=headers, json={"name": name, **extra}
    )
    assert_error(response, 422, "VALIDATION_ERROR")
    listed = client.get("/api/v1/platform/tenants", headers=headers, params={"keyword": name})
    assert listed.status_code == 200, listed.text
    assert listed.json()["total"] == 0


@pytest.mark.parametrize(
    "name",
    ["", "   ", "a", " a ", "x" * 101],
    ids=["empty", "whitespace", "one-char", "trim-to-one", "too-long"],
)
def test_create_tenant_rejects_invalid_names(client, root, name):
    """创建租户拒绝空、纯空白、去空白后不足 2 字符或超过 100 字符的名称。

    输入：client 与 root 夹具；name 参数化为 ""、"   "、"a"、" a "、"x"*101。
    输出：断言 422 VALIDATION_ERROR，且平台租户列表总数仍为 0。
    """
    response = create_tenant_response(client, root["headers"], name)
    assert_error(response, 422, "VALIDATION_ERROR")
    listed = client.get("/api/v1/platform/tenants", headers=root["headers"])
    assert listed.status_code == 200, listed.text
    assert listed.json()["total"] == 0


def test_create_tenant_requires_name(client, root):
    """创建租户缺少 name 字段时返回 422 校验错误。

    输入：client 与 root 夹具；提交空 JSON 对象。
    输出：断言 422 VALIDATION_ERROR。
    """
    response = client.post("/api/v1/platform/tenants", headers=root["headers"], json={})
    assert_error(response, 422, "VALIDATION_ERROR")


@pytest.mark.parametrize(
    ("raw_name", "expected"),
    [
        ("ab", "ab"),
        ("  Trimmed Name  ", "Trimmed Name"),
        ("x" * 100, "x" * 100),
    ],
    ids=["min-length", "trimmed", "max-length"],
)
def test_create_tenant_accepts_name_boundaries(client, root, raw_name, expected):
    """创建租户接受去空白后 2–100 字符的名称边界并返回规范化名称。

    输入：client 与 root 夹具；(raw_name, expected) 参数化为 ("ab","ab")、
    ("  Trimmed Name  ","Trimmed Name")、("x"*100,"x"*100)。
    输出：断言 200/201 且返回 name 等于 expected。
    """
    response = create_tenant_response(client, root["headers"], raw_name)
    assert response.status_code in (200, 201), response.text
    assert response.json()["name"] == expected


def test_generated_invite_codes_are_unique_and_url_safe(client, root):
    """自动生成的邀请码互不相同，且为 22 位 ASCII URL 安全字符。

    输入：client 与 root 夹具；连续创建 6 个租户。
    输出：每个邀请码长度为 22、内容全为 ASCII、字符仅限字母数字及 "-"/"_"；
    6 个邀请码去重后仍为 6 个。
    """
    codes = set()
    for index in range(6):
        tenant = create_tenant(client, root["headers"], f"Unique Code {index}")
        code = tenant["invite_code"]
        assert len(code) == 22
        assert code.isascii()
        assert all(char.isalnum() or char in "-_" for char in code)
        codes.add(code)
    assert len(codes) == 6


@pytest.mark.anyio
async def test_platform_tenants_list_search_sort_and_stable_pagination(client, root, env):
    """平台租户列表支持关键词搜索、创建时间倒序分页，且排序稳定、不重不漏。

    输入：client、root、env 夹具；创建 5 个租户后直接调整库中 created_at/updated_at
    形成已知顺序；再依次验证默认查询、关键词搜索、无匹配、分页边界、完整遍历、
    page_size=100 上限、非法分页参数，并把所有 created_at 置为相同后重复遍历。
    输出：默认 total=5、page=1、page_size=20、按创建时间倒序；关键词 "Alpha"
    命中 2 条且顺序正确；无匹配为空；各页数量为 2/2/1/0；完整遍历顺序正确且
    5 个 id 唯一；非法分页参数均为 422 VALIDATION_ERROR；相同时间下两次遍历
    的 id 分页结果完全一致且不重不漏。
    """
    headers = root["headers"]
    base = datetime.now(timezone.utc)
    names = ["Alpha One", "Alpine Two", "Beta", "Alpha Three", "Gamma"]
    tenants = [create_tenant(client, headers, name) for name in names]
    async with env.session_factory() as db:
        for index, tenant in enumerate(tenants):
            await db.execute(
                update(Tenant)
                .where(Tenant.id == uuid.UUID(tenant["id"]))
                .values(
                    created_at=base - timedelta(minutes=5 - index),
                    updated_at=base - timedelta(minutes=5 - index),
                )
            )
        await db.commit()

    default = client.get("/api/v1/platform/tenants", headers=headers)
    assert default.status_code == 200, default.text
    data = default.json()
    assert {"items", "total", "page", "page_size"} <= set(data)
    assert data["total"] == 5
    assert data["page"] == 1
    assert data["page_size"] == 20
    assert [item["name"] for item in data["items"]] == list(reversed(names))
    for item in data["items"]:
        assert item["status"] == "ACTIVE"
        assert item["invite_code"]
        assert len(item["invite_code"]) == 22

    searched = client.get(
        "/api/v1/platform/tenants", headers=headers, params={"keyword": "Alpha"}
    )
    assert searched.status_code == 200, searched.text
    data = searched.json()
    assert data["total"] == 2
    assert [item["name"] for item in data["items"]] == ["Alpha Three", "Alpha One"]

    no_match = client.get(
        "/api/v1/platform/tenants", headers=headers, params={"keyword": "Does Not Exist"}
    )
    assert no_match.status_code == 200, no_match.text
    assert no_match.json()["items"] == []
    assert no_match.json()["total"] == 0

    page_one = client.get(
        "/api/v1/platform/tenants", headers=headers, params={"page": 1, "page_size": 2}
    )
    page_two = client.get(
        "/api/v1/platform/tenants", headers=headers, params={"page": 2, "page_size": 2}
    )
    page_three = client.get(
        "/api/v1/platform/tenants", headers=headers, params={"page": 3, "page_size": 2}
    )
    page_four = client.get(
        "/api/v1/platform/tenants", headers=headers, params={"page": 4, "page_size": 2}
    )
    for page, expected_count, expected_page in (
        (page_one, 2, 1),
        (page_two, 2, 2),
        (page_three, 1, 3),
        (page_four, 0, 4),
    ):
        assert page.status_code == 200, page.text
        body = page.json()
        assert body["total"] == 5
        assert body["page"] == expected_page
        assert body["page_size"] == 2
        assert len(body["items"]) == expected_count

    # 收集一次完整的有序遍历，验证跨页不重不漏且顺序与创建时间倒序一致。
    walked = []
    for page in (1, 2, 3):
        walked.extend(
            client.get(
                "/api/v1/platform/tenants",
                headers=headers,
                params={"page": page, "page_size": 2},
            ).json()["items"]
        )
    assert [item["name"] for item in walked] == list(reversed(names))
    assert len({item["id"] for item in walked}) == 5

    accepted_max = client.get(
        "/api/v1/platform/tenants", headers=headers, params={"page_size": 100}
    )
    assert accepted_max.status_code == 200, accepted_max.text
    assert len(accepted_max.json()["items"]) == 5

    for params in (
        {"page": 0},
        {"page": -1},
        {"page_size": 0},
        {"page_size": 101},
        {"page": "abc"},
        {"page_size": "abc"},
    ):
        response = client.get("/api/v1/platform/tenants", headers=headers, params=params)
        assert_error(response, 422, "VALIDATION_ERROR")

    # 所有记录 created_at 相同时，分页仍必须稳定且不重不漏。
    async with env.session_factory() as db:
        await db.execute(update(Tenant).values(created_at=base, updated_at=base))
        await db.commit()
    first_walk = []
    for page in (1, 2, 3):
        first_walk.append(
            [
                item["id"]
                for item in client.get(
                    "/api/v1/platform/tenants",
                    headers=headers,
                    params={"page": page, "page_size": 2},
                ).json()["items"]
            ]
        )
    second_walk = []
    for page in (1, 2, 3):
        second_walk.append(
            [
                item["id"]
                for item in client.get(
                    "/api/v1/platform/tenants",
                    headers=headers,
                    params={"page": page, "page_size": 2},
                ).json()["items"]
            ]
        )
    assert first_walk == second_walk
    flat = [item_id for page in first_walk for item_id in page]
    assert len(flat) == 5 and len(set(flat)) == 5


# ---------------------------------------------------------------------------
# 平台用户
# ---------------------------------------------------------------------------


def _setup_platform_users(client, root):
    """为平台用户相关用例准备固定账号集合。

    输入：client 与 root 夹具；创建租户 A/B，普通用户 1 名，A 租户成员 3 名
    （其中 carol 任命为管理员、bob 停用），B 租户成员 1 名。
    输出：dict，键为 root、tenant_a、tenant_b、plain、alice、bob、carol、dana，
    值为对应会话或租户对象；任免/停用响应非 200 时抛出 AssertionError。
    """
    headers = root["headers"]
    tenant_a = create_tenant(client, headers, "Users A")
    tenant_b = create_tenant(client, headers, "Users B")
    plain = plain_user(client, "plain.person@test.com", "Plain Person")
    alice = tenant_user(client, tenant_a, "alice@test.com", "Alice")
    bob = tenant_user(client, tenant_a, "bob@test.com", "Bob")
    carol = tenant_user(client, tenant_a, "carol@test.com", "Carol")
    dana = tenant_user(client, tenant_b, "dana@test.com", "Dana")

    appointed = appoint_admin(client, headers, tenant_a["id"], carol["user"]["id"])
    assert appointed.status_code == 200, appointed.text
    disabled = client.patch(
        f"/api/v1/platform/users/{bob['user']['id']}/status",
        headers=headers,
        json={"status": "DISABLED"},
    )
    assert disabled.status_code == 200, disabled.text
    return {
        "root": root,
        "tenant_a": tenant_a,
        "tenant_b": tenant_b,
        "plain": plain,
        "alice": alice,
        "bob": bob,
        "carol": carol,
        "dana": dana,
    }


def test_platform_users_list_includes_plain_users_and_hides_secrets(client, root, env):
    """平台用户列表包含全部角色与无租户普通用户，支持关键词/角色/状态/租户筛选且不泄漏敏感字段。

    输入：client、root、env 夹具；调用 _setup_platform_users 准备 6 个账号后，
    分别按关键词、四种角色、ACTIVE/DISABLED 状态及 OpenAPI 探测到的租户参数查询，
    并验证非法角色/状态。
    输出：断言列表含 items/total/page/page_size、total=6、响应文本不含
    password_hash/token_version/invite_code；逐项校验角色、状态、租户与脱敏；
    关键词按姓名/邮箱各命中 1 条；各角色与状态筛选结果集合正确；非法角色/状态
    为 422；租户 A 命中 3 条、租户 B 命中 1 条，租户+角色组合命中 carol。
    """
    data = _setup_platform_users(client, root)
    headers = root["headers"]
    response = client.get("/api/v1/platform/users", headers=headers, params={"page_size": 100})
    assert response.status_code == 200, response.text
    body = response.json()
    assert {"items", "total", "page", "page_size"} <= set(body)
    assert body["total"] == 6
    assert body["page"] == 1
    assert body["page_size"] == 100
    assert "password_hash" not in response.text
    assert "token_version" not in response.text
    assert "invite_code" not in response.text

    expected = {
        ROOT_EMAIL: ("PLATFORM_ADMIN", "ACTIVE", None),
        "plain.person@test.com": ("USER", "ACTIVE", None),
        "alice@test.com": ("TENANT_USER", "ACTIVE", data["tenant_a"]["id"]),
        "bob@test.com": ("TENANT_USER", "DISABLED", data["tenant_a"]["id"]),
        "carol@test.com": ("TENANT_ADMIN", "ACTIVE", data["tenant_a"]["id"]),
        "dana@test.com": ("TENANT_USER", "ACTIVE", data["tenant_b"]["id"]),
    }
    actual = {item["email"]: item for item in body["items"]}
    assert set(actual) == set(expected)
    for email, (role, status, tenant_id) in expected.items():
        item = actual[email]
        assert_user_profile(item, role, tenant=None if tenant_id is None else {"id": tenant_id})
        assert item["status"] == status
        assert_no_sensitive_keys(item)

    # 姓名和邮箱关键词均可命中；未加入租户的普通用户也在全平台列表中。
    for keyword, email in (("Plain", "plain.person@test.com"), ("alice@", "alice@test.com")):
        found = client.get(
            "/api/v1/platform/users", headers=headers, params={"keyword": keyword, "page_size": 100}
        )
        assert found.status_code == 200, found.text
        assert found.json()["total"] == 1, found.text
        assert [item["email"] for item in found.json()["items"]] == [email]

    # 角色筛选。
    for role, emails in (
        ("PLATFORM_ADMIN", {ROOT_EMAIL}),
        ("USER", {"plain.person@test.com"}),
        ("TENANT_ADMIN", {"carol@test.com"}),
        ("TENANT_USER", {"alice@test.com", "bob@test.com", "dana@test.com"}),
    ):
        filtered = client.get(
            "/api/v1/platform/users", headers=headers, params={"role": role, "page_size": 100}
        )
        assert filtered.status_code == 200, filtered.text
        assert filtered.json()["total"] == len(emails), filtered.text
        assert {item["email"] for item in filtered.json()["items"]} == emails
    for invalid_role in ("MEMBER", "GUEST", "ADMIN"):
        response = client.get(
            "/api/v1/platform/users", headers=headers, params={"role": invalid_role}
        )
        assert_error(response, 422, "VALIDATION_ERROR")

    # 账号状态筛选。
    for status, emails in (
        ("DISABLED", {"bob@test.com"}),
        ("ACTIVE", {ROOT_EMAIL, "plain.person@test.com", "alice@test.com", "carol@test.com", "dana@test.com"}),
    ):
        filtered = client.get(
            "/api/v1/platform/users", headers=headers, params={"status": status, "page_size": 100}
        )
        assert filtered.status_code == 200, filtered.text
        assert filtered.json()["total"] == len(emails), filtered.text
        assert {item["email"] for item in filtered.json()["items"]} == emails
    response = client.get(
        "/api/v1/platform/users", headers=headers, params={"status": "SUSPENDED"}
    )
    assert_error(response, 422, "VALIDATION_ERROR")

    # 租户筛选（参数名按 OpenAPI 发现，不假设具体命名）。
    tenant_param = _tenant_filter_param(
        client, headers, data["tenant_a"]["id"], body["total"]
    )
    assert tenant_param is not None, "GET /platform/users 未提供可用的租户筛选参数"
    by_tenant_a = client.get(
        "/api/v1/platform/users",
        headers=headers,
        params={tenant_param: data["tenant_a"]["id"], "page_size": 100},
    )
    assert by_tenant_a.status_code == 200, by_tenant_a.text
    assert by_tenant_a.json()["total"] == 3
    assert {item["email"] for item in by_tenant_a.json()["items"]} == {
        "alice@test.com",
        "bob@test.com",
        "carol@test.com",
    }
    by_tenant_b = client.get(
        "/api/v1/platform/users",
        headers=headers,
        params={tenant_param: data["tenant_b"]["id"], "page_size": 100},
    )
    assert by_tenant_b.status_code == 200, by_tenant_b.text
    assert [item["email"] for item in by_tenant_b.json()["items"]] == ["dana@test.com"]
    combined = client.get(
        "/api/v1/platform/users",
        headers=headers,
        params={
            tenant_param: data["tenant_a"]["id"],
            "role": "TENANT_ADMIN",
            "page_size": 100,
        },
    )
    assert combined.status_code == 200, combined.text
    assert [item["email"] for item in combined.json()["items"]] == ["carol@test.com"]


@pytest.mark.anyio
async def test_platform_users_pagination_sort_and_validation(client, root, env):
    """平台用户列表按创建时间倒序分页，相同时间下稳定，并校验分页参数。

    输入：client、root、env 夹具；准备账号后直接调整库中 created_at 形成已知顺序，
    用 page_size=2 遍历 3 页，再把 created_at 全部置为相同值重复遍历，最后请求
    非法 page/page_size。
    输出：各页 total=6、条数为 2 且拼接顺序符合预期；相同时间下两次遍历的 id 页
    列表一致且 6 个 id 不重不漏；非法分页参数均为 422 VALIDATION_ERROR。
    """
    data = _setup_platform_users(client, root)
    headers = root["headers"]
    base = datetime.now(timezone.utc)
    created_order = [
        (ROOT_EMAIL, 6),
        ("plain.person@test.com", 5),
        ("alice@test.com", 4),
        ("bob@test.com", 3),
        ("carol@test.com", 2),
        ("dana@test.com", 1),
    ]
    async with env.session_factory() as db:
        for email, minutes_ago in created_order:
            await db.execute(
                update(User)
                .where(User.email == email)
                .values(created_at=base - timedelta(minutes=minutes_ago))
            )
        await db.commit()

    expected_order = [email for email, _ in reversed(created_order)]
    pages = []
    for page in (1, 2, 3):
        response = client.get(
            "/api/v1/platform/users", headers=headers, params={"page": page, "page_size": 2}
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["total"] == 6
        assert body["page"] == page
        assert body["page_size"] == 2
        assert len(body["items"]) == 2
        pages.append([item["email"] for item in body["items"]])
    assert [email for page in pages for email in page] == expected_order

    # 相同创建时间下分页顺序稳定且不重不漏。
    async with env.session_factory() as db:
        await db.execute(update(User).values(created_at=base, updated_at=base))
        await db.commit()
    first = [
        [
            item["id"]
            for item in client.get(
                "/api/v1/platform/users",
                headers=headers,
                params={"page": page, "page_size": 2},
            ).json()["items"]
        ]
        for page in (1, 2, 3)
    ]
    second = [
        [
            item["id"]
            for item in client.get(
                "/api/v1/platform/users",
                headers=headers,
                params={"page": page, "page_size": 2},
            ).json()["items"]
        ]
        for page in (1, 2, 3)
    ]
    assert first == second
    flat = [item_id for page in first for item_id in page]
    assert len(flat) == 6 and len(set(flat)) == 6

    for params in (
        {"page": 0},
        {"page": -1},
        {"page_size": 0},
        {"page_size": 101},
        {"page": "not-a-number"},
    ):
        response = client.get("/api/v1/platform/users", headers=headers, params=params)
        assert_error(response, 422, "VALIDATION_ERROR")


@pytest.mark.parametrize("invited", [False, True], ids=["plain-user", "tenant-user"])
@pytest.mark.anyio
async def test_platform_user_status_disable_invalidates_token_enable_requires_relogin(client, root, env, invited):
    """停用账号使旧令牌失效并阻止登录；重新启用后仍需重新登录获取有效令牌。

    输入：client、root、env 夹具；invited 为 False 时用普通用户、True 时用租户
    用户；平台管理员先停用再启用该账号。
    输出：停用 200、返回资料状态 DISABLED 且角色/租户正确、库中 token_version
    增大、旧令牌 401、登录 401 且带 Bearer 质询；启用 200 且资料角色/租户不变、
    旧令牌仍 401、重新登录成功并可按角色/租户访问 /auth/me。
    """
    tenant = create_tenant(client, root["headers"], "Status Tenant")
    if invited:
        user = tenant_user(client, tenant, "status.member@test.com", "Status Member")
        expected_role = "TENANT_USER"
        expected_tenant = tenant
    else:
        user = plain_user(client, "status.plain@test.com", "Status Plain")
        expected_role = "USER"
        expected_tenant = None

    user_id = user["user"]["id"]
    old_headers = user["headers"]
    async with env.session_factory() as db:
        before = (await db.get(User, uuid.UUID(user_id))).token_version

    disable = client.patch(
        f"/api/v1/platform/users/{user_id}/status",
        headers=root["headers"],
        json={"status": "DISABLED"},
    )
    assert disable.status_code == 200, disable.text
    disabled_user = disable.json()
    assert_user_profile(disabled_user, expected_role, tenant=expected_tenant)
    assert disabled_user["status"] == "DISABLED"
    assert disabled_user["id"] == user_id
    async with env.session_factory() as db:
        after_disable = (await db.get(User, uuid.UUID(user_id))).token_version
    assert after_disable > before

    assert_error(_me(client, old_headers), 401, "AUTHENTICATION_FAILED", www_authenticate=True)
    blocked_login = login(client, user["user"]["email"], "password")
    assert blocked_login.status_code == 401, blocked_login.text
    assert blocked_login.headers.get("www-authenticate") == "Bearer"
    assert blocked_login.json()["code"] in {"INVALID_CREDENTIALS", "AUTHENTICATION_FAILED"}

    enable = client.patch(
        f"/api/v1/platform/users/{user_id}/status",
        headers=root["headers"],
        json={"status": "ACTIVE"},
    )
    assert enable.status_code == 200, enable.text
    enabled_user = enable.json()
    assert enabled_user["status"] == "ACTIVE"
    assert enabled_user["role"] == expected_role
    assert_user_profile(enabled_user, expected_role, tenant=expected_tenant)

    # 启用后旧令牌仍然无效，必须重新登录。
    assert_error(_me(client, old_headers), 401, "AUTHENTICATION_FAILED", www_authenticate=True)
    fresh = login_session(client, user["user"]["email"], "password")
    assert fresh["user"]["role"] == expected_role
    if invited:
        assert fresh["user"]["tenant"]["id"] == tenant["id"]
    else:
        assert fresh["user"]["tenant"] is None
    assert _me(client, fresh["headers"]).status_code == 200


def test_platform_user_status_rejects_invalid_payload_and_unknown_target(client, root):
    """账号状态接口校验请求体字段与状态值，并对不存在的账号返回 404。

    输入：client 与 root 夹具；普通用户目标提交非法状态 SUSPENDED、空对象、
    携带 role/tenant_id 额外字段的请求，最后对随机 UUID 目标提交停用请求。
    输出：非法请求体均为 422 VALIDATION_ERROR 且目标仍为 ACTIVE/USER；
    不存在的目标返回 404 NOT_FOUND。
    """
    user = plain_user(client, "status.invalid@test.com", "Status Invalid")
    path = f"/api/v1/platform/users/{user['user']['id']}/status"
    for body in (
        {"status": "SUSPENDED"},
        {},
        {"status": "DISABLED", "role": "TENANT_ADMIN"},
        {"status": "DISABLED", "tenant_id": "00000000-0000-0000-0000-000000000001"},
    ):
        response = client.patch(path, headers=root["headers"], json=body)
        assert_error(response, 422, "VALIDATION_ERROR")

    me = _me(client, user["headers"])
    assert me.status_code == 200, me.text
    assert me.json()["status"] == "ACTIVE"
    assert me.json()["role"] == "USER"

    missing = client.patch(
        f"/api/v1/platform/users/{uuid.uuid4()}/status",
        headers=root["headers"],
        json={"status": "DISABLED"},
    )
    assert_error(missing, 404, "NOT_FOUND")


# ---------------------------------------------------------------------------
# 平台租户状态
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_tenant_status_keeps_members_roles_and_disabled_accounts(client, root, env):
    """切换租户状态不改变成员角色/归属与账号状态，不使现有令牌失效，也不会误启用已停用账号。

    输入：client、root、env 夹具；创建租户及成员/管理员账号，先停用一个成员账号，
    再将租户停用、重复停用、提交非法请求体、恢复启用，最后重新启用被停用账号。
    输出：停用/启用返回 200 且状态与名称正确；成员与管理员 /auth/me 仍 200、
    角色与租户不变且租户状态显示 DISABLED、管理员 token_version 不变；重复停用
    不使令牌失效；非法请求体 422；恢复租户后已停用账号仍无法登录且平台列表显示
    DISABLED/角色与租户不变；重新启用该账号后可登录恢复原角色与租户；
    不存在的租户状态更新返回 404 NOT_FOUND。
    """
    tenant = create_tenant(client, root["headers"], "Lifecycle Tenant")
    active_member = tenant_user(client, tenant, "lifecycle.member@test.com", "Lifecycle Member")
    disabled_member = tenant_user(client, tenant, "lifecycle.disabled@test.com", "Lifecycle Disabled")
    admin = tenant_admin(client, root["headers"], tenant, "lifecycle.admin@test.com")

    async with env.session_factory() as db:
        admin_version_before = (await db.get(User, uuid.UUID(admin["user"]["id"]))).token_version

    disable_account = client.patch(
        f"/api/v1/platform/users/{disabled_member['user']['id']}/status",
        headers=root["headers"],
        json={"status": "DISABLED"},
    )
    assert disable_account.status_code == 200, disable_account.text

    path = f"/api/v1/platform/tenants/{tenant['id']}/status"
    disable = client.patch(path, headers=root["headers"], json={"status": "DISABLED"})
    assert disable.status_code == 200, disable.text
    disabled_tenant = disable.json()
    assert disabled_tenant["id"] == tenant["id"]
    assert disabled_tenant["name"] == "Lifecycle Tenant"
    assert disabled_tenant["status"] == "DISABLED"

    # 成员与管理员账号保持原角色/归属/状态，令牌不因租户停用而失效。
    member_me = _me(client, active_member["headers"])
    assert member_me.status_code == 200, member_me.text
    assert_user_profile(member_me.json(), "TENANT_USER", tenant=tenant)
    assert member_me.json()["tenant"]["status"] == "DISABLED"
    admin_me = _me(client, admin["headers"])
    assert admin_me.status_code == 200, admin_me.text
    assert admin_me.json()["role"] == "TENANT_ADMIN"
    assert admin_me.json()["tenant"]["status"] == "DISABLED"
    async with env.session_factory() as db:
        assert (await db.get(User, uuid.UUID(admin["user"]["id"]))).token_version == admin_version_before

    # 重复设置相同状态不应使令牌失效。
    again = client.patch(path, headers=root["headers"], json={"status": "DISABLED"})
    assert again.status_code == 200, again.text
    assert _me(client, active_member["headers"]).status_code == 200
    assert _me(client, admin["headers"]).status_code == 200

    for body in (
        {"status": "PAUSED"},
        {},
        {"status": "DISABLED", "name": "Renamed By Status"},
        {"status": "ACTIVE", "invite_code": "A" * 22},
    ):
        response = client.patch(path, headers=root["headers"], json=body)
        assert_error(response, 422, "VALIDATION_ERROR")

    enable = client.patch(path, headers=root["headers"], json={"status": "ACTIVE"})
    assert enable.status_code == 200, enable.text
    assert enable.json()["status"] == "ACTIVE"
    assert _me(client, active_member["headers"]).status_code == 200
    assert _me(client, admin["headers"]).status_code == 200

    # 重新启用租户不会启用已停用的账号；该账号仍是原租户的原角色。
    blocked = login(client, "lifecycle.disabled@test.com", "password")
    assert blocked.status_code == 401, blocked.text
    assert blocked.headers.get("www-authenticate") == "Bearer"
    listed = client.get(
        "/api/v1/platform/users",
        headers=root["headers"],
        params={"keyword": "lifecycle.disabled@test.com"},
    )
    assert listed.status_code == 200, listed.text
    found = listed.json()["items"]
    assert len(found) == 1
    assert found[0]["status"] == "DISABLED"
    assert found[0]["role"] == "TENANT_USER"
    assert found[0]["tenant"]["id"] == tenant["id"]

    reenabled_account = client.patch(
        f"/api/v1/platform/users/{disabled_member['user']['id']}/status",
        headers=root["headers"],
        json={"status": "ACTIVE"},
    )
    assert reenabled_account.status_code == 200, reenabled_account.text
    restored = login_session(client, "lifecycle.disabled@test.com", "password")
    assert restored["user"]["role"] == "TENANT_USER"
    assert restored["user"]["tenant"]["id"] == tenant["id"]

    missing = client.patch(
        f"/api/v1/platform/tenants/{uuid.uuid4()}/status",
        headers=root["headers"],
        json={"status": "DISABLED"},
    )
    assert_error(missing, 404, "NOT_FOUND")


# ---------------------------------------------------------------------------
# 平台任免
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_platform_appoint_and_demote_allows_zero_admins(client, root, env):
    """平台任免租户管理员会使被任免者令牌失效，允许租户管理员数量降为零，并保留其成员归属。

    输入：client、root、env 夹具；创建租户与两名成员，依次任命为管理员并登录，
    再将两人依次降级为 TENANT_USER。
    输出：任命返回 200、角色为 TENANT_ADMIN、token_version 增大、旧令牌 401、
    重新登录可用；降级返回 200、角色变 TENANT_USER 且仍在该租户、旧令牌 401、
    重新登录仍为成员；零管理员时平台仍可查看成员列表（total=2 且全为
    TENANT_USER），并可再次任命。
    """
    tenant = create_tenant(client, root["headers"], "Role Tenant")
    first = tenant_user(client, tenant, "role.first@test.com", "Role First")
    second = tenant_user(client, tenant, "role.second@test.com", "Role Second")
    async with env.session_factory() as db:
        version_before = (await db.get(User, uuid.UUID(first["user"]["id"]))).token_version

    appoint_first = appoint_admin(client, root["headers"], tenant["id"], first["user"]["id"])
    assert appoint_first.status_code == 200, appoint_first.text
    assert_user_profile(appoint_first.json(), "TENANT_ADMIN", tenant=tenant)
    assert appoint_first.json()["id"] == first["user"]["id"]
    async with env.session_factory() as db:
        version_after = (await db.get(User, uuid.UUID(first["user"]["id"]))).token_version
    assert version_after > version_before
    assert_error(_me(client, first["headers"]), 401, "AUTHENTICATION_FAILED", www_authenticate=True)

    first_admin = login_session(client, "role.first@test.com", "password")
    assert first_admin["user"]["role"] == "TENANT_ADMIN"
    assert first_admin["user"]["tenant"]["id"] == tenant["id"]
    assert _me(client, first_admin["headers"]).json()["role"] == "TENANT_ADMIN"

    appoint_second = appoint_admin(client, root["headers"], tenant["id"], second["user"]["id"])
    assert appoint_second.status_code == 200, appoint_second.text
    second_admin = login_session(client, "role.second@test.com", "password")
    assert second_admin["user"]["role"] == "TENANT_ADMIN"

    # 允许解除全部任命，包括最后一名管理员；被解除者仍留在原租户。
    for admin, email in ((second_admin, "role.second@test.com"), (first_admin, "role.first@test.com")):
        demote = client.patch(
            f"/api/v1/platform/tenants/{tenant['id']}/users/{admin['user']['id']}/role",
            headers=root["headers"],
            json={"role": "TENANT_USER"},
        )
        assert demote.status_code == 200, demote.text
        assert_user_profile(demote.json(), "TENANT_USER", tenant=tenant)
        assert_error(
            _me(client, admin["headers"]), 401, "AUTHENTICATION_FAILED", www_authenticate=True
        )
        fresh = login_session(client, email, "password")
        assert fresh["user"]["role"] == "TENANT_USER"
        assert fresh["user"]["tenant"]["id"] == tenant["id"]

    # 零管理员时租户和管理接口仍可用。
    members = client.get(f"/api/v1/tenants/{tenant['id']}/users", headers=root["headers"])
    assert members.status_code == 200, members.text
    assert members.json()["total"] == 2
    assert {item["role"] for item in members.json()["items"]} == {"TENANT_USER"}

    reappoint = appoint_admin(client, root["headers"], tenant["id"], first["user"]["id"])
    assert reappoint.status_code == 200, reappoint.text
    assert reappoint.json()["role"] == "TENANT_ADMIN"


def test_platform_role_change_rejects_platform_and_unknown_roles(client, root):
    """租户角色任免只接受租户管理员/租户用户，拒绝平台角色、旧角色、非法值与额外字段。

    输入：client 与 root 夹具；对同一租户成员的任免接口依次提交 PLATFORM_ADMIN、
    USER、MEMBER、GUEST、""、ADMIN、None，以及缺 role 或带 email/tenant_id/
    status/password 额外字段的请求体。
    输出：所有请求均 422 VALIDATION_ERROR；目标成员仍为 TENANT_USER 且租户不变；
    平台管理员数量仍恰为 1（仅 root）。
    """
    tenant = create_tenant(client, root["headers"], "Role Validation Tenant")
    member = tenant_user(client, tenant, "role.validation@test.com", "Role Validation")
    path = f"/api/v1/platform/tenants/{tenant['id']}/users/{member['user']['id']}/role"

    for role in ("PLATFORM_ADMIN", "USER", "MEMBER", "GUEST", "", "ADMIN", None):
        response = client.patch(path, headers=root["headers"], json={"role": role})
        assert_error(response, 422, "VALIDATION_ERROR")

    for body in (
        {},
        {"role": "TENANT_ADMIN", "email": "injected@test.com"},
        {"role": "TENANT_ADMIN", "tenant_id": tenant["id"]},
        {"role": "TENANT_ADMIN", "status": "DISABLED"},
        {"role": "TENANT_ADMIN", "password": "new-password"},
    ):
        response = client.patch(path, headers=root["headers"], json=body)
        assert_error(response, 422, "VALIDATION_ERROR")

    me = _me(client, member["headers"])
    assert me.status_code == 200, me.text
    assert me.json()["role"] == "TENANT_USER"
    assert me.json()["tenant"]["id"] == tenant["id"]

    platform_admins = client.get(
        "/api/v1/platform/users",
        headers=root["headers"],
        params={"role": "PLATFORM_ADMIN", "page_size": 100},
    )
    assert platform_admins.status_code == 200, platform_admins.text
    assert platform_admins.json()["total"] == 1
    assert platform_admins.json()["items"][0]["email"] == ROOT_EMAIL


def test_platform_role_change_requires_target_membership(client, root):
    """任免接口要求目标账号属于路径中的租户，否则返回 404 且不改变角色。

    输入：client 与 root 夹具；准备两个租户成员、一个普通用户与 root，提交跨租户、
    目标不在该租户、不存在用户/租户、目标是平台管理员等 6 种组合。
    输出：全部返回 404 NOT_FOUND；之后各账号重新登录的角色仍分别为
    TENANT_USER/TENANT_USER/USER，未被提权。
    """
    tenant_a = create_tenant(client, root["headers"], "Role A")
    tenant_b = create_tenant(client, root["headers"], "Role B")
    member_a = tenant_user(client, tenant_a, "role.a@test.com", "Role A Member")
    member_b = tenant_user(client, tenant_b, "role.b@test.com", "Role B Member")
    plain = plain_user(client, "role.plain@test.com", "Role Plain")

    cases = [
        (tenant_a["id"], member_b["user"]["id"]),
        (tenant_b["id"], member_a["user"]["id"]),
        (tenant_a["id"], plain["user"]["id"]),
        (tenant_a["id"], str(uuid.uuid4())),
        (str(uuid.uuid4()), member_a["user"]["id"]),
        (tenant_a["id"], root["user"]["id"]),
    ]
    for tenant_id, user_id in cases:
        response = client.patch(
            f"/api/v1/platform/tenants/{tenant_id}/users/{user_id}/role",
            headers=root["headers"],
            json={"role": "TENANT_ADMIN"},
        )
        assert_error(response, 404, "NOT_FOUND")

    # 越租户与不存在目标均不改变任何账号角色。
    assert login_session(client, "role.a@test.com", "password")["user"]["role"] == "TENANT_USER"
    assert login_session(client, "role.b@test.com", "password")["user"]["role"] == "TENANT_USER"
    assert login_session(client, "role.plain@test.com", "password")["user"]["role"] == "USER"


def test_platform_role_change_applies_to_disabled_member(client, root, env):
    """停用的租户成员仍可被平台任免，任免保留其停用状态，重新启用后生效。

    输入：client、root、env 夹具；创建成员并停用，随后任命为租户管理员，
    再重新启用该账号。
    输出：任免返回 200、角色 TENANT_ADMIN 且状态仍 DISABLED；停用期间登录 401；
    启用后登录成功并具有 TENANT_ADMIN 角色与原租户归属。
    """
    tenant = create_tenant(client, root["headers"], "Role Disabled Tenant")
    member = tenant_user(client, tenant, "role.disabled@test.com", "Role Disabled")
    disable = client.patch(
        f"/api/v1/platform/users/{member['user']['id']}/status",
        headers=root["headers"],
        json={"status": "DISABLED"},
    )
    assert disable.status_code == 200, disable.text

    response = appoint_admin(client, root["headers"], tenant["id"], member["user"]["id"])
    assert response.status_code == 200, response.text
    assert_user_profile(response.json(), "TENANT_ADMIN", tenant=tenant)
    assert response.json()["status"] == "DISABLED"

    assert login(client, "role.disabled@test.com", "password").status_code == 401
    enable = client.patch(
        f"/api/v1/platform/users/{member['user']['id']}/status",
        headers=root["headers"],
        json={"status": "ACTIVE"},
    )
    assert enable.status_code == 200, enable.text
    restored = login_session(client, "role.disabled@test.com", "password")
    assert restored["user"]["role"] == "TENANT_ADMIN"
    assert restored["user"]["tenant"]["id"] == tenant["id"]


def _me(client, headers):
    """调用 GET /api/v1/auth/me 获取当前登录用户资料。

    输入：client（TestClient）；headers（dict），认证请求头。
    输出：httpx.Response，未断言的响应对象。
    """
    return client.get("/api/v1/auth/me", headers=headers)
