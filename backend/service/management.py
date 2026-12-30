"""平台与租户管理业务逻辑：租户、成员、状态、角色与邀请码操作及审计记录。

公共入口自行通过 runtime 提供一个工作单元（UnitOfWork），权限判断（平台管理员/租户角色）
与账号、令牌版本复核都在服务内完成；内部 helper 接收该工作单元并经 ports 的仓储访问领域对象，
不接触数据库驱动、对象映射、基础设施或 API 响应模型。写操作由工作单元在正常退出时统一提交；
需要提交失败后重试的流程在公共入口外层循环，每轮使用新工作单元重新加锁并生成数据。
审计日志只在公共入口确认事务提交成功后记录一次。
"""

from dataclasses import replace
from datetime import datetime, timezone

from backend.service.runtime import create_unit_of_work
from backend.core.exceptions import (
    AdminRemovalException,
    ForbiddenException,
    NotFoundException,
)
from backend.core.logger import get_audit_logger
from backend.service.domain.invite import generate_invite_code
from backend.service.domain.user import Tenant, User
from backend.service.ports.errors import InviteCodeConflict
from backend.service.commands import (
    CreateTenantCommand,
    GetInviteCodeCommand,
    ListMembersCommand,
    PlatformUserListCommand,
    RemoveMemberCommand,
    RenameTenantCommand,
    ResetInviteCodeCommand,
    SetMemberRoleCommand,
    SetTenantStatusCommand,
    SetUserStatusCommand,
    TenantListCommand,
)
from backend.service.identity import check_active, ensure_platform_admin
from backend.service.results import MemberPageResult, TenantPageResult, UserPageResult

# 审计 logger 由 core.log 统一提供：级别固定 INFO 并保留传播，handler 配置只在 configure_logging 中进行。
audit = get_audit_logger()

# 一个账号要么属于租户并使用租户角色，要么无租户并拥有平台或普通用户角色。
TENANT_ROLES = ("TENANT_ADMIN", "TENANT_USER")
# 邀请码由安全随机源生成，冲突概率极低；仍保留有限次重试以覆盖唯一约束冲突。
INVITE_ATTEMPTS = 5
# 平台修改账号状态前先读取目标归属，再按“租户、账号”顺序加锁；
# 若读取后归属发生变化则回滚并重试，避免遗漏新归属租户的锁。
LOCK_ATTEMPTS = 5


class _MembershipChanged(Exception):
    """单次加锁尝试中目标账号归属已变化，抛出以回滚本轮事务并交由公共入口重试。"""


def audit_log(actor_id, action, target_id):
    """记录管理操作的时间、操作者、动作和目标编号，不输出邀请码、令牌或密码。

    输入：
        actor_id（UUID，操作者编号）。
        action（str，操作名称）。
        target_id（UUID，目标编号）。
    输出：None，无返回值。
    """
    audit.info(
        "time=%s actor=%s action=%s target=%s",
        datetime.now(timezone.utc), actor_id, action, target_id,
    )


async def _lock_tenant(uow, tenant_id):
    """经租户仓储按编号加行锁并读取租户，不存在时抛出未找到。

    输入：
        uow（UnitOfWork，当前工作单元）。
        tenant_id（UUID，目标租户编号）。
    输出：Tenant，已锁定的领域租户。
    抛出：NotFoundException（404）租户不存在。
    """
    tenant = await uow.tenants.lock_by_id(tenant_id)
    if tenant is None:
        raise NotFoundException("租户不存在")
    return tenant


async def _lock_users(uow, *user_ids):
    """按编号排序依次锁定涉及的账号，保证并发操作以相同顺序获取锁而不互相等待。

    输入：
        uow（UnitOfWork，当前工作单元）。
        user_ids（UUID，需要锁定的账号编号，可含重复值）。
    输出：dict[UUID, User | None]，按编号索引的已锁定领域账号，不存在时为 None。
    """
    return await uow.users.lock_many_with_tenant(*user_ids)


async def _authorize_actor(uow, actor_id, version, locked, *, tenant_id=None, tenant_roles=()):
    """在锁定后复核操作者账号状态、令牌版本、角色和当前租户归属。

    平台管理员可以调用所有共享接口；租户角色只能访问与自身归属一致的租户，
    越租户访问返回未找到，角色权限不足返回禁止。普通用户无权访问租户接口。

    输入：
        uow（UnitOfWork，当前工作单元）。
        actor_id（UUID，操作者编号）。
        version（int，请求开始时操作者的令牌版本）。
        locked（dict[UUID, User | None]，已经锁定的账号）。
        tenant_id（UUID | None，路径中的租户编号；平台专属操作传 None）。
        tenant_roles（tuple[str, ...]，允许访问的租户角色）。
    输出：User，复核通过的当前操作者。
    抛出：AuthenticationException（401）、ForbiddenException（403）、NotFoundException（404）。
    """
    fresh = locked.get(actor_id)
    if fresh is None:
        fresh = await uow.users.lock_with_tenant(actor_id)
    fresh = check_active(fresh, version)
    if fresh.role == "PLATFORM_ADMIN":
        return fresh
    if tenant_id is None:
        raise ForbiddenException("需要平台管理员权限")
    if fresh.role not in TENANT_ROLES:
        raise ForbiddenException("需要租户成员权限")
    if fresh.tenant_id != tenant_id:
        raise NotFoundException("资源不存在")
    if fresh.role not in tenant_roles:
        raise ForbiddenException("无权进行此操作")
    return fresh


async def list_tenants(request: TenantListCommand, actor: User) -> TenantPageResult:
    """平台租户列表服务入口：仅平台管理员可调用，独立工作单元内按名称搜索并分页。

    输入：request（TenantListCommand，分页与关键字）；actor（User，已认证账号）。
    输出：TenantPageResult，含邀请码的租户列表、总数与分页信息。
    抛出：ForbiddenException（403）非平台管理员。
    """
    async with create_unit_of_work() as uow:
        return await _list_tenants(uow, actor, request)


async def _list_tenants(uow, actor, request: TenantListCommand) -> TenantPageResult:
    """为平台管理员按租户名称搜索并分页返回租户资料，包含可复制的邀请码。

    输入：uow（UnitOfWork，当前工作单元），actor（User，当前账号），request（TenantListCommand）。
    输出：TenantPageResult，含邀请码的租户列表、总数与分页信息。
    """
    ensure_platform_admin(actor)
    items, total = await uow.tenants.list_page(
        keyword=request.keyword.strip(),
        page=request.page,
        page_size=request.page_size,
    )
    return TenantPageResult(
        items=items, total=total, page=request.page, page_size=request.page_size
    )


async def create_tenant(request: CreateTenantCommand, actor: User) -> Tenant:
    """创建租户服务入口：仅平台管理员可调用，独立事务内创建启用租户并生成邀请码。

    输入：request（CreateTenantCommand，租户名称）；actor（User，已认证账号）。
    输出：Tenant，新建租户的领域对象（含邀请码）。
    抛出：ForbiddenException（403）、AuthenticationException（401）、RuntimeError（邀请码重试耗尽）。

    每轮使用新的工作单元：写入时若邀请码唯一约束冲突则回滚并以新工作单元重试，
    最多 INVITE_ATTEMPTS 次；其他冲突原样抛出。审计日志只在最终提交成功后记录一次。
    """
    actor_id = actor.id
    for _ in range(INVITE_ATTEMPTS):
        try:
            async with create_unit_of_work() as uow:
                tenant = await _create_tenant(uow, actor, request)
        except InviteCodeConflict:
            continue
        audit_log(actor_id, "create_tenant", tenant.id)
        return tenant
    raise RuntimeError("无法生成唯一邀请码")


async def _create_tenant(uow, actor, request: CreateTenantCommand) -> Tenant:
    """在复核平台管理员身份后只创建启用租户并生成唯一邀请码，不创建任何账号。

    输入：
        uow（UnitOfWork，当前工作单元）。
        actor（User，当前操作者）。
        request（CreateTenantCommand，已去除首尾空白并校验长度的租户名称）。
    输出：Tenant，新建租户的领域对象。端口实现 flush 取回数据库生成的编号与时间字段；
    邀请码重复时抛出 InviteCodeConflict，由公共入口在新工作单元中重新加锁、重新生成。
    """
    actor_id = actor.id
    version = actor.token_version
    locked = await _lock_users(uow, actor_id)
    await _authorize_actor(uow, actor_id, version, locked)
    return await uow.tenants.create(
        name=request.name,
        invite_code=generate_invite_code(),
        status="ACTIVE",
    )


async def set_tenant_status(request: SetTenantStatusCommand, actor: User) -> Tenant:
    """设置租户状态服务入口：仅平台管理员可调用，独立事务内锁定并更新租户状态。

    输入：request（SetTenantStatusCommand，tenant_id 与 status）；actor（User，已认证账号）。
    输出：Tenant，设置状态后的领域租户。
    抛出：NotFoundException（404）、ForbiddenException（403）、AuthenticationException（401）。

    仅当状态实际变化且事务提交成功后记录审计日志。
    """
    actor_id = actor.id
    async with create_unit_of_work() as uow:
        tenant, changed = await _set_tenant_status(uow, actor, request)
    if changed:
        audit_log(actor_id, "set_tenant_status", tenant.id)
    return tenant


async def _set_tenant_status(
    uow, actor, request: SetTenantStatusCommand
) -> tuple[Tenant, bool]:
    """由平台管理员变更租户启停状态，仅更新租户本身，不修改成员、角色归属或令牌版本。

    输入：
        uow（UnitOfWork，当前工作单元）。
        actor（User，当前操作者）。
        request（SetTenantStatusCommand，目标租户编号与状态 ACTIVE/DISABLED）。
    输出：tuple[Tenant, bool]，变更后的领域租户以及状态是否实际变化。
    """
    tenant = await _lock_tenant(uow, request.tenant_id)
    locked = await _lock_users(uow, actor.id)
    await _authorize_actor(uow, actor.id, actor.token_version, locked)
    changed = tenant.status != request.status
    if changed:
        # 端口实现 flush 并刷新 updated_at，返回含最新时间字段的领域租户。
        tenant = await uow.tenants.save(replace(tenant, status=request.status))
    return tenant, changed


async def list_users(
    request: PlatformUserListCommand, actor: User
) -> UserPageResult:
    """平台用户列表服务入口：仅平台管理员可调用，独立工作单元内分页查询全平台账号。

    输入：request（PlatformUserListCommand，分页、关键字与筛选）；actor（User，已认证账号）。
    输出：UserPageResult，领域账号列表、总数与分页信息。
    抛出：ForbiddenException（403）非平台管理员。
    """
    async with create_unit_of_work() as uow:
        return await _list_users(uow, actor, request)


async def _list_users(uow, actor, request: PlatformUserListCommand) -> UserPageResult:
    """分页查询全平台账号，支持按姓名或邮箱、角色、账号状态和租户筛选。

    输入：
        uow（UnitOfWork，当前工作单元）。
        actor（User，当前账号）。
        request（PlatformUserListCommand，分页、显示名/邮箱关键字及可选角色/状态/租户筛选）。
    输出：UserPageResult，领域账号列表、总数与分页信息。
    """
    ensure_platform_admin(actor)
    items, total = await uow.users.list_page(
        keyword=request.keyword.strip(),
        role=request.role,
        status=request.status,
        tenant_id=request.tenant_id,
        page=request.page,
        page_size=request.page_size,
    )
    return UserPageResult(
        items=items, total=total, page=request.page, page_size=request.page_size
    )


async def set_user_status(request: SetUserStatusCommand, actor: User) -> User:
    """设置账号状态服务入口：仅平台管理员可调用，每轮独立事务内按租户、账号顺序加锁更新。

    输入：request（SetUserStatusCommand，user_id 与 status）；actor（User，已认证账号）。
    输出：User，更新后的领域账号。
    抛出：NotFoundException（404）、ForbiddenException（403）、AuthenticationException（401）。

    加锁前读取的目标归属变化时回滚本轮事务并以新工作单元重试，最多 LOCK_ATTEMPTS 次；
    仅当状态实际变化且最终提交成功后记录一次审计日志。
    """
    actor_id = actor.id
    for _ in range(LOCK_ATTEMPTS):
        try:
            async with create_unit_of_work() as uow:
                user, changed = await _set_user_status(uow, actor, request)
        except _MembershipChanged:
            continue
        if changed:
            audit_log(actor_id, "set_user_status", user.id)
        return user
    raise RuntimeError("用户归属已变化，请重试")


async def _set_user_status(
    uow, actor, request: SetUserStatusCommand
) -> tuple[User, bool]:
    """由平台管理员变更账号状态，保留角色和租户归属；仅停用有效账号时递增令牌版本。

    先读取目标当前归属，再按租户、账号顺序加锁并在锁内复核操作者和目标归属；
    归属在加锁前已变化时抛出 _MembershipChanged，由公共入口回滚本轮并重试。

    输入：
        uow（UnitOfWork，当前工作单元）。
        actor（User，当前操作者）。
        request（SetUserStatusCommand，目标账号编号与状态 ACTIVE/DISABLED）。
    输出：tuple[User, bool]，变更后的领域账号以及状态是否实际变化。
    """
    user_id = request.user_id
    existing = await uow.users.get_with_tenant(user_id)
    tenant_id = existing.tenant_id if existing is not None else None
    if tenant_id is not None:
        await _lock_tenant(uow, tenant_id)
    locked = await _lock_users(uow, actor.id, user_id)
    await _authorize_actor(uow, actor.id, actor.token_version, locked)
    target = locked.get(user_id)
    if target is None:
        raise NotFoundException("用户不存在")
    if target.tenant_id != tenant_id:
        raise _MembershipChanged()
    changed = target.status != request.status
    if changed:
        target = replace(
            target,
            status=request.status,
            token_version=target.token_version + (1 if request.status == "DISABLED" else 0),
        )
        await uow.users.save(target)
    return target, changed


async def set_member_role(request: SetMemberRoleCommand, actor: User) -> User:
    """任免成员角色服务入口：仅平台管理员可调用，独立事务内锁定并更新成员角色。

    输入：request（SetMemberRoleCommand，tenant_id、user_id 与 role）；actor（User，已认证账号）。
    输出：User，变更后的领域账号。
    抛出：NotFoundException（404）、ForbiddenException（403）、AuthenticationException（401）。

    仅当角色实际变化且事务提交成功后记录审计日志。
    """
    actor_id = actor.id
    async with create_unit_of_work() as uow:
        user, changed = await _set_member_role(uow, actor, request)
    if changed:
        audit_log(actor_id, "set_member_role", user.id)
    return user


async def _set_member_role(
    uow, actor, request: SetMemberRoleCommand
) -> tuple[User, bool]:
    """由平台管理员在指定租户已有成员中任免管理员，角色变更递增目标令牌版本。

    可解除最后一名管理员，但不能通过本接口授予平台角色或普通用户角色。

    输入：
        uow（UnitOfWork，当前工作单元）。
        actor（User，当前操作者）。
        request（SetMemberRoleCommand，目标租户、目标账号与角色 TENANT_ADMIN/TENANT_USER）。
    输出：tuple[User, bool]，变更后的领域账号以及角色是否实际变化。
    """
    tenant_id = request.tenant_id
    user_id = request.user_id
    await _lock_tenant(uow, tenant_id)
    locked = await _lock_users(uow, actor.id, user_id)
    await _authorize_actor(uow, actor.id, actor.token_version, locked)
    target = locked.get(user_id)
    if target is None or target.tenant_id != tenant_id or target.role not in TENANT_ROLES:
        raise NotFoundException("成员不存在")
    changed = target.role != request.role
    if changed:
        target = replace(
            target, role=request.role, token_version=target.token_version + 1
        )
        await uow.users.save(target)
    return target, changed


async def rename_tenant(request: RenameTenantCommand, actor: User) -> Tenant:
    """重命名租户服务入口：平台管理员或本租户管理员可调用，独立事务内锁定并更新名称。

    输入：request（RenameTenantCommand，tenant_id 与新名称）；actor（User，已认证账号）。
    输出：Tenant，更新后的领域租户。
    抛出：AuthenticationException（401）、ForbiddenException（403）、NotFoundException（404）。

    仅当名称实际变化且事务提交成功后记录审计日志。
    """
    actor_id = actor.id
    async with create_unit_of_work() as uow:
        tenant, changed = await _rename_tenant(uow, actor, request)
    if changed:
        audit_log(actor_id, "rename_tenant", tenant.id)
    return tenant


async def _rename_tenant(
    uow, actor, request: RenameTenantCommand
) -> tuple[Tenant, bool]:
    """由平台或本租户管理员修改租户名称，不允许修改启停状态。

    输入：
        uow（UnitOfWork，当前工作单元）。
        actor（User，当前操作者）。
        request（RenameTenantCommand，目标租户编号与已校验的新名称）。
    输出：tuple[Tenant, bool]，变更后的领域租户以及名称是否实际变化。
    """
    tenant_id = request.tenant_id
    tenant = await _lock_tenant(uow, tenant_id)
    locked = await _lock_users(uow, actor.id)
    await _authorize_actor(
        uow, actor.id, actor.token_version, locked,
        tenant_id=tenant_id, tenant_roles=("TENANT_ADMIN",),
    )
    changed = tenant.name != request.name
    if changed:
        # 端口实现 flush 并刷新 updated_at，返回含最新时间字段的领域租户。
        tenant = await uow.tenants.save(replace(tenant, name=request.name))
    return tenant, changed


async def get_invite_code(request: GetInviteCodeCommand, actor: User) -> str:
    """读取邀请码服务入口：平台管理员或本租户管理员可调用，独立会话内锁定并读取。

    输入：request（GetInviteCodeCommand，tenant_id）；actor（User，已认证账号）。
    输出：str，仅返回当前 invite_code。
    抛出：AuthenticationException（401）、ForbiddenException（403）、NotFoundException（404）。
    """
    async with create_unit_of_work() as uow:
        return await _get_invite_code(uow, actor, request)


async def _get_invite_code(uow, actor, request: GetInviteCodeCommand) -> str:
    """由平台或本租户管理员读取当前邀请码，租户用户及普通用户无权读取。

    输入：
        uow（UnitOfWork，当前工作单元）。
        actor（User，当前操作者）。
        request（GetInviteCodeCommand，目标租户编号）。
    输出：str，当前邀请码。
    """
    tenant_id = request.tenant_id
    tenant = await _lock_tenant(uow, tenant_id)
    locked = await _lock_users(uow, actor.id)
    await _authorize_actor(
        uow, actor.id, actor.token_version, locked,
        tenant_id=tenant_id, tenant_roles=("TENANT_ADMIN",),
    )
    return tenant.invite_code


async def reset_invite_code(request: ResetInviteCodeCommand, actor: User) -> str:
    """重置邀请码服务入口：平台管理员或本租户管理员可调用，每轮独立事务内锁定并生成新码。

    输入：request（ResetInviteCodeCommand，tenant_id）；actor（User，已认证账号）。
    输出：str，仅返回新的 invite_code。
    抛出：AuthenticationException（401）、ForbiddenException（403）、NotFoundException（404）。

    每轮使用新的工作单元重新锁定租户、复核权限并生成邀请码；写入时若唯一约束
    冲突则回滚并以新工作单元重试，最多 INVITE_ATTEMPTS 次，其他冲突原样抛出。
    审计日志只在最终提交成功后记录一次。
    """
    actor_id = actor.id
    for _ in range(INVITE_ATTEMPTS):
        try:
            async with create_unit_of_work() as uow:
                invite_code = await _reset_invite_code(uow, actor, request)
        except InviteCodeConflict:
            continue
        audit_log(actor_id, "reset_invite_code", request.tenant_id)
        return invite_code
    raise RuntimeError("无法生成唯一邀请码")


async def _reset_invite_code(uow, actor, request: ResetInviteCodeCommand) -> str:
    """由平台或本租户管理员重置邀请码，锁住租户后设置新码，旧码随事务提交立即失效。

    加入方按相同顺序锁定租户并复核当前邀请码，因此重置不会留下旧码可用窗口。
    已加入成员不受影响。

    输入：
        uow（UnitOfWork，当前工作单元）。
        actor（User，当前操作者）。
        request（ResetInviteCodeCommand，目标租户编号）。
    输出：str，新邀请码。端口保存在邀请码冲突时抛出 InviteCodeConflict。
    """
    tenant_id = request.tenant_id
    tenant = await _lock_tenant(uow, tenant_id)
    locked = await _lock_users(uow, actor.id)
    await _authorize_actor(
        uow, actor.id, actor.token_version, locked,
        tenant_id=tenant_id, tenant_roles=("TENANT_ADMIN",),
    )
    invite_code = generate_invite_code()
    await uow.tenants.save(replace(tenant, invite_code=invite_code))
    return invite_code


async def list_members(request: ListMembersCommand, actor: User) -> MemberPageResult:
    """租户成员列表服务入口：按当前权限在独立会话内分页查看成员摘要。

    输入：request（ListMembersCommand，tenant_id 与分页、关键字）；actor（User，已认证账号）。
    输出：MemberPageResult，成员摘要列表、总数与分页信息。
    抛出：AuthenticationException（401）、ForbiddenException（403）、NotFoundException（404）。
    """
    async with create_unit_of_work() as uow:
        return await _list_members(uow, actor, request)


async def _list_members(uow, actor, request: ListMembersCommand) -> MemberPageResult:
    """按当前权限分页查看指定租户成员摘要，仅按显示名筛选，不暴露邮箱。

    平台可查看任意租户，租户管理员和租户用户只能查看本租户，普通用户无权查看。

    输入：
        uow（UnitOfWork，当前工作单元）。
        actor（User，当前操作者）。
        request（ListMembersCommand，目标租户编号、分页参数与显示名关键字）。
    输出：MemberPageResult，成员摘要列表、总数与分页信息。
    """
    tenant_id = request.tenant_id
    await _lock_tenant(uow, tenant_id)
    locked = await _lock_users(uow, actor.id)
    await _authorize_actor(
        uow, actor.id, actor.token_version, locked,
        tenant_id=tenant_id, tenant_roles=TENANT_ROLES,
    )
    items, total = await uow.users.list_members_page(
        tenant_id=tenant_id,
        keyword=request.keyword.strip(),
        page=request.page,
        page_size=request.page_size,
    )
    return MemberPageResult(
        items=items, total=total, page=request.page, page_size=request.page_size
    )


async def remove_member(request: RemoveMemberCommand, actor: User) -> None:
    """移除成员服务入口：平台管理员或本租户管理员可调用，独立事务内提交成员移除。

    输入：request（RemoveMemberCommand，tenant_id 与 user_id）；actor（User，已认证账号）。
    输出：None，成功提交后由路由返回 204。
    抛出：AdminRemovalException（409）、NotFoundException（404）、ForbiddenException（403）、AuthenticationException（401）。

    仅当成员移除事务提交成功后记录审计日志。
    """
    actor_id = actor.id
    async with create_unit_of_work() as uow:
        await _remove_member(uow, actor, request)
    audit_log(actor_id, "remove_member", request.user_id)


async def _remove_member(uow, actor, request: RemoveMemberCommand) -> None:
    """由平台或本租户管理员移除租户用户成员关系，管理员必须先解除任命。

    仅清空租户归属、角色改回普通用户并递增令牌版本；账号、邮箱、密码和账号状态保留。

    输入：
        uow（UnitOfWork，当前工作单元）。
        actor（User，当前操作者）。
        request（RemoveMemberCommand，目标租户编号与目标账号编号）。
    输出：None，无返回值；变更随工作单元正常退出提交，审计由公共入口在提交成功后记录。
    """
    tenant_id = request.tenant_id
    user_id = request.user_id
    await _lock_tenant(uow, tenant_id)
    locked = await _lock_users(uow, actor.id, user_id)
    await _authorize_actor(
        uow, actor.id, actor.token_version, locked,
        tenant_id=tenant_id, tenant_roles=("TENANT_ADMIN",),
    )
    target = locked.get(user_id)
    if target is None or target.tenant_id != tenant_id or target.role not in TENANT_ROLES:
        raise NotFoundException("成员不存在")
    if target.role == "TENANT_ADMIN":
        raise AdminRemovalException()
    target = replace(
        target,
        tenant=None,
        tenant_id=None,
        role="USER",
        token_version=target.token_version + 1,
    )
    await uow.users.save(target)
