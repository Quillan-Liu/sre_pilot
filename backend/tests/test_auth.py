"""认证与个人账号验收测试。

覆盖注册（邀请码、字段规范化、密码策略）、登录、本人资料、修改密码、
加入/退出租户、JWT 令牌结构以及登录限流。用例通过 HTTP 接口和 PostgreSQL
异步临时数据库验证文档契约，不修改业务代码。
"""

from __future__ import annotations

import time
import uuid
from collections import deque

import bcrypt
import jwt
import pytest
from pydantic import ValidationError
from sqlalchemy import func, select

from backend.core.config import Settings, get_settings
from backend.core.security import decode_access_token
from backend.infra.models import User
from backend.service import auth as auth_service
from backend.service import identity
from backend.service.auth import limiter
from backend.service.commands import (
    ChangePasswordCommand,
    JoinTenantCommand,
    LoginCommand,
    RegisterCommand,
)
from backend.tests.support import (
    OMITTED,
    ROOT_EMAIL,
    ROOT_PASSWORD,
    TEST_JWT_SECRET,
    assert_error,
    assert_no_sensitive_keys,
    assert_user_profile,
    bearer,
    create_tenant,
    login,
    login_session,
    plain_user,
    register,
    register_ok,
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


def _sign(payload: dict, key: str | None = TEST_JWT_SECRET, algorithm: str = "HS256") -> str:
    """用指定密钥与算法签发 JWT，供令牌校验用例构造测试令牌。

    输入：payload（dict），JWT 负载；key（str | None），签名密钥，默认测试密钥，
    可为 None 以构造 alg=none 令牌；algorithm（str），签名算法，默认 HS256。
    输出：str，编码后的 JWT 字符串。
    """
    return jwt.encode(payload, key, algorithm=algorithm)


# ---------------------------------------------------------------------------
# 注册
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_register_without_invite_creates_plain_user_and_normalizes_fields(client, env):
    """无邀请码注册创建普通用户，并规范化邮箱/显示名、持久化密码哈希与默认值。

    输入：client 与 env 夹具；提交带首尾空白和大小写混合的邮箱 "  New.User@Example.COM  "
    与显示名 "  New User  "，密码为 "password"。
    输出：断言注册返回 200/201、用户角色 USER 且无租户、邮箱/显示名已去空白并
    小写规范化、状态 ACTIVE、响应不含密码哈希/token_version/invite_code；
    /auth/me 返回同一账号；带空白的大小写混合邮箱可登录；库中密码为 bcrypt 哈希、
    token_version=1、tenant_id 为 None。
    """
    response = register(client, "  New.User@Example.COM  ", "  New User  ")
    assert response.status_code in (200, 201), response.text
    data = response.json()
    assert {"token", "user"} <= set(data), data
    user = data["user"]
    assert_user_profile(user, "USER", tenant=None)
    assert user["email"] == "new.user@example.com"
    assert user["display_name"] == "New User"
    assert user["status"] == "ACTIVE"
    assert "password_hash" not in response.text
    assert "token_version" not in response.text
    assert "invite_code" not in response.text

    me = _me(client, bearer(data["token"]))
    assert me.status_code == 200, me.text
    assert me.json()["id"] == user["id"]
    assert_user_profile(me.json(), "USER", tenant=None)

    session = login_session(client, "  NEW.USER@example.com ", "password")
    assert session["user"]["id"] == user["id"]
    assert session["user"]["role"] == "USER"

    async with env.session_factory() as db:
        stored = await db.scalar(select(User).where(User.email == "new.user@example.com"))
        assert stored is not None
        assert stored.email == "new.user@example.com"
        assert stored.display_name == "New User"
        assert stored.password_hash != "password"
        assert stored.password_hash.startswith(("$2a$", "$2b$", "$2y$"))
        assert stored.token_version == 1
        assert stored.tenant_id is None


@pytest.mark.parametrize(
    ("invite_code", "email"),
    [
        (OMITTED, "blank.omitted@test.com"),
        ("", "blank.empty@test.com"),
        ("   ", "blank.whitespace@test.com"),
    ],
    ids=["omitted", "empty", "whitespace"],
)
def test_missing_or_blank_invite_registers_plain_user(client, invite_code, email):
    """邀请码省略、空串或纯空白时均按无邀请码注册普通用户。

    输入：client；invite_code 参数化取 OMITTED（不提交该键）、""、"   "；
    email 为对应的独立测试邮箱。
    输出：断言注册返回 200/201，用户资料为角色 USER 且 tenant 为 None。
    """
    response = register(client, email, "Blank Invite", "password", invite_code=invite_code)
    assert response.status_code in (200, 201), response.text
    assert_user_profile(response.json()["user"], "USER", tenant=None)


def test_register_with_valid_invite_creates_tenant_user_not_admin(client, root):
    """有效邀请码注册只创建租户用户，不会越权成为租户管理员或泄漏邀请码。

    输入：client 与 root 夹具；平台管理员创建租户后，用其 invite_code 注册
    "invited@test.com"。
    输出：断言返回 200/201、角色 TENANT_USER 且不等于 TENANT_ADMIN、tenant 只含
    id/name/status 三字段且与创建租户一致、响应不含 invite_code；/auth/me 返回
    相同角色与租户。
    """
    tenant = create_tenant(client, root["headers"], "Invite Tenant")
    response = register(
        client,
        "invited@test.com",
        "Invited User",
        "password",
        invite_code=tenant["invite_code"],
    )
    assert response.status_code in (200, 201), response.text
    data = response.json()
    user = data["user"]
    assert_user_profile(user, "TENANT_USER", tenant=tenant)
    assert user["role"] != "TENANT_ADMIN"
    assert set(user["tenant"]) == {"id", "name", "status"}
    assert "invite_code" not in data["user"]["tenant"]
    assert "invite_code" not in response.text

    me = _me(client, bearer(data["token"]))
    assert me.status_code == 200, me.text
    assert me.json()["role"] == "TENANT_USER"
    assert me.json()["tenant"]["id"] == tenant["id"]


def test_two_registrations_with_same_invite_code_are_both_tenant_users(client, root):
    """同一邀请码可被多次注册复用，且使用后不会消耗或更换邀请码。

    输入：client 与 root 夹具；创建租户后用同一 invite_code 依次注册 first 与
    second 两个邮箱。
    输出：断言两者角色均为 TENANT_USER、tenant.id 均等于该租户；平台租户列表
    按名称查询返回的 invite_code 仍与初始值相同。
    """
    tenant = create_tenant(client, root["headers"], "Reusable Code")
    first = register_ok(client, "first@test.com", "First", "password", invite_code=tenant["invite_code"])
    second = register_ok(client, "second@test.com", "Second", "password", invite_code=tenant["invite_code"])
    assert first["user"]["role"] == second["user"]["role"] == "TENANT_USER"
    assert first["user"]["tenant"]["id"] == second["user"]["tenant"]["id"] == tenant["id"]

    # 使用邀请码不会消耗或更换邀请码。
    listed = client.get(
        "/api/v1/platform/tenants",
        headers=root["headers"],
        params={"keyword": "Reusable Code"},
    )
    assert listed.status_code == 200, listed.text
    assert listed.json()["items"][0]["invite_code"] == tenant["invite_code"]


@pytest.mark.anyio
async def test_register_with_invalid_invite_is_rejected_without_creating_account(client, env):
    """格式非法的邀请码注册被拒绝且不创建账号。

    输入：client 与 env 夹具；用 invite_code="not-a-real-code" 注册邮箱。
    输出：断言 400 且 code=INVALID_INVITE_CODE；库中该邮箱账号数为 0；
    随后用该邮箱与提交密码登录返回 401。
    """
    response = register(
        client, "invalid.code@test.com", "Invalid Code", "password", invite_code="not-a-real-code"
    )
    assert_error(response, 400, "INVALID_INVITE_CODE")
    assert await _account_count(env, "invalid.code@test.com") == 0
    assert login(client, "invalid.code@test.com", "password").status_code == 401


@pytest.mark.anyio
async def test_register_with_disabled_tenant_code_is_rejected_until_reenabled(client, root, env):
    """停用租户的邀请码不能注册；租户重新启用后同一邀请码恢复可用。

    输入：client、root、env 夹具；创建租户并置为 DISABLED，用其邀请码注册；
    再将租户恢复 ACTIVE 并重试注册。
    输出：停用期间断言 400 code=INVALID_INVITE_CODE、无账号残留；恢复后断言
    注册返回 200/201、角色为 TENANT_USER。
    """
    tenant = create_tenant(client, root["headers"], "Disabled Invite")
    disable = client.patch(
        f"/api/v1/platform/tenants/{tenant['id']}/status",
        headers=root["headers"],
        json={"status": "DISABLED"},
    )
    assert disable.status_code == 200, disable.text

    response = register(
        client, "disabled.invite@test.com", "Disabled Invite", "password", invite_code=tenant["invite_code"]
    )
    assert_error(response, 400, "INVALID_INVITE_CODE")
    assert await _account_count(env, "disabled.invite@test.com") == 0

    enable = client.patch(
        f"/api/v1/platform/tenants/{tenant['id']}/status",
        headers=root["headers"],
        json={"status": "ACTIVE"},
    )
    assert enable.status_code == 200, enable.text
    retried = register(
        client, "disabled.invite@test.com", "Disabled Invite", "password", invite_code=tenant["invite_code"]
    )
    assert retried.status_code in (200, 201), retried.text
    assert retried.json()["user"]["role"] == "TENANT_USER"


@pytest.mark.anyio
async def test_register_with_reset_out_invite_is_rejected_without_creating_account(client, root, env):
    """重置后的旧邀请码注册失败且无账号残留，新邀请码可以注册成功。

    输入：client、root、env 夹具；创建租户后调用邀请码重置接口取得新码。
    输出：断言新码不等于旧码；用旧码注册返回 400 code=INVALID_INVITE_CODE 且
    账号数为 0；用新码注册同一邮箱返回 200/201、角色 TENANT_USER。
    """
    tenant = create_tenant(client, root["headers"], "Reset Invite")
    old_code = tenant["invite_code"]
    reset = client.post(
        f"/api/v1/tenants/{tenant['id']}/invite-code/reset", headers=root["headers"]
    )
    assert reset.status_code == 200, reset.text
    new_code = reset.json()["invite_code"]
    assert new_code != old_code

    old_attempt = register(
        client, "old.code@test.com", "Old Code", "password", invite_code=old_code
    )
    assert_error(old_attempt, 400, "INVALID_INVITE_CODE")
    assert await _account_count(env, "old.code@test.com") == 0

    new_attempt = register(
        client, "old.code@test.com", "Old Code", "password", invite_code=new_code
    )
    assert new_attempt.status_code in (200, 201), new_attempt.text
    assert new_attempt.json()["user"]["role"] == "TENANT_USER"


@pytest.mark.anyio
async def test_duplicate_email_returns_409_and_preserves_existing_account(client, env, root):
    """重复邮箱注册返回 409，保留原账号的密码、显示名、角色与租户归属。

    输入：client、env、root 夹具；先创建原普通用户，再用大小写/空白变体邮箱
    以不同密码注册；之后另建租户并带有效邀请码再次用该邮箱注册。
    输出：两次重复注册均断言 409 code=EMAIL_ALREADY_EXISTS 且账号数为 1；
    原密码仍可登录、显示名/角色/ID 不变、新密码登录 401；带邀请码的失败尝试
    也不改变当前用户角色 USER 与无租户状态。
    """
    original = plain_user(client, "duplicate@test.com", "Original Name", "original-password")
    response = register(client, "  DUPLICATE@test.com ", "Different Name", "different-password")
    assert_error(response, 409, "EMAIL_ALREADY_EXISTS")
    assert await _account_count(env, "duplicate@test.com") == 1

    # 原账号的密码、显示名和角色都未被覆盖。
    again = login_session(client, "duplicate@test.com", "original-password")
    assert again["user"]["id"] == original["user"]["id"]
    assert again["user"]["display_name"] == "Original Name"
    assert again["user"]["role"] == "USER"
    assert login(client, "duplicate@test.com", "different-password").status_code == 401

    # 带有效邀请码的重复注册也不能改变成员归属。
    tenant = create_tenant(client, root["headers"], "Duplicate Invite Tenant")
    with_invite = register(
        client,
        "duplicate@test.com",
        "Duplicate With Invite",
        "password",
        invite_code=tenant["invite_code"],
    )
    assert_error(with_invite, 409, "EMAIL_ALREADY_EXISTS")
    me = _me(client, again["headers"])
    assert me.status_code == 200, me.text
    assert me.json()["role"] == "USER"
    assert me.json()["tenant"] is None


@pytest.mark.parametrize(
    "extra",
    [
        {"role": "PLATFORM_ADMIN"},
        {"role": "TENANT_ADMIN"},
        {"role": "MEMBER"},
        {"tenant_id": "00000000-0000-0000-0000-000000000001"},
        {"status": "DISABLED"},
        {"token_version": 99},
        {"password_hash": "$2b$04$forged"},
        {"is_platform_admin": True},
    ],
    ids=[
        "platform-role",
        "tenant-admin-role",
        "legacy-role",
        "tenant-id",
        "status",
        "token-version",
        "password-hash",
        "is-platform-admin",
    ],
)
@pytest.mark.anyio
async def test_register_rejects_extra_fields(client, env, request, extra):
    """注册接口拒绝未声明的额外字段，且不创建账号。

    输入：client、env、request 夹具；extra 参数化包含 role（平台/租户管理员/旧角色）、
    tenant_id、status、token_version、password_hash、is_platform_admin 等额外字段，
    每个参数使用独立邮箱。
    输出：断言 422 code=VALIDATION_ERROR，且该邮箱在库中账号数为 0。
    """
    email = f"extra.{request.node.callspec.id}@test.com"
    payload = {"email": email, "display_name": "Extra Fields", "password": "password", **extra}
    response = client.post("/api/v1/auth/register", json=payload)
    assert_error(response, 422, "VALIDATION_ERROR")
    assert await _account_count(env, email) == 0


@pytest.mark.parametrize(
    "password",
    ["short", "1234567", "a" * 65, "密" * 25, "abc\x00defg"],
    ids=["five-chars", "seven-chars", "sixty-five-chars", "seventy-five-bytes", "null-char"],
)
@pytest.mark.anyio
async def test_register_rejects_password_policy_violations_without_creating_account(client, env, request, password):
    """注册时拒绝违反密码策略的密码，且不创建账号。

    输入：client、env、request 夹具；password 参数化为 5 位、7 位、65 位、25 个
    中文字符（75 字节）与含 NUL 字符的密码。
    输出：断言 400 code=PASSWORD_POLICY_VIOLATION，且该邮箱账号数为 0。
    """
    email = f"policy.{request.node.callspec.id}@test.com"
    response = register(client, email, "Policy User", password)
    assert_error(response, 400, "PASSWORD_POLICY_VIOLATION")
    assert await _account_count(env, email) == 0


@pytest.mark.parametrize(
    "password",
    ["a" * 8, "a" * 64, "密" * 24],
    ids=["eight-chars", "sixty-four-chars", "seventy-two-bytes"],
)
def test_register_accepts_password_boundaries(client, request, password):
    """密码策略接受合法边界：8 字符、64 字符与 72 字节。

    输入：client、request 夹具；password 参数化为 "a"*8、"a"*64、"密"*24。
    输出：断言注册返回 200/201，并能用同一密码登录为角色 USER。
    """
    email = f"boundary.{request.node.callspec.id}@test.com"
    response = register(client, email, "Boundary User", password)
    assert response.status_code in (200, 201), response.text
    session = login_session(client, email, password)
    assert session["user"]["role"] == "USER"


def test_password_spaces_are_preserved(client):
    """密码首尾空格作为密码内容保留，不做去空白处理。

    输入：client；使用密码 " pass word " 注册。
    输出：断言注册返回 200/201；带首尾空格的同一密码登录返回 200，去掉首尾
    空格的 "pass word" 登录返回 401。
    """
    response = register(client, "spaces@test.com", "Spaces", " pass word ")
    assert response.status_code in (200, 201), response.text
    assert login(client, "spaces@test.com", " pass word ").status_code == 200
    assert login(client, "spaces@test.com", "pass word").status_code == 401


async def _create_legacy_bcrypt_account(env, email: str, password: str, display_name: str) -> None:
    """按旧账号的 bcrypt 截断行为直接落库，绕过新密码策略。

    输入：env（fixture），提供 session_factory；email、password、display_name
    （str），账号字段；密码截断为 UTF-8 前 72 字节后哈希。
    输出：None；直接向临时库插入一个角色 USER、token_version=1 的账号并提交，
    用于模拟策略生效前遗留的账号。
    """
    digest = bcrypt.hashpw(
        password.encode("utf-8")[:72], bcrypt.gensalt(rounds=4)
    ).decode()
    async with env.session_factory() as db:
        db.add(
            User(
                email=email,
                display_name=display_name,
                role="USER",
                password_hash=digest,
                token_version=1,
            )
        )
        await db.commit()


@pytest.mark.anyio
async def test_legacy_bcrypt_passwords_can_login_but_new_password_policy_still_applies(client, env):
    """遗留的短/长 bcrypt 账号仍可登录，但新注册与改密仍执行新密码策略。

    输入：client 与 env 夹具；直接落库 5 字符与 80 字节密码的两个旧账号。
    输出：断言两旧账号可登录且 /auth/me 可用、错误密码（含前 72 字节不同的长密码）
    登录 401；用短/长密码新注册返回 400 PASSWORD_POLICY_VIOLATION 且无账号残留；
    改密时非法新密码返回 400 且旧令牌仍可用；合法改密返回 200，旧令牌 401、
    新令牌 200、旧密码失效、新密码可登录。
    """
    short_password = "short"  # 5 个字符，短于新策略下限
    long_password = "L" * 80  # 超过 72 字节，旧哈希只保存前 72 字节
    await _create_legacy_bcrypt_account(env, "legacy.short@test.com", short_password, "Legacy Short")
    await _create_legacy_bcrypt_account(env, "legacy.long@test.com", long_password, "Legacy Long")

    # 旧式短密码账号和旧式长密码账号仍可登录。
    short_login = login_session(client, "legacy.short@test.com", short_password)
    assert short_login["user"]["role"] == "USER"
    assert _me(client, short_login["headers"]).status_code == 200
    assert login(client, "legacy.short@test.com", "wrong").status_code == 401

    long_login = login_session(client, "legacy.long@test.com", long_password)
    assert long_login["user"]["role"] == "USER"
    assert _me(client, long_login["headers"]).status_code == 200
    # 前 72 字节不同则不能匹配。
    assert login(client, "legacy.long@test.com", "M" + "L" * 79).status_code == 401

    # 新注册仍严格拒绝短密码和超过 72 字节的长密码。
    for email, password in (
        ("legacy.register.short@test.com", short_password),
        ("legacy.register.long@test.com", long_password),
    ):
        response = register(client, email, "New Policy", password)
        assert_error(response, 400, "PASSWORD_POLICY_VIOLATION")
        assert await _account_count(env, email) == 0

    # 改密时仍校验新密码策略，但允许校验旧式短/长旧密码。
    for token_headers, old_password in (
        (short_login["headers"], short_password),
        (long_login["headers"], long_password),
    ):
        for bad_new_password in (short_password, "tiny", long_password):
            response = client.post(
                "/api/v1/auth/change-password",
                headers=token_headers,
                json={"old_password": old_password, "new_password": bad_new_password},
            )
            assert_error(response, 400, "PASSWORD_POLICY_VIOLATION")
            assert _me(client, token_headers).status_code == 200

    # 旧式旧密码可通过原密码校验，成功改密后旧令牌/旧密码失效、新密码可用。
    for token_headers, old_password, account_email in (
        (short_login["headers"], short_password, "legacy.short@test.com"),
        (long_login["headers"], long_password, "legacy.long@test.com"),
    ):
        changed = client.post(
            "/api/v1/auth/change-password",
            headers=token_headers,
            json={"old_password": old_password, "new_password": "new-password"},
        )
        assert changed.status_code == 200, changed.text
        new_token = changed.json()["token"]
        assert_error(
            _me(client, token_headers), 401, "AUTHENTICATION_FAILED", www_authenticate=True
        )
        assert _me(client, bearer(new_token)).status_code == 200
        assert login(client, account_email, old_password).status_code == 401
        assert login_session(client, account_email, "new-password")["user"]["role"] == "USER"


# ---------------------------------------------------------------------------
# 登录、本人资料
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_login_normalizes_email_and_returns_profile(client, env):
    """登录时规范化邮箱并返回资料，同时更新 last_login_at 且不泄漏敏感字段。

    输入：client 与 env 夹具；注册普通用户后用带首尾空白/大写形式的邮箱登录。
    输出：断言 200、响应含 token/user、资料字段与脱敏校验通过、用户 ID 一致、
    last_login_at 非空、响应文本不含 password_hash/token_version；/auth/me 返回
    小写规范化邮箱；库中该账号 last_login_at 已写入。
    """
    registered = plain_user(client, "login.user@test.com", "Login User", "login-password")
    raw = login(client, "  LOGIN.USER@test.com ", "login-password")
    assert raw.status_code == 200, raw.text
    data = raw.json()
    assert {"token", "user"} <= set(data)
    assert_user_profile(data["user"], "USER", tenant=None)
    assert data["user"]["id"] == registered["user"]["id"]
    assert data["user"]["last_login_at"] is not None
    assert "password_hash" not in raw.text and "token_version" not in raw.text

    me = _me(client, bearer(data["token"]))
    assert me.status_code == 200, me.text
    assert me.json()["id"] == registered["user"]["id"]
    assert me.json()["email"] == "login.user@test.com"
    async with env.session_factory() as db:
        stored = await db.scalar(select(User).where(User.email == "login.user@test.com"))
        assert stored.last_login_at is not None


def test_unknown_email_and_wrong_password_have_same_failure_response(client):
    """未知邮箱与错误密码返回完全相同的 401 失败响应，避免账号枚举。

    输入：client；分别用未注册邮箱与 root 邮箱搭配错误密码登录。
    输出：两次均断言 401 code=INVALID_CREDENTIALS、www-authenticate=Bearer，
    且两者响应体完全相等。
    """
    unknown = login(client, "never.registered@test.com", "wrong-password")
    wrong = login(client, ROOT_EMAIL, "wrong-password")
    unknown_body = assert_error(unknown, 401, "INVALID_CREDENTIALS", www_authenticate=True)
    wrong_body = assert_error(wrong, 401, "INVALID_CREDENTIALS", www_authenticate=True)
    assert unknown_body == wrong_body


@pytest.mark.anyio
async def test_disabled_account_cannot_login_or_use_old_token(client, root, env):
    """停用账号不能登录，旧令牌立即失效，且受保护接口均拒绝且无副作用。

    输入：client、root、env 夹具；停用已注册普通用户后，尝试登录及其旧令牌调用
    /auth/me、PATCH /auth/me、改密、加入与退出租户。
    输出：停用接口 200；登录返回 401（code 属于 INVALID_CREDENTIALS 或
    AUTHENTICATION_FAILED）且带 Bearer 质询；库中 token_version 增大；所有受保护
    调用均返回 401 AUTHENTICATION_FAILED；失败请求未修改显示名。
    """
    user = plain_user(client, "disabled.account@test.com", "Disabled Account", "password")
    disable = client.patch(
        f"/api/v1/platform/users/{user['user']['id']}/status",
        headers=root["headers"],
        json={"status": "DISABLED"},
    )
    assert disable.status_code == 200, disable.text

    response = login(client, "disabled.account@test.com", "password")
    assert response.status_code == 401, response.text
    assert response.headers.get("www-authenticate") == "Bearer"
    assert response.json()["code"] in {"INVALID_CREDENTIALS", "AUTHENTICATION_FAILED"}

    async with env.session_factory() as db:
        stored = await db.get(User, uuid.UUID(user["user"]["id"]))
        assert stored.token_version > 1

    authenticated_calls = [
        ("get", "/api/v1/auth/me", None),
        ("patch", "/api/v1/auth/me", {"display_name": "Should Not Apply"}),
        (
            "post",
            "/api/v1/auth/change-password",
            {"old_password": "password", "new_password": "new-password"},
        ),
        ("post", "/api/v1/auth/join-tenant", {"invite_code": "whatever"}),
        ("post", "/api/v1/auth/leave-tenant", None),
    ]
    for method, path, body in authenticated_calls:
        kwargs = {"headers": user["headers"]}
        if body is not None:
            kwargs["json"] = body
        result = getattr(client, method)(path, **kwargs)
        assert_error(result, 401, "AUTHENTICATION_FAILED", www_authenticate=True)

    # 失败请求没有改动显示名。
    async with env.session_factory() as db:
        stored = await db.get(User, uuid.UUID(user["user"]["id"]))
        assert stored.display_name == "Disabled Account"


@pytest.mark.parametrize("as_admin", [False, True], ids=["tenant-user", "tenant-admin"])
@pytest.mark.anyio
async def test_disabled_tenant_member_keeps_personal_account_access(client, root, env, as_admin):
    """租户停用后成员与管理员仍可访问个人账号，且令牌版本不变。

    输入：client、root、env 夹具；as_admin 为 False 时使用租户用户、True 时
    使用租户管理员；停用其所属租户后再启用。
    输出：停用后断言成员 token_version 不变、角色/租户/账号状态保持且 /auth/me
    仍返回 200 并显示租户 DISABLED；可重新登录、改显示名；改密返回新令牌使
    旧令牌 401、旧密码失效；恢复租户后新令牌与登录均保持原角色。
    """
    tenant = create_tenant(client, root["headers"], "Disabled Tenant")
    if as_admin:
        actor = tenant_admin(client, root["headers"], tenant, "disabled.admin@test.com")
        expected_role = "TENANT_ADMIN"
    else:
        actor = tenant_user(client, tenant, "disabled.member@test.com")
        expected_role = "TENANT_USER"
    old_token = actor["token"]

    async with env.session_factory() as db:
        stored = await db.get(User, uuid.UUID(actor["user"]["id"]))
        version_before = stored.token_version

    disable = client.patch(
        f"/api/v1/platform/tenants/{tenant['id']}/status",
        headers=root["headers"],
        json={"status": "DISABLED"},
    )
    assert disable.status_code == 200, disable.text
    assert disable.json()["status"] == "DISABLED"

    # 停用租户不得递增成员令牌版本，否则现存令牌会被误判失效。
    async with env.session_factory() as db:
        stored = await db.get(User, uuid.UUID(actor["user"]["id"]))
        assert stored.token_version == version_before
        assert stored.role == expected_role
        assert stored.tenant_id is not None
        assert stored.status == "ACTIVE"

    me = _me(client, bearer(old_token))
    assert me.status_code == 200, me.text
    assert_user_profile(me.json(), expected_role, tenant=tenant)
    assert me.json()["tenant"]["status"] == "DISABLED"

    login_response = login_session(client, actor["user"]["email"], "password")
    assert login_response["user"]["role"] == expected_role
    assert login_response["user"]["tenant"]["status"] == "DISABLED"

    patch = client.patch(
        "/api/v1/auth/me",
        headers=bearer(old_token),
        json={"display_name": "  Renamed While Disabled  "},
    )
    assert patch.status_code == 200, patch.text
    assert patch.json()["display_name"] == "Renamed While Disabled"
    assert patch.json()["tenant"]["status"] == "DISABLED"

    changed = client.post(
        "/api/v1/auth/change-password",
        headers=bearer(old_token),
        json={"old_password": "password", "new_password": "new-password"},
    )
    assert changed.status_code == 200, changed.text
    new_token = changed.json()["token"]
    assert new_token != old_token
    assert_error(_me(client, bearer(old_token)), 401, "AUTHENTICATION_FAILED", www_authenticate=True)
    me_new = _me(client, bearer(new_token))
    assert me_new.status_code == 200, me_new.text
    assert me_new.json()["role"] == expected_role
    assert login(client, actor["user"]["email"], "password").status_code == 401
    assert login_session(client, actor["user"]["email"], "new-password")["user"]["role"] == expected_role

    enable = client.patch(
        f"/api/v1/platform/tenants/{tenant['id']}/status",
        headers=root["headers"],
        json={"status": "ACTIVE"},
    )
    assert enable.status_code == 200, enable.text
    me_restored = _me(client, bearer(new_token))
    assert me_restored.status_code == 200, me_restored.text
    assert me_restored.json()["tenant"]["status"] == "ACTIVE"
    assert login_session(client, actor["user"]["email"], "new-password")["user"]["role"] == expected_role


def test_me_profile_for_all_four_roles(client, root):
    """四种角色（平台管理员、普通用户、租户管理员、租户用户）均能读取自身资料。

    输入：client 与 root 夹具；准备四类账号并逐个调用 /auth/me。
    输出：断言 200、用户资料字段与脱敏校验通过、角色与租户匹配预期、ID/邮箱
    正确、显示名与 created_at 非空，响应不含邀请码/密码哈希/token_version。
    """
    tenant = create_tenant(client, root["headers"], "Profile Tenant")
    admin = tenant_admin(client, root["headers"], tenant, "profile.admin@test.com")
    member = tenant_user(client, tenant, "profile.member@test.com")
    user = plain_user(client, "profile.user@test.com")

    actors = [
        ("PLATFORM_ADMIN", root["user"]["id"], root["headers"], None),
        ("USER", user["user"]["id"], user["headers"], None),
        ("TENANT_ADMIN", admin["user"]["id"], admin["headers"], tenant),
        ("TENANT_USER", member["user"]["id"], member["headers"], tenant),
    ]
    for role, user_id, headers, tenant_expected in actors:
        response = _me(client, headers)
        assert response.status_code == 200, response.text
        profile = response.json()
        assert_user_profile(profile, role, tenant=tenant_expected)
        assert profile["id"] == user_id
        assert profile["email"] == actors_email(role)
        assert profile["display_name"]
        assert profile["created_at"]
        assert "invite_code" not in response.text
        assert "password_hash" not in response.text
        assert "token_version" not in response.text


def actors_email(role: str) -> str:
    """返回 test_me_profile_for_all_four_roles 中指定角色预置账号的邮箱。

    输入：role（str），PLATFORM_ADMIN/USER/TENANT_ADMIN/TENANT_USER 之一。
    输出：str，该角色对应测试账号邮箱；未知角色会抛出 KeyError。
    """
    return {
        "PLATFORM_ADMIN": ROOT_EMAIL,
        "USER": "profile.user@test.com",
        "TENANT_ADMIN": "profile.admin@test.com",
        "TENANT_USER": "profile.member@test.com",
    }[role]


def test_patch_me_only_display_name_for_all_roles(client, root):
    """所有角色都只能修改自己的显示名，不能借机修改角色、租户、状态等字段。

    输入：client 与 root 夹具；四类角色依次用带首尾空白的新显示名 PATCH /auth/me；
    随后普通用户提交包含 role/tenant_id/status/email/password/token_version/
    invite_code 的额外字段或缺少 display_name 的请求体，以及非法/合法边界显示名。
    输出：四角色改显示名均 200、去空白生效且其他字段不变、无密码哈希泄漏；
    额外字段请求均为 422 且资料不变；空/纯空白/51 字符串为 422；单字符与
    去空白后 50 字符可成功。
    """
    tenant = create_tenant(client, root["headers"], "Edit Profile Tenant")
    admin = tenant_admin(client, root["headers"], tenant, "edit.admin@test.com")
    member = tenant_user(client, tenant, "edit.member@test.com")
    user = plain_user(client, "edit.user@test.com")

    actors = [
        ("PLATFORM_ADMIN", root),
        ("USER", user),
        ("TENANT_ADMIN", admin),
        ("TENANT_USER", member),
    ]
    for role, actor in actors:
        before = _me(client, actor["headers"]).json()
        display_name = f"{role} Renamed"
        response = client.patch(
            "/api/v1/auth/me",
            headers=actor["headers"],
            json={"display_name": f"  {display_name}  "},
        )
        assert response.status_code == 200, response.text
        profile = response.json()
        assert_user_profile(profile, role, tenant=before["tenant"])
        assert profile["display_name"] == display_name
        assert profile["id"] == before["id"]
        assert profile["email"] == before["email"]
        assert profile["status"] == before["status"]
        assert profile["role"] == before["role"]
        assert "password_hash" not in response.text

    plain = user
    before = _me(client, plain["headers"]).json()
    forbidden_bodies = [
        {"display_name": "Valid Name", "role": "PLATFORM_ADMIN"},
        {"display_name": "Valid Name", "tenant_id": tenant["id"]},
        {"display_name": "Valid Name", "status": "DISABLED"},
        {"display_name": "Valid Name", "email": "mutated@test.com"},
        {"display_name": "Valid Name", "password": "new-password"},
        {"display_name": "Valid Name", "token_version": 99},
        {"display_name": "Valid Name", "invite_code": tenant["invite_code"]},
        {"role": "PLATFORM_ADMIN"},
    ]
    for body in forbidden_bodies:
        response = client.patch("/api/v1/auth/me", headers=plain["headers"], json=body)
        assert_error(response, 422, "VALIDATION_ERROR")
        after = _me(client, plain["headers"]).json()
        assert after["display_name"] == before["display_name"]
        assert after["role"] == "USER"
        assert after["email"] == before["email"]
        assert after["tenant"] is None

    for bad_name in ("", "   ", "x" * 51):
        response = client.patch(
            "/api/v1/auth/me", headers=plain["headers"], json={"display_name": bad_name}
        )
        assert_error(response, 422, "VALIDATION_ERROR")

    for raw_name, expected in (("A", "A"), ("  " + "B" * 50 + "  ", "B" * 50)):
        response = client.patch(
            "/api/v1/auth/me", headers=plain["headers"], json={"display_name": raw_name}
        )
        assert response.status_code == 200, response.text
        assert response.json()["display_name"] == expected


# ---------------------------------------------------------------------------
# 修改密码
# ---------------------------------------------------------------------------


def test_all_four_roles_can_change_own_password(client, root):
    """四种角色都能修改自己的密码，改密后旧令牌与旧密码失效、新令牌可用。

    输入：client 与 root 夹具；依次为租户管理员、租户用户、普通用户、平台管理员
    调用改密接口，将 "password" 改为 "new-password"。
    输出：每次断言 200、响应含新 token 且不同于旧 token、不返回密码字段；
    旧令牌访问 /auth/me 返回 401 AUTHENTICATION_FAILED；新令牌返回 200 且角色/
    邮箱不变；旧密码登录 401，新密码可登录且角色不变。
    """
    tenant = create_tenant(client, root["headers"], "Password Tenant")
    admin = tenant_admin(client, root["headers"], tenant, "password.admin@test.com")
    member = tenant_user(client, tenant, "password.member@test.com")
    user = plain_user(client, "password.user@test.com")

    # 管理员/成员/普通用户先改，平台管理员最后改，避免提前使平台令牌失效。
    actors = [
        ("TENANT_ADMIN", "password.admin@test.com", admin),
        ("TENANT_USER", "password.member@test.com", member),
        ("USER", "password.user@test.com", user),
        ("PLATFORM_ADMIN", ROOT_EMAIL, root),
    ]
    for role, email, actor in actors:
        old_token = actor["token"]
        response = client.post(
            "/api/v1/auth/change-password",
            headers=actor["headers"],
            json={"old_password": "password", "new_password": "new-password"},
        )
        assert response.status_code == 200, response.text
        data = response.json()
        assert "token" in data and data["token"]
        assert data["token"] != old_token
        assert {"old_password", "new_password", "password"} & set(data) == set()

        assert_error(
            _me(client, bearer(old_token)), 401, "AUTHENTICATION_FAILED", www_authenticate=True
        )
        new_me = _me(client, bearer(data["token"]))
        assert new_me.status_code == 200, new_me.text
        assert new_me.json()["role"] == role
        assert new_me.json()["email"] == email

        assert login(client, email, "password").status_code == 401
        assert login_session(client, email, "new-password")["user"]["role"] == role


def test_change_password_checks_old_password_and_password_policy(client):
    """改密接口校验原密码与新密码策略，并要求请求体字段严格符合契约。

    输入：client；普通用户先提交错误原密码、若干非法新密码（过短、过长、NUL 字符、
    与原密码相同）以及缺少字段/含额外字段的请求体，最后提交合法改密。
    输出：错误原密码返回 400 OLD_PASSWORD_INCORRECT；非法新密码返回 400
    PASSWORD_POLICY_VIOLATION；非法请求体返回 422 VALIDATION_ERROR；上述失败后
    旧令牌与旧密码仍可用；合法改密返回 200 与新 token，旧令牌 401、新令牌 200、
    旧密码 401、新密码 200。
    """
    user = plain_user(client, "change.policy@test.com", "Change Policy", "password")
    token = user["token"]
    headers = user["headers"]

    wrong_old = client.post(
        "/api/v1/auth/change-password",
        headers=headers,
        json={"old_password": "wrong-password", "new_password": "new-password"},
    )
    assert_error(wrong_old, 400, "OLD_PASSWORD_INCORRECT")
    assert _me(client, headers).status_code == 200
    assert login(client, "change.policy@test.com", "password").status_code == 200

    invalid_new_passwords = ["short", "a" * 65, "密" * 25, "abc\x00defg", "password"]
    for new_password in invalid_new_passwords:
        response = client.post(
            "/api/v1/auth/change-password",
            headers=headers,
            json={"old_password": "password", "new_password": new_password},
        )
        assert_error(response, 400, "PASSWORD_POLICY_VIOLATION")
        assert _me(client, headers).status_code == 200
        assert login(client, "change.policy@test.com", "password").status_code == 200

    invalid_bodies = [
        {},
        {"old_password": "password"},
        {"new_password": "new-password"},
        {"old_password": "password", "new_password": "new-password", "role": "PLATFORM_ADMIN"},
        {"old_password": "password", "new_password": "new-password", "user_id": str(uuid.uuid4())},
    ]
    for body in invalid_bodies:
        response = client.post("/api/v1/auth/change-password", headers=headers, json=body)
        assert_error(response, 422, "VALIDATION_ERROR")
        assert _me(client, headers).status_code == 200

    changed = client.post(
        "/api/v1/auth/change-password",
        headers=headers,
        json={"old_password": "password", "new_password": "new-password"},
    )
    assert changed.status_code == 200, changed.text
    assert "token" in changed.json()
    assert_error(_me(client, headers), 401, "AUTHENTICATION_FAILED", www_authenticate=True)
    assert _me(client, bearer(changed.json()["token"])).status_code == 200
    assert login(client, "change.policy@test.com", "password").status_code == 401
    assert login(client, "change.policy@test.com", "new-password").status_code == 200


# ---------------------------------------------------------------------------
# 加入与退出租户
# ---------------------------------------------------------------------------


def test_plain_user_join_tenant_keeps_id_rotates_token_and_rejects_rejoin(client, root):
    """普通用户凭邀请码加入租户：保留账号 ID、轮换令牌，且不能重复加入或换租户。

    输入：client 与 root 夹具；创建两个租户，普通用户用第一个租户邀请码调用
    /auth/join-tenant，随后用本租户与其他租户邀请码再次加入。
    输出：首次加入 200，资料变为角色 TENANT_USER 且租户匹配、ID 不变、令牌
    更换且响应不含 invite_code；旧令牌 401、新令牌可用；重复加入均为 403
    FORBIDDEN 且最终仍属于原租户。
    """
    tenant = create_tenant(client, root["headers"], "Join Tenant")
    another = create_tenant(client, root["headers"], "Another Tenant")
    user = plain_user(client, "joiner@test.com", "Joiner")
    user_id = user["user"]["id"]

    response = client.post(
        "/api/v1/auth/join-tenant",
        headers=user["headers"],
        json={"invite_code": tenant["invite_code"]},
    )
    assert response.status_code == 200, response.text
    data = response.json()
    assert_user_profile(data["user"], "TENANT_USER", tenant=tenant)
    assert data["user"]["id"] == user_id
    assert data["token"] and data["token"] != user["token"]
    assert "invite_code" not in response.text

    assert_error(
        _me(client, user["headers"]), 401, "AUTHENTICATION_FAILED", www_authenticate=True
    )
    new_headers = bearer(data["token"])
    assert _me(client, new_headers).status_code == 200

    # 已是成员后，无论重复使用本租户码还是其他租户码都必须拒绝，不能直接换租户。
    for code in (tenant["invite_code"], another["invite_code"]):
        rejoin = client.post(
            "/api/v1/auth/join-tenant", headers=new_headers, json={"invite_code": code}
        )
        assert_error(rejoin, 403, "FORBIDDEN")

    me = _me(client, new_headers)
    assert me.status_code == 200, me.text
    assert me.json()["role"] == "TENANT_USER"
    assert me.json()["tenant"]["id"] == tenant["id"]


def test_join_tenant_rejects_invalid_unavailable_codes_without_changing_role(client, root):
    """加入接口拒绝不存在、空白、已停用租户或已重置的邀请码，且不改变用户角色。

    输入：client 与 root 夹具；准备正常/停用/已重置邀请码的租户与一个普通用户，
    依次用非法码、空串、空白、停用租户码和失效旧码调用加入接口。
    输出：每次均 400 INVALID_INVITE_CODE，且 /auth/me 仍为 USER、tenant 为 None；
    最后用有效租户码加入成功并变为 TENANT_USER。
    """
    tenant = create_tenant(client, root["headers"], "Invalid Join Tenant")
    disabled_tenant = create_tenant(client, root["headers"], "Disabled Join Tenant")
    reset_tenant = create_tenant(client, root["headers"], "Reset Join Tenant")
    user = plain_user(client, "invalid.joiner@test.com", "Invalid Joiner")

    reset = client.post(
        f"/api/v1/tenants/{reset_tenant['id']}/invite-code/reset", headers=root["headers"]
    )
    assert reset.status_code == 200, reset.text
    old_reset_code = reset_tenant["invite_code"]

    disable = client.patch(
        f"/api/v1/platform/tenants/{disabled_tenant['id']}/status",
        headers=root["headers"],
        json={"status": "DISABLED"},
    )
    assert disable.status_code == 200, disable.text

    for code in ("not-a-real-code", "", "   ", disabled_tenant["invite_code"], old_reset_code):
        response = client.post(
            "/api/v1/auth/join-tenant",
            headers=user["headers"],
            json={"invite_code": code},
        )
        assert_error(response, 400, "INVALID_INVITE_CODE")
        me = _me(client, user["headers"])
        assert me.status_code == 200, me.text
        assert me.json()["role"] == "USER"
        assert me.json()["tenant"] is None

    joined = client.post(
        "/api/v1/auth/join-tenant",
        headers=user["headers"],
        json={"invite_code": tenant["invite_code"]},
    )
    assert joined.status_code == 200, joined.text
    assert joined.json()["user"]["role"] == "TENANT_USER"


def test_join_tenant_rejects_extra_fields(client, root):
    """加入接口拒绝角色、租户、用户 ID 等额外字段及缺少邀请码的请求体。

    输入：client 与 root 夹具；普通用户提交含 invite_code 及 role/tenant_id/
    user_id 额外字段或空对象的 JSON。
    输出：每次均 422 VALIDATION_ERROR，且用户仍为 USER、tenant 为 None。
    """
    tenant = create_tenant(client, root["headers"], "Join Fields Tenant")
    user = plain_user(client, "join.fields@test.com", "Join Fields")
    bodies = [
        {"invite_code": tenant["invite_code"], "role": "TENANT_ADMIN"},
        {"invite_code": tenant["invite_code"], "tenant_id": tenant["id"]},
        {"invite_code": tenant["invite_code"], "user_id": user["user"]["id"]},
        {},
    ]
    for body in bodies:
        response = client.post("/api/v1/auth/join-tenant", headers=user["headers"], json=body)
        assert_error(response, 422, "VALIDATION_ERROR")
        me = _me(client, user["headers"])
        assert me.status_code == 200
        assert me.json()["role"] == "USER"
        assert me.json()["tenant"] is None


def test_join_tenant_only_allows_plain_users(client, root):
    """加入接口只允许普通用户调用，其他角色即使持有效邀请码也被拒绝且角色不变。

    输入：client 与 root 夹具；平台管理员、租户管理员、租户用户分别用另一租户
    的邀请码调用加入接口，最后普通用户调用。
    输出：前三者均 403 FORBIDDEN 且各自角色/租户不变（平台管理员仍为
    PLATFORM_ADMIN）；普通用户加入成功为 TENANT_USER。
    """
    tenant = create_tenant(client, root["headers"], "Join Role Tenant")
    other = create_tenant(client, root["headers"], "Join Role Other")
    admin = tenant_admin(client, root["headers"], tenant, "join.role.admin@test.com")
    member = tenant_user(client, tenant, "join.role.member@test.com")
    user = plain_user(client, "join.role.user@test.com")

    for actor in (root, admin, member):
        response = client.post(
            "/api/v1/auth/join-tenant",
            headers=actor["headers"],
            json={"invite_code": other["invite_code"]},
        )
        assert_error(response, 403, "FORBIDDEN")

    assert _me(client, admin["headers"]).json()["role"] == "TENANT_ADMIN"
    assert _me(client, member["headers"]).json()["role"] == "TENANT_USER"
    assert _me(client, member["headers"]).json()["tenant"]["id"] == tenant["id"]
    assert _me(client, root["headers"]).json()["role"] == "PLATFORM_ADMIN"

    allowed = client.post(
        "/api/v1/auth/join-tenant",
        headers=user["headers"],
        json={"invite_code": other["invite_code"]},
    )
    assert allowed.status_code == 200, allowed.text
    assert allowed.json()["user"]["role"] == "TENANT_USER"


def test_leave_tenant_converts_to_plain_user_and_allows_later_join(client, root):
    """租户用户退出后转为普通用户、令牌轮换、从成员列表移除，并可再次加入其他租户。

    输入：client 与 root 夹具；租户用户调用 /auth/leave-tenant，随后用旧/新令牌验证，
    并凭另一租户邀请码重新加入。
    输出：退出返回 200，用户资料为 USER 且无租户、ID/邮箱/显示名/状态保留、
    新令牌不同于旧令牌，旧令牌 401、新令牌 200；原租户成员列表不再包含该账号；
    原密码可登录为 USER；再次加入成功且 ID 不变、归属新租户、旧令牌再次失效。
    """
    tenant = create_tenant(client, root["headers"], "Leave Tenant")
    other = create_tenant(client, root["headers"], "Leave Other Tenant")
    member = tenant_user(client, tenant, "leaver@test.com", "Leaver")
    member_id = member["user"]["id"]

    response = client.post("/api/v1/auth/leave-tenant", headers=member["headers"])
    assert response.status_code == 200, response.text
    data = response.json()
    assert_user_profile(data["user"], "USER", tenant=None)
    assert data["user"]["id"] == member_id
    assert data["user"]["email"] == "leaver@test.com"
    assert data["user"]["display_name"] == "Leaver"
    assert data["user"]["status"] == "ACTIVE"
    assert data["token"] and data["token"] != member["token"]
    assert_error(
        _me(client, member["headers"]), 401, "AUTHENTICATION_FAILED", www_authenticate=True
    )

    new_headers = bearer(data["token"])
    assert _me(client, new_headers).status_code == 200

    # 旧租户成员列表不再包含该账号。
    members = client.get(f"/api/v1/tenants/{tenant['id']}/users", headers=root["headers"])
    assert members.status_code == 200, members.text
    assert member_id not in {item["id"] for item in members.json()["items"]}

    # 原账号、邮箱、密码和状态保留；账号重新以普通用户身份用原密码登录。
    logged_in = login_session(client, "leaver@test.com", "password")
    assert logged_in["user"]["id"] == member_id
    assert logged_in["user"]["role"] == "USER"
    assert logged_in["user"]["tenant"] is None

    # 退出后可以凭另一租户的邀请码重新加入，ID 不变。
    joined = client.post(
        "/api/v1/auth/join-tenant",
        headers=new_headers,
        json={"invite_code": other["invite_code"]},
    )
    assert joined.status_code == 200, joined.text
    assert joined.json()["user"]["id"] == member_id
    assert joined.json()["user"]["role"] == "TENANT_USER"
    assert joined.json()["user"]["tenant"]["id"] == other["id"]
    assert_error(_me(client, new_headers), 401, "AUTHENTICATION_FAILED", www_authenticate=True)


def test_leave_tenant_role_restrictions_and_demotion_flow(client, root):
    """退出接口只允许租户用户调用；被解除任命的租户管理员可先降级再退出。

    输入：client 与 root 夹具；平台管理员、租户管理员、普通用户先尝试退出；
    平台再将管理员降级为 TENANT_USER，其重新登录后退出；普通成员随后退出。
    输出：前三种角色退出均 403 FORBIDDEN 且原令牌仍可用；降级后退出返回 200
    并转为 USER/无租户；普通成员退出同样转为 USER。
    """
    tenant = create_tenant(client, root["headers"], "Leave Role Tenant")
    member = tenant_user(client, tenant, "leave.role.member@test.com")
    admin = tenant_admin(client, root["headers"], tenant, "leave.role.admin@test.com")
    user = plain_user(client, "leave.role.user@test.com")

    # 平台管理员、租户管理员、普通用户均不能主动退出租户。
    for actor in (root, admin, user):
        response = client.post("/api/v1/auth/leave-tenant", headers=actor["headers"])
        assert_error(response, 403, "FORBIDDEN")
        assert _me(client, actor["headers"]).status_code == 200

    # 管理员必须先被平台解除任命，随后才能退出并转为普通用户。
    demote = client.patch(
        f"/api/v1/platform/tenants/{tenant['id']}/users/{admin['user']['id']}/role",
        headers=root["headers"],
        json={"role": "TENANT_USER"},
    )
    assert demote.status_code == 200, demote.text
    demoted = login_session(client, "leave.role.admin@test.com", "password")
    assert demoted["user"]["role"] == "TENANT_USER"
    response = client.post("/api/v1/auth/leave-tenant", headers=demoted["headers"])
    assert response.status_code == 200, response.text
    assert response.json()["user"]["role"] == "USER"
    assert response.json()["user"]["tenant"] is None

    member_response = client.post("/api/v1/auth/leave-tenant", headers=member["headers"])
    assert member_response.status_code == 200, member_response.text
    assert member_response.json()["user"]["role"] == "USER"


# ---------------------------------------------------------------------------
# JWT
# ---------------------------------------------------------------------------


def test_access_token_contains_only_expected_claims_and_uses_hs256(client):
    """访问令牌使用 HS256，且仅包含 sub/ver/iat/exp 四个声明。

    输入：client；注册普通用户并解析其登录令牌头与负载（不验签）。
    输出：断言算法为 HS256、声明集合恰为 {sub, ver, iat, exp}、sub 为用户 ID、
    ver 为整数 1，ver/iat/exp 均为 int，当前时间位于 iat 与 exp 之间，有效期为
    测试配置的 8 小时（28800 秒）。
    """
    user = plain_user(client, "jwt.structure@test.com", "JWT User")
    token = user["token"]
    header = jwt.get_unverified_header(token)
    assert header["alg"] == "HS256"
    payload = jwt.decode(
        token,
        options={
            "verify_signature": False,
            "verify_exp": False,
            "verify_iat": False,
            "verify_aud": False,
        },
    )
    assert set(payload) == {"sub", "ver", "iat", "exp"}
    assert payload["sub"] == user["user"]["id"]
    assert payload["ver"] == 1
    for name in ("ver", "iat", "exp"):
        assert type(payload[name]) is int, (name, payload[name])
    now = time.time()
    assert payload["iat"] <= now < payload["exp"]
    assert payload["exp"] - payload["iat"] == 8 * 3600


def test_access_token_expiry_honors_configured_hours(client, monkeypatch):
    """令牌有效期遵循配置的 JWT_EXPIRE_HOURS。

    输入：client 与 monkeypatch；临时将 JWT_EXPIRE_HOURS 设为 2 并清理配置缓存后
    以 root 登录。
    输出：解码令牌后断言 exp - iat 等于 2 小时（7200 秒）。
    """
    monkeypatch.setenv("JWT_EXPIRE_HOURS", "2")
    get_settings.cache_clear()
    session = login_session(client, ROOT_EMAIL, ROOT_PASSWORD)
    token = session["token"]
    payload = jwt.decode(
        token,
        options={"verify_signature": False, "verify_exp": False, "verify_iat": False},
    )
    assert payload["exp"] - payload["iat"] == 2 * 3600


def test_default_jwt_algorithm_is_hs256(monkeypatch):
    """未设置 JWT_ALGORITHM 时配置默认使用 HS256。

    输入：monkeypatch；临时删除环境变量 JWT_ALGORITHM 后构造 Settings。
    输出：断言 jwt_algorithm 为 "HS256"。
    """
    monkeypatch.delenv("JWT_ALGORITHM", raising=False)
    assert Settings().jwt_algorithm == "HS256"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("hs256", "HS256"), ("hs384", "HS384"), ("hs512", "HS512")],
    ids=["hs256", "hs384", "hs512"],
)
def test_jwt_algorithm_normalizes_case(monkeypatch, raw, expected):
    """JWT_ALGORITHM 大小写不敏感，加载后规范化为大写算法名。

    输入：monkeypatch；临时将 JWT_ALGORITHM 设为小写算法名后构造 Settings。
    输出：断言 jwt_algorithm 为对应的大写算法名。
    """
    monkeypatch.setenv("JWT_ALGORITHM", raw)
    assert Settings().jwt_algorithm == expected


@pytest.mark.parametrize("raw", ["none", "RS256", "ABC", ""], ids=["none", "rs256", "abc", "empty"])
def test_invalid_jwt_algorithm_fails_settings_validation(monkeypatch, raw):
    """非法 JWT_ALGORITHM 在配置加载时报带合法取值的校验错误。

    输入：monkeypatch；临时把 JWT_ALGORITHM 设为 none/RS256/ABC/空串并清理配置缓存。
    输出：断言 get_settings() 抛出 ValidationError，消息含合法算法 HS256/HS384/HS512。
    清理：无论是否抛出异常都再次清理配置缓存。
    """
    monkeypatch.setenv("JWT_ALGORITHM", raw)
    get_settings.cache_clear()
    try:
        with pytest.raises(ValidationError, match="JWT_ALGORITHM 必须是 HS256/HS384/HS512 之一"):
            get_settings()
    finally:
        get_settings.cache_clear()


@pytest.mark.parametrize("algorithm", ["HS384", "HS512"], ids=["hs384", "hs512"])
def test_configured_algorithm_signs_and_verifies_tokens(client, monkeypatch, algorithm):
    """JWT_ALGORITHM 配置为 HS384/HS512 时按该算法签发并校验令牌，其他 HMAC 算法被拒绝。

    输入：client 与 monkeypatch；临时设置 JWT_ALGORITHM 并清理配置缓存后注册普通用户，
    再用同一密钥和另一 HMAC 算法（HS256）签发同载荷令牌。
    输出：断言签发令牌头 alg 等于配置算法、正确算法令牌可访问 /auth/me 并可被
    decode_access_token 解析；其他算法令牌访问 /auth/me 返回 401 且 decode_access_token
    抛出 InvalidAlgorithmError。
    清理：测试结束清理配置缓存，环境变量由 monkeypatch 恢复。
    """
    monkeypatch.setenv("JWT_ALGORITHM", algorithm)
    get_settings.cache_clear()
    try:
        user = plain_user(client, f"jwt.{algorithm.lower()}@test.com", "Configured Algorithm")
        token = user["token"]
        assert jwt.get_unverified_header(token)["alg"] == algorithm
        payload = jwt.decode(
            token,
            TEST_JWT_SECRET,
            algorithms=[algorithm],
            options={"verify_iat": False, "verify_exp": False},
        )
        assert _me(client, user["headers"]).status_code == 200
        assert decode_access_token(token)[0] == uuid.UUID(user["user"]["id"])

        other_token = _sign(payload, algorithm="HS256")
        assert_error(
            _me(client, bearer(other_token)), 401, "AUTHENTICATION_FAILED", www_authenticate=True
        )
        with pytest.raises(jwt.InvalidAlgorithmError):
            decode_access_token(other_token)
    finally:
        get_settings.cache_clear()


def test_invalid_tokens_are_rejected(client):
    """各类非法 JWT 均被拒绝为 401，且合法令牌仍可正常访问。

    输入：client；注册普通用户后，基于合法声明构造错密钥、HS384/HS512、alg=none、
    过期、iat 未生效、额外 role 声明、缺 exp/iat/ver/sub、ver/iat/exp 类型错误、
    exp 不晚于 iat、ver 值非法、sub 非字符串 UUID 或指向不存在用户等 22 种令牌
    访问 /auth/me。
    输出：所有非法令牌均断言 401 AUTHENTICATION_FAILED 且带 Bearer 质询；
    用户合法令牌仍返回 200，证明拒绝来自各自令牌问题。
    """
    user = plain_user(client, "jwt.invalid@test.com", "Invalid JWT")
    user_id = user["user"]["id"]
    now = int(time.time())
    base = {"sub": user_id, "ver": 1, "iat": now, "exp": now + 3600}

    without = lambda **changes: {**base, **changes}  # noqa: E731
    drop = lambda name: {key: value for key, value in base.items() if key != name}  # noqa: E731
    tokens = {
        "wrong-secret": _sign(base, "another-secret-key-" + "y" * 40),
        "hs384": _sign(base, algorithm="HS384"),
        "hs512": _sign(base, algorithm="HS512"),
        "alg-none": _sign(base, key=None, algorithm="none"),
        "expired": _sign(without(iat=now - 7200, exp=now - 1)),
        "not-yet-valid-iat": _sign(without(iat=now + 3600, exp=now + 7200)),
        "extra-claim": _sign(without(role="PLATFORM_ADMIN")),
        "missing-exp": _sign(drop("exp")),
        "missing-iat": _sign(drop("iat")),
        "missing-ver": _sign(drop("ver")),
        "missing-sub": _sign(drop("sub")),
        "string-ver": _sign(without(ver="1")),
        "boolean-ver": _sign(without(ver=True)),
        "string-iat": _sign(without(iat=str(now))),
        "boolean-iat": _sign(without(iat=True)),
        "float-exp": _sign(without(exp=now + 3600.5)),
        "exp-not-after-iat": _sign(without(iat=now, exp=now)),
        "wrong-version": _sign(without(ver=2)),
        "zero-version": _sign(without(ver=0)),
        "non-uuid-subject": _sign(without(sub="not-a-uuid")),
        "numeric-subject": _sign(without(sub=12345)),
        "unknown-subject": _sign(without(sub=str(uuid.uuid4()))),
    }
    for name, token in tokens.items():
        response = _me(client, bearer(token))
        assert_error(response, 401, "AUTHENTICATION_FAILED", www_authenticate=True)

    # 合法令牌仍然有效，说明以上拒绝均来自各自的令牌字段/签名问题。
    assert _me(client, user["headers"]).status_code == 200


@pytest.mark.anyio
async def test_auth_services_issue_tokens_only_after_transaction_commit(client, root, monkeypatch):
    """登录、注册、加入、退出、改密均在事务提交成功后才调用令牌签发函数。

    输入：client、root 与 monkeypatch 夹具；先用接口准备租户和四类账号，再包装
    service.auth 使用的 create_unit_of_work 与 create_access_token，在事务提交完成
    和签发时分别记录事件，依次直接调用注册、登录、加入、退出、改密服务。
    输出：无返回值；每次服务调用的事件顺序都断言为 ["commit", "signed"]，证明签发
    发生在工作单元提交之后。
    异常：事件顺序不符时抛出 AssertionError。
    """
    tenant = create_tenant(client, root["headers"], "Commit Order Tenant")
    plain_user(client, "commit.login@test.com", "Commit Login")
    join_member = plain_user(client, "commit.join@test.com", "Commit Join")
    leave_member = tenant_user(client, tenant, "commit.leave@test.com", "Commit Leave")
    password_member = plain_user(client, "commit.password@test.com", "Commit Password")
    join_actor = await identity.authenticate(join_member["token"])
    leave_actor = await identity.authenticate(leave_member["token"])
    password_actor = await identity.authenticate(password_member["token"])

    events: list[str] = []
    real_create_unit_of_work = auth_service.create_unit_of_work

    class _TrackingUnitOfWork:
        """包装真实工作单元，在正常退出（提交完成）后记录 commit 事件。"""

        def __init__(self, inner):
            self._inner = inner

        async def __aenter__(self):
            return await self._inner.__aenter__()

        async def __aexit__(self, exc_type, exc, tb):
            result = await self._inner.__aexit__(exc_type, exc, tb)
            if exc_type is None:
                events.append("commit")
            return result

        async def commit(self):
            await self._inner.commit()

        async def rollback(self):
            await self._inner.rollback()

    def tracking_unit_of_work():
        return _TrackingUnitOfWork(real_create_unit_of_work())

    original_create = auth_service.create_access_token

    def tracking_create(user_id, version):
        events.append("signed")
        return original_create(user_id, version)

    monkeypatch.setattr(auth_service, "create_unit_of_work", tracking_unit_of_work)
    monkeypatch.setattr(auth_service, "create_access_token", tracking_create)

    async def assert_signed_after_commit(operation):
        events.clear()
        await operation()
        assert events == ["commit", "signed"], events

    await assert_signed_after_commit(
        lambda: auth_service.register(
            RegisterCommand(
                email="commit.order@test.com", display_name="Commit Order", password="password"
            )
        )
    )
    await assert_signed_after_commit(
        lambda: auth_service.login(
            LoginCommand(email="commit.login@test.com", password="password")
        )
    )
    await assert_signed_after_commit(
        lambda: auth_service.join_tenant(
            JoinTenantCommand(invite_code=tenant["invite_code"]), join_actor
        )
    )
    await assert_signed_after_commit(lambda: auth_service.leave_tenant(leave_actor))
    await assert_signed_after_commit(
        lambda: auth_service.change_password(
            ChangePasswordCommand(old_password="password", new_password="new-password"),
            password_actor,
        )
    )


@pytest.mark.anyio
async def test_lifespan_rejects_short_jwt_secret(monkeypatch):
    """应用启动校验拒绝短于 32 个字符的 JWT 密钥。

    输入：monkeypatch；临时把 JWT_SECRET_KEY 设为 31 个字符，并在测试前后清理配置缓存。
    输出：无返回值；断言进入 lifespan 时抛出 RuntimeError，消息包含 JWT_SECRET_KEY。
    异常：未抛出 RuntimeError 或消息不符时测试失败。
    """
    from backend.main import app, lifespan

    monkeypatch.setenv("JWT_SECRET_KEY", "x" * 31)
    get_settings.cache_clear()
    try:
        with pytest.raises(RuntimeError, match="JWT_SECRET_KEY"):
            async with lifespan(app):
                pass
    finally:
        get_settings.cache_clear()


# ---------------------------------------------------------------------------
# 登录限流
# ---------------------------------------------------------------------------


def test_login_rate_limit_by_email_survives_ip_change(client, env):
    """按邮箱的登录失败计数在更换来源 IP 后仍生效。

    输入：client 与 env 夹具；对 root 邮箱连续 10 次使用错误密码登录，再用正确
    密码登录，最后用 env.make_client("10.0.0.8") 从另一 IP 用正确密码登录。
    输出：前 10 次均 401 INVALID_CREDENTIALS；正确密码请求返回 429
    TOO_MANY_LOGIN_ATTEMPTS；换 IP 后仍为 429。
    """
    for _ in range(10):
        response = login(client, ROOT_EMAIL, "wrong-password")
        assert_error(response, 401, "INVALID_CREDENTIALS", www_authenticate=True)

    blocked = login(client, ROOT_EMAIL, ROOT_PASSWORD)
    assert_error(blocked, 429, "TOO_MANY_LOGIN_ATTEMPTS")

    # 同一邮箱的失败计数独立于 IP：换来源后正确密码仍被拒绝。
    other_ip = env.make_client("10.0.0.8")
    assert_error(login(other_ip, ROOT_EMAIL, ROOT_PASSWORD), 429, "TOO_MANY_LOGIN_ATTEMPTS")


def test_login_rate_limit_by_ip_across_different_emails(client, env):
    """按 IP 的登录失败计数跨不同邮箱累计，换 IP 后不受影响。

    输入：client 与 env 夹具；从默认 IP 对 10 个不同邮箱各失败一次，再用 root
    正确密码登录，最后从 10.0.0.9 用 root 正确密码登录。
    输出：10 次失败均为 401 INVALID_CREDENTIALS；同 IP 正确密码返回 429
    TOO_MANY_LOGIN_ATTEMPTS；不同 IP 登录返回 200。
    """
    for index in range(10):
        response = login(client, f"unknown{index}@test.com", "wrong-password")
        assert_error(response, 401, "INVALID_CREDENTIALS", www_authenticate=True)

    blocked = login(client, ROOT_EMAIL, ROOT_PASSWORD)
    assert_error(blocked, 429, "TOO_MANY_LOGIN_ATTEMPTS")

    other_ip = env.make_client("10.0.0.9")
    allowed = login(other_ip, ROOT_EMAIL, ROOT_PASSWORD)
    assert allowed.status_code == 200, allowed.text


def test_login_rate_limit_clears_after_sixty_second_window(client):
    """登录失败计数在 60 秒窗口滑过后恢复，可再次成功登录。

    输入：client；对 root 连续 10 次错误密码使其被限流，然后直接调整 limiter 内部
    存储中的时间戳各减 61 秒（兼容 list/tuple/deque，加锁操作）。
    输出：限流后正确密码为 429；若限流器内部结构不符合预期则 pytest.skip；
    否则时间戳推进后正确密码登录返回 200。
    """
    for _ in range(10):
        assert login(client, ROOT_EMAIL, "wrong-password").status_code == 401
    assert login(client, ROOT_EMAIL, ROOT_PASSWORD).status_code == 429

    attempts = getattr(limiter, "attempts", None)
    lock = getattr(limiter, "lock", None)
    shifted = 0
    if isinstance(attempts, dict):
        if lock is not None:
            lock.acquire()
        try:
            for key, stamps in list(attempts.items()):
                if isinstance(stamps, list):
                    attempts[key] = [stamp - 61 for stamp in stamps]
                    shifted += 1
                elif isinstance(stamps, tuple):
                    attempts[key] = tuple(stamp - 61 for stamp in stamps)
                    shifted += 1
                elif isinstance(stamps, deque):
                    attempts[key] = deque(stamp - 61 for stamp in stamps)
                    shifted += 1
        finally:
            if lock is not None:
                lock.release()
    if shifted == 0:
        pytest.skip("限流器内部存储结构不符合预期，无法推进 60 秒窗口")

    allowed = login(client, ROOT_EMAIL, ROOT_PASSWORD)
    assert allowed.status_code == 200, allowed.text
