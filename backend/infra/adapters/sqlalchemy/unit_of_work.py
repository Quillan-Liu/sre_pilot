"""SQLAlchemy 工作单元适配器：把端口的事务契约绑定到 infra.database 的异步会话作用域。

输入：无。输出：进入后提供 users 与 tenants 仓储；正常退出提交、异常回滚，最后关闭会话。
提交时的邀请码唯一约束冲突在适配器内转换为端口异常 InviteCodeConflict，不向 service 泄漏
SQLAlchemy 异常类型。
"""

from __future__ import annotations

from typing import Self

from sqlalchemy.exc import IntegrityError

from backend.infra.adapters.sqlalchemy.tenant_repository import (
    SqlAlchemyTenantRepository,
    is_invite_conflict,
)
from backend.infra.adapters.sqlalchemy.user_repository import SqlAlchemyUserRepository
from backend.infra.database import async_session_scope
from backend.service.ports.errors import InviteCodeConflict
from backend.service.ports.tenant_repository import TenantRepository
from backend.service.ports.user_repository import UserRepository


class SqlAlchemyUnitOfWork:
    """UnitOfWork 端口的 SQLAlchemy 实现，复用 async_session_scope 的事务与关闭语义。"""

    users: UserRepository
    tenants: TenantRepository

    def __init__(self) -> None:
        """初始化尚未进入的工作单元。输入：无。输出：None。"""
        self._scope = None
        self._db = None

    async def __aenter__(self) -> Self:
        """进入 infra.database 的异步会话作用域并绑定用户/租户仓储。输入：无。输出：self。"""
        self._scope = async_session_scope()
        self._db = await self._scope.__aenter__()
        self.users = SqlAlchemyUserRepository(self._db)
        self.tenants = SqlAlchemyTenantRepository(self._db)
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        """退出会话作用域：正常退出提交、异常回滚并关闭会话。

        输入：异常信息。输出：None。
        提交阶段若因邀请码唯一约束失败，转换为 InviteCodeConflict 供 service 重试；
        其他异常原样传播。
        """
        try:
            await self._scope.__aexit__(exc_type, exc, tb)
        except IntegrityError as exc:
            if is_invite_conflict(exc):
                raise InviteCodeConflict() from None
            raise

    async def commit(self) -> None:
        """显式提交当前会话事务。输入：无。输出：None。"""
        await self._db.commit()

    async def rollback(self) -> None:
        """显式回滚当前会话事务。输入：无。输出：None。"""
        await self._db.rollback()
