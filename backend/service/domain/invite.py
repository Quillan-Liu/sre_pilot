"""邀请码生成规则：纯领域函数，不依赖 ORM、数据库或 Web 框架。

输入：无。输出：22 位 URL 安全随机邀请码。
"""

import secrets


def generate_invite_code() -> str:
    """为租户生成可重复用于加入该租户的随机邀请码。

    输入：无，每次从系统安全随机源取 16 字节。
    输出：str，22 个 URL 安全字符，不包含填充符。
    邀请码唯一性由数据库约束兜底，service 负责在冲突时重试。
    """
    return secrets.token_urlsafe(16)
