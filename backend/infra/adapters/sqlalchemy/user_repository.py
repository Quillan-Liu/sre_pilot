"""SQLAlchemy 用户仓储适配器：实现用户端口契约，把 ORM 行映射为领域对象。

输入：AsyncSession（当前工作单元的会话）、领域查询条件；输出：领域账号/凭据/成员或 None。
所有 SQL、ORM 映射与 PostgreSQL 插入语义都留在本适配器，service 不接触 ORM。
"""

from datetime import datetime
from uuid import UUID

from sqlalchemy import func, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from backend.service.domain.user import Member as DomainMember
from backend.service.domain.user import Tenant as DomainTenant
from backend.service.domain.user import User as DomainUser
from backend.service.domain.user import UserCredential
from backend.infra.models import Tenant as TenantModel
from backend.infra.models import User as UserModel


def _to_tenant(row) -> DomainTenant:
    """把 ORM 租户行映射为含邀请码与时间字段的领域租户。

    输入：row（Tenant ORM 行或 None，调用方保证非 None）。
    输出：DomainTenant，完整租户字段。
    """
    return DomainTenant(
        id=row.id,
        name=row.name,
        status=row.status,
        invite_code=row.invite_code,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _to_user(row) -> DomainUser:
    """把已加载租户关系的 ORM 账号行映射为领域账号。

    输入：row（User ORM 行，tenant 关系已加载或为 None）。
    输出：DomainUser，不包含密码哈希。
    """
    return DomainUser(
        id=row.id,
        email=row.email,
        display_name=row.display_name,
        role=row.role,
        status=row.status,
        tenant_id=row.tenant_id,
        tenant=_to_tenant(row.tenant) if row.tenant is not None else None,
        token_version=row.token_version,
        last_login_at=row.last_login_at,
        created_at=row.created_at,
    )


def _to_member(row) -> DomainMember:
    """把 ORM 账号行映射为租户成员摘要，不访问租户关系。

    输入：row（User ORM 行）。输出：DomainMember（编号、显示名、角色、状态）。
    """
    return DomainMember(
        id=row.id,
        display_name=row.display_name,
        role=row.role,
        status=row.status,
    )


class SqlAlchemyUserRepository:
    """UserRepository 端口的 SQLAlchemy 实现，在会话内预加载租户并完成对象映射。"""

    def __init__(self, db: AsyncSession) -> None:
        """保存当前工作单元的异步会话。输入：db（AsyncSession）。输出：None。"""
        self._db = db

    async def get_with_tenant(self, user_id: UUID) -> DomainUser | None:
        """按编号查询账号并映射为领域对象。

        输入：user_id（UUID，账号编号）。
        输出：DomainUser | None，含已加载租户的领域账号；账号不存在时为 None。
        """
        row = await self._db.get(
            UserModel, user_id, options=[selectinload(UserModel.tenant)]
        )
        return _to_user(row) if row is not None else None

    async def get_credential_by_email(self, email: str) -> UserCredential | None:
        """按规范化邮箱查询登录凭据并映射为领域账号加密码哈希。

        输入：email（str，已规范化邮箱）。
        输出：UserCredential | None，账号不存在时为 None；账号的租户关系已加载。
        """
        row = await self._db.scalar(
            select(UserModel)
            .where(UserModel.email == email)
            .options(selectinload(UserModel.tenant))
        )
        if row is None:
            return None
        return UserCredential(user=_to_user(row), password_hash=row.password_hash)

    async def exists_by_email(self, email: str) -> bool:
        """判断邮箱是否已被账号占用，仅查询账号编号。

        输入：email（str，已规范化邮箱）。输出：bool。
        """
        return await self._db.scalar(
            select(UserModel.id).where(UserModel.email == email)
        ) is not None

    async def insert_if_absent(
        self,
        *,
        email: str,
        display_name: str,
        password_hash: str,
        role: str,
        tenant_id: UUID | None,
        last_login_at: datetime,
    ) -> DomainUser | None:
        """使用 PostgreSQL ON CONFLICT DO NOTHING 仅对邮箱冲突静默插入账号。

        输入：规范化邮箱、显示名、密码哈希、角色、租户编号与最近登录时间。
        输出：User | None，创建成功返回刷新租户关系后的领域账号，邮箱冲突返回 None。
        其他约束冲突不被吞掉，由数据库原样抛出。
        """
        stmt = pg_insert(UserModel).values(
            email=email,
            display_name=display_name,
            password_hash=password_hash,
            role=role,
            tenant_id=tenant_id,
            last_login_at=last_login_at,
        ).on_conflict_do_nothing(index_elements=[UserModel.email]).returning(UserModel)
        row = await self._db.scalar(stmt)
        if row is None:
            return None
        # 会话内显式加载租户关系，供领域映射读取，避免异步上下文触发隐式懒加载。
        await self._db.refresh(row, ["tenant"])
        return _to_user(row)

    async def lock_with_tenant(self, user_id: UUID) -> DomainUser | None:
        """按编号加行锁并重新读取账号（含租户）。

        输入：user_id（UUID）。输出：DomainUser | None，锁定后的领域账号或 None。
        """
        row = await self._db.get(
            UserModel,
            user_id,
            with_for_update=True,
            populate_existing=True,
            options=[selectinload(UserModel.tenant)],
        )
        return _to_user(row) if row is not None else None

    async def lock_credential_with_tenant(self, user_id: UUID) -> UserCredential | None:
        """按编号加行锁并读取登录凭据（含租户与密码哈希）。

        输入：user_id（UUID）。输出：UserCredential | None。
        """
        row = await self._db.get(
            UserModel,
            user_id,
            with_for_update=True,
            populate_existing=True,
            options=[selectinload(UserModel.tenant)],
        )
        if row is None:
            return None
        return UserCredential(user=_to_user(row), password_hash=row.password_hash)

    async def lock_many_with_tenant(self, *user_ids: UUID | None) -> dict[UUID, DomainUser | None]:
        """按编号字符串排序依次加行锁，保证并发操作以相同顺序获取锁。

        输入：user_ids（UUID | None，可变参数，忽略 None 与重复值）。
        输出：dict[UUID, DomainUser | None]，按编号索引的领域账号（含租户）。
        """
        locked: dict[UUID, DomainUser | None] = {}
        for user_id in sorted({uid for uid in user_ids if uid is not None}, key=str):
            row = await self._db.get(
                UserModel,
                user_id,
                with_for_update=True,
                populate_existing=True,
                options=[selectinload(UserModel.tenant)],
            )
            locked[user_id] = _to_user(row) if row is not None else None
        return locked

    async def save(self, user: DomainUser, *, password_hash: str | None = None) -> None:
        """把领域账号的可变业务字段写回当前会话的 ORM 行，不主动提交。

        输入：
            user（DomainUser，包含最新字段值的领域账号）。
            password_hash（str | None，非 None 时同时更新密码哈希）。
        输出：None，不返回值；仅在租户归属变化时更新租户关系。
        """
        row = await self._db.get(UserModel, user.id)
        if row is None:
            raise LookupError("用户不存在")
        row.display_name = user.display_name
        row.role = user.role
        row.status = user.status
        row.token_version = user.token_version
        row.last_login_at = user.last_login_at
        if password_hash is not None:
            row.password_hash = password_hash
        # 仅在需变更归属时同步租户关系；目标租户在本会话中已通过锁定或查询加载。
        if row.tenant_id != user.tenant_id:
            row.tenant_id = user.tenant_id
            if user.tenant_id is None:
                row.tenant = None
            else:
                row.tenant = await self._db.get(TenantModel, user.tenant_id)

    async def list_page(
        self,
        *,
        keyword: str,
        role: str | None,
        status: str | None,
        tenant_id: UUID | None,
        page: int,
        page_size: int,
    ) -> tuple[list[DomainUser], int]:
        """分页查询全平台账号，按创建时间倒序和主键稳定排序并预加载租户。

        输入：关键字（显示名或邮箱模糊匹配）、可选角色/状态/租户筛选、页码与每页数量。
        输出：tuple[list[User], int]，本页领域账号与过滤后总数。
        """
        stmt = select(UserModel)
        if keyword:
            stmt = stmt.where(or_(
                UserModel.display_name.icontains(keyword, autoescape=True),
                UserModel.email.icontains(keyword, autoescape=True),
            ))
        if role:
            stmt = stmt.where(UserModel.role == role)
        if status:
            stmt = stmt.where(UserModel.status == status)
        if tenant_id is not None:
            stmt = stmt.where(UserModel.tenant_id == tenant_id)
        total = await self._db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
        rows_stmt = stmt.order_by(UserModel.created_at.desc(), UserModel.id).options(
            selectinload(UserModel.tenant)
        )
        rows = (
            await self._db.scalars(rows_stmt.limit(page_size).offset((page - 1) * page_size))
        ).all()
        return [_to_user(row) for row in rows], total

    async def list_members_page(
        self, *, tenant_id: UUID, keyword: str, page: int, page_size: int
    ) -> tuple[list[DomainMember], int]:
        """分页查询指定租户成员摘要，仅按显示名筛选且不加载租户关系。

        输入：租户编号、显示名关键字、页码与每页数量。
        输出：tuple[list[Member], int]，本页成员摘要与过滤后总数。
        """
        stmt = select(UserModel).where(UserModel.tenant_id == tenant_id)
        if keyword:
            stmt = stmt.where(UserModel.display_name.icontains(keyword, autoescape=True))
        total = await self._db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
        rows_stmt = stmt.order_by(UserModel.created_at.desc(), UserModel.id)
        rows = (
            await self._db.scalars(rows_stmt.limit(page_size).offset((page - 1) * page_size))
        ).all()
        return [_to_member(row) for row in rows], total
