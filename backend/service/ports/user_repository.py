"""用户仓储端口：定义认证与管理业务所需的账号读取、写入与分页契约。

所有方法只使用领域对象与基础类型，不依赖 SQLAlchemy、ORM、查询对象或任何适配器。
输入：账号编号、邮箱、分页/筛选参数与领域对象；输出：领域账号/凭据/成员或 None。
"""

from __future__ import annotations

from datetime import datetime
from typing import Protocol
from uuid import UUID

from backend.service.domain.user import Member, User, UserCredential


class UserRepository(Protocol):
    """用户仓储端口：查询、加锁、创建、保存与分页均由适配器实现。"""

    async def get_with_tenant(self, user_id: UUID) -> User | None:
        """按编号读取账号并连同租户返回。输入：user_id。输出：领域账号或 None（不存在）。"""
        ...

    async def get_credential_by_email(self, email: str) -> UserCredential | None:
        """按规范化邮箱读取登录凭据（领域账号加密码哈希）。

        输入：email（str，已规范化邮箱）。输出：UserCredential | None（账号不存在时为 None）。
        """
        ...

    async def exists_by_email(self, email: str) -> bool:
        """判断邮箱是否已被账号占用。输入：email（str，已规范化邮箱）。输出：bool。"""
        ...

    async def insert_if_absent(
        self,
        *,
        email: str,
        display_name: str,
        password_hash: str,
        role: str,
        tenant_id: UUID | None,
        last_login_at: datetime,
    ) -> User | None:
        """按邮箱插入账号；邮箱并发冲突时不插入。

        输入：已规范化邮箱、显示名、密码哈希、角色、租户编号与最近登录时间。
        输出：User | None，创建成功返回含租户的领域账号，邮箱冲突返回 None。
        抛出：除邮箱唯一冲突外的数据库约束冲突由实现原样抛出。
        """
        ...

    async def lock_with_tenant(self, user_id: UUID) -> User | None:
        """按编号锁定并重新读取账号（行锁，含租户）。输入：user_id。输出：领域账号或 None。"""
        ...

    async def lock_credential_with_tenant(self, user_id: UUID) -> UserCredential | None:
        """按编号锁定并读取登录凭据（行锁，含租户与密码哈希）。

        输入：user_id。输出：UserCredential | None。
        """
        ...

    async def lock_many_with_tenant(self, *user_ids: UUID | None) -> dict[UUID, User | None]:
        """按编号排序依次锁定多个账号（行锁，含租户，忽略 None 与重复值）。

        输入：user_ids（UUID | None，可变参数）。输出：按编号索引的领域账号或 None。
        """
        ...

    async def save(self, user: User, *, password_hash: str | None = None) -> None:
        """保存领域账号的可变业务字段（显示名、角色、状态、租户归属、令牌版本、最近登录时间）。

        输入：
            user（User，包含最新字段值的领域账号）。
            password_hash（str | None，非 None 时同时更新密码哈希）。
        输出：None，不返回值；事务提交由工作单元负责。
        """
        ...

    async def list_page(
        self,
        *,
        keyword: str,
        role: str | None,
        status: str | None,
        tenant_id: UUID | None,
        page: int,
        page_size: int,
    ) -> tuple[list[User], int]:
        """分页查询全平台账号并按创建时间倒序、主键稳定排序。

        输入：关键字（显示名或邮箱模糊匹配）、可选角色/状态/租户筛选、页码与每页数量。
        输出：tuple[list[User], int]，本页领域账号（含租户）与过滤后总数。
        """
        ...

    async def list_members_page(
        self, *, tenant_id: UUID, keyword: str, page: int, page_size: int
    ) -> tuple[list[Member], int]:
        """分页查询指定租户成员摘要并按创建时间倒序、主键稳定排序。

        输入：租户编号、显示名关键字、页码与每页数量。
        输出：tuple[list[Member], int]，本页成员摘要与过滤后总数。
        """
        ...
