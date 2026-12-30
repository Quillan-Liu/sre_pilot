"""统一事务边界验收测试：async_session_scope 提交/回滚与提交失败重试、审计次数。

输入：pytest 的 env/client 等夹具，使用集中注入的指向随机临时库的异步会话工厂。
输出：无返回值；断言正常退出自动提交、异常退出自动回滚、邀请码冲突以新会话重试且审计只记录一次。
异常：行为不符时抛出 AssertionError。
"""

from __future__ import annotations

import logging
import uuid

import pytest
from sqlalchemy import select

from backend.infra import database as database_module
from backend.infra.models import Tenant, User
from backend.service import identity, management
from backend.service.commands import CreateTenantCommand, ResetInviteCodeCommand
from backend.tests.support import ROOT_EMAIL, create_tenant, login_session


class _Abort(BaseException):
    """用于验证 BaseException 也会触发作用域回滚的测试异常。"""


def _unique_code() -> str:
    """生成 22 位 URL 安全字符的测试邀请码，保证不与固定重复码冲突。"""
    return uuid.uuid4().hex[:22]


@pytest.mark.anyio
async def test_async_session_scope_commits_on_normal_exit(env):
    """作用域正常退出时自动提交，新会话可见块内新增账号。"""
    email = "scope.commit@test.com"
    async with database_module.async_session_scope() as db:
        db.add(User(email=email, display_name="Commit", role="USER", password_hash="not-used"))
        await db.flush()
        # 块内已可见本次事务的变更，但尚未提交。
        assert await db.scalar(select(User).where(User.email == email)) is not None

    async with env.session_factory() as db:
        assert await db.scalar(select(User).where(User.email == email)) is not None


@pytest.mark.anyio
async def test_async_session_scope_rolls_back_on_base_exception(env):
    """BaseException 退出时先回滚再原样抛出，块内 flush 的账号不落库。"""
    email = "scope.base.exception@test.com"
    with pytest.raises(_Abort):
        async with database_module.async_session_scope() as db:
            db.add(User(email=email, display_name="Abort", role="USER", password_hash="not-used"))
            await db.flush()
            raise _Abort()

    async with env.session_factory() as db:
        assert await db.scalar(select(User).where(User.email == email)) is None


@pytest.mark.anyio
async def test_create_tenant_retries_invite_conflict_and_audits_once(
    client, env, monkeypatch, caplog
):
    """create_tenant 遇邀请码冲突时每轮新会话重试，成功后只写一次审计；重试耗尽不写审计。"""
    root = login_session(client, ROOT_EMAIL)
    actor = await identity.authenticate(root["token"])
    existing = create_tenant(client, root["headers"], "Retry Existing Tenant")
    duplicate = existing["invite_code"]
    final_code = _unique_code()

    codes = iter([duplicate, duplicate, final_code])
    calls = []

    def fake_code():
        calls.append(None)
        return next(codes)

    monkeypatch.setattr(management, "generate_invite_code", fake_code)
    caplog.set_level(logging.INFO, logger="backend.audit")
    caplog.clear()

    tenant = await management.create_tenant(CreateTenantCommand(name="Retry Tenant"), actor)
    assert tenant.invite_code == final_code
    assert len(calls) == 3

    records = [r for r in caplog.records if r.name == "backend.audit"]
    assert len(records) == 1
    assert f"action=create_tenant target={tenant.id}" in records[0].getMessage()

    async with env.session_factory() as db:
        matches = (await db.scalars(select(Tenant).where(Tenant.name == "Retry Tenant"))).all()
        assert len(matches) == 1
        stored = await db.get(Tenant, tenant.id)
        assert stored is not None and stored.invite_code == final_code

    # 邀请码始终冲突时重试 INVITE_ATTEMPTS 次后失败，且不记录审计。
    def always_duplicate():
        calls.append(None)
        return duplicate

    monkeypatch.setattr(management, "generate_invite_code", always_duplicate)
    calls.clear()
    caplog.clear()
    with pytest.raises(RuntimeError):
        await management.create_tenant(CreateTenantCommand(name="Exhausted Tenant"), actor)
    assert len(calls) == management.INVITE_ATTEMPTS
    assert not [r for r in caplog.records if r.name == "backend.audit"]


@pytest.mark.anyio
async def test_reset_invite_code_retries_conflict_and_audits_once(
    client, env, monkeypatch, caplog
):
    """reset_invite_code 遇冲突以新会话重新加锁并生成新码，成功后只写一次审计。"""
    root = login_session(client, ROOT_EMAIL)
    actor = await identity.authenticate(root["token"])
    target = create_tenant(client, root["headers"], "Reset Retry Target")
    other = create_tenant(client, root["headers"], "Reset Retry Other")
    duplicate = other["invite_code"]
    final_code = _unique_code()

    codes = iter([duplicate, final_code])
    calls = []

    def fake_code():
        calls.append(None)
        return next(codes)

    monkeypatch.setattr(management, "generate_invite_code", fake_code)
    caplog.set_level(logging.INFO, logger="backend.audit")
    caplog.clear()

    tenant_id = uuid.UUID(target["id"])
    result = await management.reset_invite_code(
        ResetInviteCodeCommand(tenant_id=tenant_id), actor
    )
    assert result == final_code
    assert len(calls) == 2

    records = [r for r in caplog.records if r.name == "backend.audit"]
    assert len(records) == 1
    assert f"action=reset_invite_code target={tenant_id}" in records[0].getMessage()

    async with env.session_factory() as db:
        stored = await db.get(Tenant, tenant_id)
        assert stored is not None and stored.invite_code == final_code
