"""认证接口的响应模型定义。

请求模型统一位于 backend.api.schemas.requests。认证响应模型只包含令牌和公开用户资料；
UserPublic 定义在 user 模块，租户/成员模型定义在 tenant 模块。
"""

from pydantic import BaseModel

from backend.api.schemas.user import UserPublic


class AuthResponse(BaseModel):
    """注册、登录、加入/退出租户成功后的认证响应。

    约束：
        仅包含访问令牌 token 与公开用户资料 user 两个字段；
        user 复用 UserPublic，保持原有公开字段过滤，不包含密码哈希、令牌版本或邀请码。
    """

    # 新签发的 JWT 访问令牌。
    token: str
    # 与令牌对应的公开用户资料。
    user: UserPublic


class TokenResponse(BaseModel):
    """修改密码成功后的令牌响应。

    约束：
        仅包含新签发的访问令牌 token，旧令牌在密码提交后失效。
    """

    # 替换旧令牌的新 JWT 访问令牌。
    token: str
