"""API 层唯一的 JWT 鉴权依赖：提取 Bearer 令牌并委托 service.identity.authenticate。

路由通过函数参数显式声明 `user: AuthenticatedUser = Depends(get_current_user)` 注入当前账号。
输入：Authorization: Bearer <token> 请求头。
输出：已通过 JWT 与账号校验的当前账号。
异常：认证失败由 service.identity.authenticate 抛出 AuthenticationException，经全局异常处理器映射为 401。
"""

from fastapi import Depends
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from backend.service.identity import AuthenticatedUser, authenticate


async def get_current_user(
    credentials: HTTPAuthorizationCredentials | None = Depends(HTTPBearer(auto_error=False)),
) -> AuthenticatedUser:
    """从 Bearer 凭据中取出令牌并委托 service.identity.authenticate，返回当前登录账号。

    输入：credentials（HTTPBearer 解析出的凭据；缺失或非 Bearer 时为 None）。
    输出：AuthenticatedUser，通过认证的当前账号。
    抛出：AuthenticationException（401），由 authenticate 统一抛出。
    """
    return await authenticate(credentials.credentials if credentials else None)
