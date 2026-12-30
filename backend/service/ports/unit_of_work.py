"""工作单元端口：为一次业务操作提供事务边界与仓储访问，不泄漏数据库实现细节。

输入：无（由 service 进入上下文）。输出：进入后可通过 users 与 tenants 访问仓储。
"""

from __future__ import annotations

from types import TracebackType
from typing import Protocol, Self

from backend.service.ports.tenant_repository import TenantRepository
from backend.service.ports.user_repository import UserRepository


class UnitOfWork(Protocol):
    """异步工作单元契约：正常退出提交、异常回滚并释放资源；commit/rollback 供显式写事务使用。"""

    users: UserRepository
    tenants: TenantRepository

    async def __aenter__(self) -> Self:
        """开启工作单元并返回自身；进入后 users/tenants 可用于查询。"""
        ...

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        """结束工作单元：无异常时提交，有异常时回滚，最后释放资源。"""
        ...

    async def commit(self) -> None:
        """显式提交当前工作单元内的事务。"""
        ...

    async def rollback(self) -> None:
        """显式回滚当前工作单元内的事务。"""
        ...
