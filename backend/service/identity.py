"""认证与权限规则服务：JWT 校验后的账号复核与平台管理员判定。

本模块属于 service 层，不导入 SQLAlchemy、ORM 模型、infra 或适配器，也不导入 FastAPI
或 backend.api；查账号只依赖端口 UnitOfWork/UserRepository，具体实现由应用入口在装配阶段
通过 backend.service.runtime 绑定。输入：不带 Bearer 前缀的访问令牌，或已认证账号。
输出：通过校验的当前有效账号（领域对象 backend.service.domain.user.User）。
异常：令牌或账号无效统一抛出 AuthenticationException（401）；角色权限不足抛出
ForbiddenException（403），均由全局异常处理器映射为 JSON 错误。
"""

from __future__ import annotations

import jwt

from backend.service.runtime import create_unit_of_work
from backend.core.exceptions import AuthenticationException, ForbiddenException
from backend.core.security import decode_access_token
from backend.service.domain.user import User

# 租户角色集合：拥有租户归属的两种角色。平台管理员与普通用户必须无租户归属。
TENANT_ROLES = ("TENANT_ADMIN", "TENANT_USER")

# JWT 校验通过后返回的账号类型（领域对象）；API 路由用它注解 user 参数。
AuthenticatedUser = User


def check_active(user, version):
    """核对账号存在、状态为 ACTIVE、令牌版本相符以及角色与租户归属合法，返回有效账号。

    输入：
        user（User | None，按令牌查询到的领域账号；None 表示账号不存在）。
        version（int，令牌中携带的令牌版本）。
    输出：User，已通过校验的同一账号对象（领域对象或 ORM 账号均可，规则只看属性）。
    抛出：AuthenticationException（HTTP 401 AUTHENTICATION_FAILED），条件为账号不存在、
    状态不是 ACTIVE、token_version 与 version 不符，或角色与租户归属不合法：
    平台管理员和普通用户必须无租户归属；租户管理员和租户用户必须已加载所属租户。
    本函数不检查租户启停状态（停用租户的成员仍可登录与访问本人资料）。
    """
    if not user or user.status != "ACTIVE" or user.token_version != version:
        raise AuthenticationException()
    # 平台管理员和普通用户必须无租户归属；租户角色必须存在且已加载所属租户。
    if user.role in ("PLATFORM_ADMIN", "USER"):
        if user.tenant_id is not None:
            raise AuthenticationException()
    elif user.role not in TENANT_ROLES or not user.tenant:
        raise AuthenticationException()
    return user


async def authenticate(token):
    """解析令牌、按 token 查询账号并完成全部认证校验，返回当前有效账号。

    本函数通过 UnitOfWork 端口开启并关闭一次工作单元；仓储返回的领域账号已含租户摘要，
    工作单元关闭后仍可序列化。

    输入：token（str | None，不带 "Bearer " 前缀的访问令牌；None 表示缺少凭据）。
    输出：User（领域对象），令牌对应且通过 check_active 校验的当前账号。
    抛出：AuthenticationException（HTTP 401），条件为 token 缺失/为空、JWT 签名、算法、
    字段、有效期或版本校验失败，或账号不存在、状态/令牌版本/角色归属校验未通过。
    数据库访问本身抛出的驱动异常不在此转换，按原行为交给全局异常处理器。
    """
    if not token:
        raise AuthenticationException()
    try:
        uid, version = decode_access_token(token)
    except (jwt.PyJWTError, ValueError, TypeError, OverflowError):
        # 与原实现一致：不向调用方暴露底层解码异常细节。
        raise AuthenticationException() from None
    async with create_unit_of_work() as uow:
        return check_active(await uow.users.get_with_tenant(uid), version)


def ensure_platform_admin(user):
    """校验当前账号为平台管理员，返回原账号；其他角色一律拒绝。

    输入：user（User，已通过认证的当前账号）。
    输出：User，通过校验的同一账号。
    抛出：ForbiddenException（HTTP 403 FORBIDDEN，消息“需要平台管理员权限”），
    当 user.role 不是 PLATFORM_ADMIN 时。
    """
    if user.role != "PLATFORM_ADMIN":
        raise ForbiddenException("需要平台管理员权限")
    return user
