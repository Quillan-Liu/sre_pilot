"""SQLAlchemy 租户仓储适配器：实现租户端口契约，把 ORM 行映射为领域租户。

输入：AsyncSession（当前工作单元的会话）、领域查询条件；输出：领域租户或 None。
唯一约束冲突在本适配器内从 IntegrityError 判定并转换为端口异常 InviteCodeConflict。
"""

from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from backend.service.domain.user import Tenant as DomainTenant
from backend.infra.models import Tenant as TenantModel
from backend.service.ports.errors import InviteCodeConflict


def is_invite_conflict(exc: IntegrityError) -> bool:
    """判断完整性约束异常是否由租户邀请码重复引起。

    输入：exc（IntegrityError，flush/提交时捕获的唯一约束异常）。
    输出：bool，是否应转换为 InviteCodeConflict 并重试。
    """
    orig = exc.orig
    message = str(orig)
    if getattr(orig, "sqlstate", None) == "23505" and "invite" in message.lower():
        return True
    return "tenants.invite_code" in message or "tenants_invite_code" in message


def _to_tenant(row) -> DomainTenant:
    """把 ORM 租户行映射为完整领域租户。

    输入：row（Tenant ORM 行，调用方保证非 None）。
    输出：DomainTenant，包含编号、名称、状态、邀请码与创建/更新时间。
    """
    return DomainTenant(
        id=row.id,
        name=row.name,
        status=row.status,
        invite_code=row.invite_code,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


class SqlAlchemyTenantRepository:
    """TenantRepository 端口的 SQLAlchemy 实现，负责加锁、写入、冲突判定与分页。"""

    def __init__(self, db: AsyncSession) -> None:
        """保存当前工作单元的异步会话。输入：db（AsyncSession）。输出：None。"""
        self._db = db

    async def lock_by_id(self, tenant_id: UUID) -> DomainTenant | None:
        """按编号加行锁并重新读取租户。

        输入：tenant_id（UUID）。输出：DomainTenant | None，锁定后的领域租户或 None。
        """
        row = await self._db.get(
            TenantModel, tenant_id, with_for_update=True, populate_existing=True
        )
        return _to_tenant(row) if row is not None else None

    async def lock_active_by_invite_code(self, invite_code: str) -> DomainTenant | None:
        """按邀请码加行锁，仅查询启用的租户。

        输入：invite_code（str，去空白后的邀请码）。
        输出：DomainTenant | None，邀请码无效或租户已停用时为 None。
        """
        row = await self._db.scalar(
            select(TenantModel).where(
                TenantModel.invite_code == invite_code, TenantModel.status == "ACTIVE"
            ).with_for_update()
        )
        return _to_tenant(row) if row is not None else None

    async def create(self, *, name: str, invite_code: str, status: str) -> DomainTenant:
        """创建租户并通过 flush 取回数据库生成的编号与时间字段。

        输入：租户名称、邀请码与启停状态。
        输出：DomainTenant，已写入当前事务的领域租户。
        抛出：InviteCodeConflict（邀请码唯一约束冲突）；其他 IntegrityError 原样抛出。
        """
        row = TenantModel(name=name, invite_code=invite_code, status=status)
        self._db.add(row)
        try:
            await self._db.flush()
        except IntegrityError as exc:
            if is_invite_conflict(exc):
                raise InviteCodeConflict() from None
            raise
        return _to_tenant(row)

    async def save(self, tenant: DomainTenant) -> DomainTenant:
        """把领域租户名称、状态与邀请码写回当前会话，flush 后刷新时间字段。

        输入：tenant（DomainTenant，包含最新字段值的领域租户）。
        输出：DomainTenant，刷新 updated_at 后的领域租户。
        抛出：InviteCodeConflict（邀请码唯一约束冲突）；其他 IntegrityError 原样抛出。
        """
        row = await self._db.get(TenantModel, tenant.id)
        if row is None:
            raise LookupError("租户不存在")
        row.name = tenant.name
        row.status = tenant.status
        row.invite_code = tenant.invite_code
        try:
            await self._db.flush()
        except IntegrityError as exc:
            if is_invite_conflict(exc):
                raise InviteCodeConflict() from None
            raise
        # onupdate 生成的 updated_at 在 flush 后过期，先刷新再映射领域对象。
        await self._db.refresh(row)
        return _to_tenant(row)

    async def list_page(
        self, *, keyword: str, page: int, page_size: int
    ) -> tuple[list[DomainTenant], int]:
        """按名称关键字分页查询租户，按创建时间倒序和主键稳定排序。

        输入：名称关键字、页码与每页数量。
        输出：tuple[list[Tenant], int]，本页领域租户与过滤后总数。
        """
        stmt = select(TenantModel)
        if keyword:
            stmt = stmt.where(TenantModel.name.icontains(keyword, autoescape=True))
        total = await self._db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
        rows_stmt = stmt.order_by(TenantModel.created_at.desc(), TenantModel.id)
        rows = (
            await self._db.scalars(rows_stmt.limit(page_size).offset((page - 1) * page_size))
        ).all()
        return [_to_tenant(row) for row in rows], total
