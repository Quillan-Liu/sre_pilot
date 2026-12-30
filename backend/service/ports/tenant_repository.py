"""租户仓储端口：定义认证与管理业务所需的租户读取、加锁、创建、保存与分页契约。

所有方法只使用领域对象与基础类型，不依赖 SQLAlchemy、ORM、查询对象或任何适配器。
输入：租户编号、邀请码、名称与分页参数；输出：领域租户或 None。
"""

from __future__ import annotations

from typing import Protocol
from uuid import UUID

from backend.service.domain.user import Tenant


class TenantRepository(Protocol):
    """租户仓储端口：按编号/邀请码加锁读取、创建、保存与分页均由适配器实现。"""

    async def lock_by_id(self, tenant_id: UUID) -> Tenant | None:
        """按编号锁定并重新读取租户（行锁）。输入：tenant_id。输出：领域租户或 None（不存在）。"""
        ...

    async def lock_active_by_invite_code(self, invite_code: str) -> Tenant | None:
        """按邀请码锁定启用租户（行锁，仅 status=ACTIVE）。

        输入：invite_code（str，去除首尾空白后的邀请码）。
        输出：Tenant | None，邀请码不存在或租户未启用时为 None。
        """
        ...

    async def create(self, *, name: str, invite_code: str, status: str) -> Tenant:
        """创建租户并返回含数据库生成编号与时间字段的领域租户。

        输入：租户名称、邀请码与启停状态。
        输出：Tenant，已写入当前事务的领域租户。
        抛出：InviteCodeConflict（邀请码唯一约束冲突）；其他数据库冲突由实现原样抛出。
        """
        ...

    async def save(self, tenant: Tenant) -> Tenant:
        """保存领域租户的名称、状态与邀请码并返回刷新后的领域租户。

        输入：tenant（Tenant，包含最新字段值的领域租户）。
        输出：Tenant，已刷新时间字段的领域租户。
        抛出：InviteCodeConflict（邀请码唯一约束冲突）；其他数据库冲突由实现原样抛出。
        """
        ...

    async def list_page(
        self, *, keyword: str, page: int, page_size: int
    ) -> tuple[list[Tenant], int]:
        """按名称关键字分页查询租户并按创建时间倒序、主键稳定排序。

        输入：名称关键字、页码与每页数量。
        输出：tuple[list[Tenant], int]，本页领域租户与过滤后总数。
        """
        ...
