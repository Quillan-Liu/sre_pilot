"""认证领域服务：登录限流、注册、加入/退出租户、修改密码与本人资料更新。

公共入口自行通过 runtime 提供一个工作单元（UnitOfWork），正常退出时提交、异常时回滚；
内部 helper 接收该工作单元并经 ports 的 UserRepository/TenantRepository 访问领域对象，
不接触数据库驱动、对象映射、基础设施或 API 响应模型。公共入口在事务提交成功后按本次事务的
最新 token_version 签发访问令牌，JWT 签发统一调用 core.security。
token_version 用于让旧 JWT 失效：改密、加入/退出租户时在本模块递增，角色/归属变化和
停用账号由管理服务负责递增。
"""

from dataclasses import replace
from datetime import datetime, timezone
from threading import Lock
from time import monotonic

from backend.service.runtime import create_unit_of_work
from backend.core.exceptions import (
    EmailAlreadyExistsException,
    ForbiddenException,
    InvalidInviteCodeException,
    IncorrectPasswordException,
    InvalidCredentialsException,
    LoginRateLimitException,
    PasswordPolicyException,
)
from backend.core.security import (
    create_access_token, dummy_password_hash, hash_password, normalize_email, validate_password_policy,
    verify_password,
)
from backend.service.domain.user import User
from backend.service.commands import (
    ChangePasswordCommand,
    EditProfileCommand,
    JoinTenantCommand,
    LoginCommand,
    RegisterCommand,
)
from backend.service.identity import check_active
from backend.service.results import AuthResult, TokenResult


class LoginRateLimiter:
    """进程内登录失败限流器。

    按邮箱和客户端 IP 两个维度分别统计最近 60 秒内的失败次数，任一维度达到 10 次即拒绝后续登录；
    只有登录失败会写入计数，成功登录只清除邮箱维度、保留该 IP 的失败计数。
    计数保存在当前进程内存中，不同工作进程各自维护，进程重启后清空；所有读写由实例锁保护。
    """

    def __init__(self):
        """初始化进程内失败记录、线程锁和首次清理时间。不同工作进程各自维护计数。

        输入：无。
        输出：None，无返回值。
        """
        # 保护 attempts 的互斥锁，record/clear 都在锁内读写。
        self.lock = Lock()
        # 限流键 (维度, 值) -> 最近失败时间（monotonic 秒）列表。
        self.attempts = {}
        # 下一次全量清理过期计数的 monotonic 时间。
        self.next_cleanup = 0

    def record(self, keys, *, failed=False):
        """按邮箱和 IP 检查最近 60 秒的失败次数。达到上限时抛出限流异常，仅在 failed 为真时记录本次失败。

        输入：
            keys（list[tuple[str, str]]，邮箱和 IP 限流键）。
            failed（bool，是否记录本次失败）。
        输出：None，无返回值。
        抛出：LoginRateLimitException（429），任一 key 在最近 60 秒内已有不少于 10 次失败时；
        拒绝时不会记录本次失败。
        """
        with self.lock:
            now = monotonic()
            if now >= self.next_cleanup:
                self.attempts = {k: v for k, v in self.attempts.items() if v and v[-1] > now - 60}
                self.next_cleanup = now + 60
            recent_by_key = {}
            for key in keys:
                recent = [t for t in self.attempts.get(key, []) if t > now - 60]
                if len(recent) >= 10:
                    raise LoginRateLimitException()
                recent_by_key[key] = recent
            if failed:
                # 先检查完所有维度再一起记录，被限流拒绝的请求不计入新的失败。
                for key, recent in recent_by_key.items():
                    self.attempts[key] = recent + [now]

    def clear(self, key):
        """加锁删除指定维度的记录。登录成功时仅清除邮箱计数，保留同一 IP 的失败记录。

        输入：
            key（tuple[str, str]，待清空的限流键）。
        输出：None，无返回值。
        """
        with self.lock:
            self.attempts.pop(key, None)


# 进程级共享限流器实例；同一进程内所有登录请求共用邮箱和 IP 的失败计数。
limiter = LoginRateLimiter()


async def login(request: LoginCommand) -> AuthResult:
    """登录服务入口：独立工作单元内按邮箱/IP 限流并校验凭据，提交成功后签发令牌。

    输入：request（LoginCommand，邮箱、密码与绑定层解析的 client_ip）。
    输出：AuthResult，访问令牌 token 和领域账号 user。
    抛出：LoginRateLimitException（429）、InvalidCredentialsException（401）、AuthenticationException（401）。

    只有事务提交成功后才清除邮箱维度的失败计数，提交失败时保留计数。
    """
    async with create_unit_of_work() as uow:
        user = await _login(uow, request)
    # 提交成功后才清除邮箱维度，保留该 IP 的失败计数。
    limiter.clear(("email", normalize_email(request.email)))
    return _login_result(user)


async def _login(uow, request: LoginCommand):
    """按邮箱与 IP 限流后校验账号、密码和账号状态，停用租户的账号仍可登录。更新最近登录时间并返回账号。

    输入：
        uow（UnitOfWork，当前工作单元）。
        request（LoginCommand，邮箱、密码与客户端地址）。
    输出：User，已通过校验并更新最近登录时间的领域账号；令牌由公共入口在事务提交成功后签发。
    抛出：LoginRateLimitException（429）邮箱或 IP 维度已被限流；InvalidCredentialsException（401）
    邮箱不存在、密码错误或账号状态不是 ACTIVE；AuthenticationException（401）账号角色与租户归属不一致时。

    未知邮箱也用占位哈希执行一次 bcrypt 校验，使失败响应耗时接近真实账号；
    限流在密码校验之前检查，超限时即使密码正确也会被拒绝。
    """
    email = normalize_email(request.email)
    keys = [("email", email), ("ip", request.client_ip)]
    # 先检查邮箱和 IP 两个维度，任一维度超限即拒绝。
    limiter.record(keys)
    credential = await uow.users.get_credential_by_email(email)
    # 未知邮箱使用占位哈希，避免通过响应耗时枚举已注册邮箱。
    digest = credential.password_hash if credential else dummy_password_hash()
    if (
        not verify_password(request.password, digest)
        or not credential
        or credential.user.status != "ACTIVE"
    ):
        # 密码错误、未知邮箱和账号停用统一返回相同的凭据错误，避免泄露账号状态。
        limiter.record(keys, failed=True)
        raise InvalidCredentialsException()
    user = credential.user
    check_active(user, user.token_version)
    user = replace(user, last_login_at=datetime.now(timezone.utc))
    await uow.users.save(user)
    return user


def _login_result(user) -> AuthResult:
    """在事务提交成功后按账号当前 token_version 签发令牌，过滤密码哈希和邀请码等内部信息。

    输入：user（User，已完成登录、注册、加入或退出的领域账号）。
    输出：AuthResult，包含访问令牌与新账号的领域对象，由 API 层映射为响应模型。
    """
    return AuthResult(
        token=create_access_token(user.id, user.token_version),
        user=user,
    )


async def _invited_tenant(uow, code):
    """锁定邀请码对应的启用租户，直到调用方提交或回滚，避免与停用操作交错。

    输入：uow（UnitOfWork，当前工作单元），code（str，去除首尾空白的邀请码）。
    输出：Tenant，可加入的租户。无效邀请码和停用租户统一抛出 InvalidInviteCodeException。

    端口查询同时要求 status = ACTIVE 并锁住租户行直到调用方提交或回滚，
    避免加入过程与停用租户、重置邀请码并发交错。抛出：InvalidInviteCodeException（400），
    code 为空、邀请码不存在或对应租户已停用时。
    """
    if not code:
        raise InvalidInviteCodeException()
    tenant = await uow.tenants.lock_active_by_invite_code(code)
    if tenant is None:
        raise InvalidInviteCodeException()
    return tenant


async def register(request: RegisterCommand) -> AuthResult:
    """注册服务入口：独立工作单元内创建账号（可选邀请码加入租户），提交成功后签发令牌。

    输入：request（RegisterCommand，邮箱、显示名、密码和可选邀请码）。
    输出：AuthResult，新账号令牌与领域账号。
    抛出：EmailAlreadyExistsException（409）、PasswordPolicyException（400）、InvalidInviteCodeException（400）。
    """
    async with create_unit_of_work() as uow:
        user = await _register(uow, request)
    return _login_result(user)


async def _register(uow, request: RegisterCommand):
    """先检查规范化邮箱，再校验密码策略，随后按邀请码创建账号。插入时仅处理邮箱冲突，防止并发重复注册。

    输入：uow（UnitOfWork，当前工作单元），request（RegisterCommand，自助注册资料）。
    输出：User，已创建并加载租户关系的领域账号；令牌由公共入口在事务提交成功后签发。
    邮箱冲突时抛出 EmailAlreadyExistsException，未提交变更由工作单元回滚。

    抛出：EmailAlreadyExistsException（409）邮箱已被占用（预检查或插入冲突）；
    PasswordPolicyException（400）密码不符合策略；InvalidInviteCodeException（400）邀请码无效或租户停用。
    端口实现以“邮箱冲突不插入”的原子写入处理并发，其他约束冲突不吞掉。
    """
    email = normalize_email(request.email)
    code = (request.invite_code or "").strip()
    # 快速失败预检查；并发重复由端口实现的原子写入兜底。
    if await uow.users.exists_by_email(email):
        raise EmailAlreadyExistsException()
    digest = _checked_hash(request.password)
    tenant = await _invited_tenant(uow, code) if code else None
    user = await uow.users.insert_if_absent(
        email=email,
        display_name=request.display_name.strip(),
        password_hash=digest,
        role="TENANT_USER" if tenant else "USER",
        tenant_id=tenant.id if tenant else None,
        last_login_at=datetime.now(timezone.utc),
    )
    if user is None:
        # 预检查之后被并发请求占用，按邮箱冲突处理（工作单元负责回滚）。
        raise EmailAlreadyExistsException()
    return user


async def join_tenant(request: JoinTenantCommand, actor: User) -> AuthResult:
    """加入租户服务入口：独立工作单元内按租户、用户顺序加锁后复核，提交成功后签发新令牌。

    输入：request（JoinTenantCommand，邀请码）；actor（User，已认证账号）。
    输出：AuthResult，加入后的领域账号和新令牌。
    抛出：ForbiddenException（403）、InvalidInviteCodeException（400）、AuthenticationException（401）。
    """
    async with create_unit_of_work() as uow:
        user = await _join_tenant(uow, actor, request)
    return _login_result(user)


async def _join_tenant(uow, actor, request: JoinTenantCommand):
    """按租户、用户顺序加锁后复核普通用户身份和令牌版本，防止并发加入或换租户。

    输入：uow（UnitOfWork，当前工作单元），actor（User，已认证账号），request（JoinTenantCommand，邀请码）。
    输出：User，加入后的领域账号（角色、归属与 token_version 已更新）；新令牌由公共入口在事务
    提交成功后签发，旧令牌在提交后失效。非普通用户被拒绝。
    抛出：ForbiddenException（403）actor 或加锁后复核到的账号不是 USER；
    InvalidInviteCodeException（400）邀请码无效或租户停用；AuthenticationException（401）账号已停用或令牌版本已变化。
    """
    code = (request.invite_code or "").strip()
    if actor.role != "USER":
        raise ForbiddenException("只有普通用户可以加入租户")
    version = actor.token_version
    # 锁顺序：先锁租户（_invited_tenant），再锁用户，与 leave_tenant 保持一致。
    tenant = await _invited_tenant(uow, code)
    user = await uow.users.lock_with_tenant(actor.id)
    # 行锁内重新读取账号，确认请求期间没有发生并发改密、停用或归属变化。
    check_active(user, version)
    if user.role != "USER":
        raise ForbiddenException("只有普通用户可以加入租户")
    user = replace(
        user,
        tenant=tenant,
        tenant_id=tenant.id,
        role="TENANT_USER",
        # 递增版本使加入前签发的令牌失效。
        token_version=user.token_version + 1,
    )
    await uow.users.save(user)
    return user


def _checked_hash(password):
    """为新密码生成可存储的哈希。将底层密码规则校验错误转换为可返回客户端的密码策略异常。

    输入：
        password（str，明文密码）。
    输出：str，符合策略的密码哈希。
    抛出：PasswordPolicyException（400），hash_password 因密码策略抛出 ValueError 时。
    """
    try:
        return hash_password(password)
    except ValueError as exc:
        raise PasswordPolicyException(str(exc)) from None


async def change_password(request: ChangePasswordCommand, actor: User) -> TokenResult:
    """修改密码服务入口：独立工作单元内校验原密码并更新哈希，提交成功后签发新令牌。

    输入：request（ChangePasswordCommand，原密码和新密码）；actor（User，当前操作者）。
    输出：TokenResult，包含新令牌 token。
    抛出：PasswordPolicyException（400）、AuthenticationException（401）、IncorrectPasswordException（400）。
    """
    async with create_unit_of_work() as uow:
        user = await _change_password(uow, actor, request)
    return TokenResult(token=create_access_token(user.id, user.token_version))


async def _change_password(uow, actor, request: ChangePasswordCommand):
    """锁定当前账号后复核令牌版本和旧密码。更新新哈希并递增版本，返回新令牌供当前会话继续使用。

    输入：
        uow（UnitOfWork，当前工作单元）。
        actor（User，当前操作者）。
        request（ChangePasswordCommand，原密码和新密码）。
    输出：User，密码哈希已更新且 token_version 已递增的当前领域账号；新令牌由公共入口在事务
    提交成功后签发。
    抛出：PasswordPolicyException（400）新密码不符合策略或与原密码相同；
    AuthenticationException（401）账号已停用、角色/归属异常或令牌版本已失效；
    IncorrectPasswordException（400）原密码校验失败。

    新密码策略在加锁前先校验；原密码比对兼容旧式密码，不受新密码策略限制。
    """
    # 先校验新密码策略，不合规时不获取账号行锁。
    try:
        validate_password_policy(request.new_password)
    except ValueError as exc:
        raise PasswordPolicyException(str(exc)) from None
    version = actor.token_version
    credential = await uow.users.lock_credential_with_tenant(actor.id)
    # 固定请求开始时的版本并在行锁内复核，防止旧令牌并发改密。
    user = check_active(credential.user if credential else None, version)
    if not verify_password(request.old_password, credential.password_hash):
        raise IncorrectPasswordException()
    if request.old_password == request.new_password:
        raise PasswordPolicyException("新密码不能与原密码相同")
    password_hash = _checked_hash(request.new_password)
    # 递增版本使所有旧令牌（包括本次请求使用的令牌）失效，随后只返回新令牌。
    user = replace(user, token_version=user.token_version + 1)
    await uow.users.save(user, password_hash=password_hash)
    return user


async def edit_profile(request: EditProfileCommand, actor: User) -> User:
    """修改本人资料服务入口：独立工作单元内复核账号并更新显示名。

    输入：request（EditProfileCommand，新显示名）；actor（User，当前登录账号）。
    输出：User，在事务提交成功后返回的本人领域账号。
    抛出：AuthenticationException（401）账号已停用、角色/归属异常或令牌版本已失效。
    """
    async with create_unit_of_work() as uow:
        return await _edit_profile(uow, actor, request)


async def _edit_profile(uow, actor, request: EditProfileCommand) -> User:
    """复核账号状态后更新本人显示名，令牌已失效时拒绝写入。

    输入：uow（UnitOfWork，当前工作单元），actor（User，已登录的账号），request（EditProfileCommand，新显示名）。
    输出：User，更新后的领域账号，随工作单元正常退出提交。
    抛出：AuthenticationException（401）账号已停用、角色/归属异常或令牌版本已失效。
    """
    version = actor.token_version
    user = await uow.users.lock_with_tenant(actor.id)
    # 行锁内重新读取账号并按请求开始时的版本复核，拒绝已失效令牌的写入。
    check_active(user, version)
    # 请求已去空白，这里再次 strip 保证直接调用服务时也保存规范名称。
    user = replace(user, display_name=request.display_name.strip())
    await uow.users.save(user)
    return user


async def leave_tenant(actor: User) -> AuthResult:
    """退出租户服务入口：独立工作单元内按租户与账号顺序加锁并复核，提交成功后签发新令牌。

    输入：actor（User，当前账号）。
    输出：AuthResult，普通用户领域账号和新令牌。
    抛出：ForbiddenException（403）当前账号不是 TENANT_USER；AuthenticationException（401）令牌已失效或账号已停用。
    """
    async with create_unit_of_work() as uow:
        user = await _leave_tenant(uow, actor)
    return _login_result(user)


async def _leave_tenant(uow, actor):
    """按租户与账号的顺序加锁并复核身份，只有租户用户可主动退出。事务提交后旧令牌失效。

    输入：uow（UnitOfWork，当前工作单元），actor（User，已登录且希望退出的账号）。
    输出：User，退出后的领域账号（角色、归属与 token_version 已更新）；新令牌由公共入口在事务
    提交成功后签发。其他角色抛出 ForbiddenException。
    抛出：ForbiddenException（403）actor 或锁内复核到的账号不是 TENANT_USER；
    AuthenticationException（401）账号已停用或令牌版本已变化。
    """
    if actor.role != "TENANT_USER":
        raise ForbiddenException("仅租户用户可以退出租户，管理员须先解除任命")
    version = actor.token_version
    # 锁顺序：先锁租户再锁用户，与 join_tenant 保持一致，避免并发加入/退出互相等待。
    await uow.tenants.lock_by_id(actor.tenant_id)
    user = await uow.users.lock_with_tenant(actor.id)
    # 行锁内复核请求开始后账号未被并发改动。
    check_active(user, version)
    if user.role != "TENANT_USER":
        raise ForbiddenException("仅租户用户可以退出租户")
    user = replace(
        user,
        tenant=None,
        tenant_id=None,
        role="USER",
        # 递增版本使退出前签发的令牌失效。
        token_version=user.token_version + 1,
    )
    await uow.users.save(user)
    return user
