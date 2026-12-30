"""安全基础工具：邮箱规范化、密码策略与 bcrypt 哈希、占位哈希，以及访问令牌的签发与解析。

输入：配置经 get_settings() 读取（bcrypt_cost、jwt_secret_key、jwt_expire_hours、jwt_algorithm），
令牌签名算法由配置决定。
输出：各工具函数的结果；模块不访问数据库、不保存会话状态。
"""

from functools import lru_cache
from time import time
from uuid import UUID

import bcrypt
import jwt

from backend.core.config import get_settings


def normalize_email(email: str) -> str:
    """去掉邮箱两端空白并转小写，返回登录查询和账号唯一性检查共用的邮箱。

    输入：
        email（str，待规范化邮箱）。
    输出：str，规范化邮箱。
    """
    return email.strip().lower()


def validate_password_policy(password: str) -> None:
    """校验密码字符数、UTF-8 字节数和空字符。违反任一条件时抛出 ValueError，防止 bcrypt 截断输入。

    输入：
        password（str，明文密码）。
    输出：None，无返回值。
    抛出：ValueError，密码字符数不在 8–64、含有 NUL 空字符或 UTF-8 编码超过 72 字节时。
    """
    if not (8 <= len(password) <= 64) or "\x00" in password or len(password.encode()) > 72:
        raise ValueError("密码须为 8–64 个字符，不超过 72 字节且不含空字符")


def hash_password(password: str) -> str:
    """先检查明文密码，再按配置的成本生成随机盐。返回可入库的 bcrypt 哈希，密码不合规时抛出 ValueError。

    输入：
        password（str，明文密码）。
    输出：str，含盐的密码哈希。
    """
    validate_password_policy(password)
    salt = bcrypt.gensalt(rounds=get_settings().bcrypt_cost)
    return bcrypt.hashpw(password.encode(), salt).decode()


@lru_cache(maxsize=8)
def _dummy_password_hash(cost: int) -> str:
    """为指定成本生成并缓存的占位 bcrypt 哈希，仅由 dummy_password_hash 调用。

    输入：
        cost（int，bcrypt 成本轮数，取自配置）。
    输出：str，固定占位明文的 bcrypt 哈希；同一成本只计算一次，最多缓存 8 个成本值。
    """
    return bcrypt.hashpw(b"unused dummy password", bcrypt.gensalt(rounds=cost)).decode()


def dummy_password_hash() -> str:
    """按当前 bcrypt 成本生成并缓存占位哈希，供未知邮箱执行一次与真实账号成本相同的校验。

    输入：无。
    输出：str，占位哈希。成本配置变化时自动使用对应成本的缓存项。
    """
    cost = get_settings().bcrypt_cost
    return _dummy_password_hash(cost)


def verify_password(password: str, digest: str) -> bool:
    """比较明文 password 和已存 bcrypt 哈希 digest，不套用新密码策略。

    输入：
        password（str，明文密码）。
        digest（str，已保存的 bcrypt 哈希）。
    输出：bool，密码是否匹配。

    登录和旧密码校验需要兼容历史账号：旧密码可能短于 8 个字符、超过 72 字节或含空字符，
    因此这里只做 bcrypt 校验。超过 72 字节的输入先按完整字节尝试（bcrypt 5 会直接拒绝），
    失败后回退为前 72 字节，以兼容旧版本按 bcrypt 截断规则保存的账号。
    新建密码和修改密码仍由调用方通过 validate_password_policy/hash_password 执行新策略。

    异常：不主动抛出；输入无法编码或哈希格式无效时返回 False。
    """
    try:
        password_bytes = password.encode()
        digest_bytes = digest.encode()
    except (AttributeError, UnicodeEncodeError):
        return False
    try:
        return bcrypt.checkpw(password_bytes, digest_bytes)
    except ValueError:
        if len(password_bytes) > 72:
            try:
                return bcrypt.checkpw(password_bytes[:72], digest_bytes)
            except ValueError:
                return False
        return False


def create_access_token(user_id: UUID, version: int) -> str:
    """以用户 UUID 和令牌版本签发令牌，签名算法由配置 jwt_algorithm 决定。按配置计算过期时间，返回不带 Bearer 前缀的字符串。

    输入：
        user_id（UUID，目标用户编号）。
        version（int，令牌版本）。
    输出：str，已签名的 JWT。

    载荷仅包含 sub（用户 UUID 字符串）、ver、iat、exp；iat/exp 为 Unix 秒级整数，
    exp = iat + jwt_expire_hours * 3600。
    """
    settings = get_settings()
    now = int(time())
    payload = dict(
        sub=str(user_id),
        ver=version,
        iat=now,
        exp=now + settings.jwt_expire_hours * 3600
    )
    return jwt.encode(
        payload,
        settings.jwt_secret_key.get_secret_value(),
        algorithm=settings.jwt_algorithm
    )


def decode_access_token(token: str) -> tuple[UUID, int]:
    """校验签名、字段类型、版本和有效期，返回用户 UUID 与令牌版本。签名或字段无效时抛出 JWT 异常或 ValueError。

    输入：
        token（str，待解析的 JWT）。
    输出：tuple[UUID, int]，用户编号与令牌版本。

    载荷必须恰好包含 sub、ver、iat、exp 四个字段：sub 为 UUID 字符串，ver/iat/exp 必须是 int
    （布尔值因类型精确检查而不被接受），且 iat <= 当前时间 < exp、exp > iat、ver >= 1。
    过期与生效时间不使用 PyJWT 校验，而在本函数统一判断；签名和算法白名单仍由 PyJWT 验证，
    算法由配置 jwt_algorithm 决定且是唯一允许的算法。

    抛出：jwt.PyJWTError（签名错误、算法不符或无法解码）；ValueError（字段集合/类型/时间窗口/版本不合法，
    或 sub 不是合法 UUID）。底层解码还可能抛出 TypeError/OverflowError，由调用方统一转换为 401。
    """
    settings = get_settings()
    key = settings.jwt_secret_key.get_secret_value()
    # 先验证签名与算法；过期和生效时间留到下方与字段完整性一起手动校验。
    data = jwt.decode(
        token,
        key,
        algorithms=[settings.jwt_algorithm],
        options={"verify_iat": False, "verify_exp": False},
    )
    # 精确检查 int 以排除 bool（bool 是 int 子类）和字符串形式的数字。
    if (set(data) != {"sub", "ver", "iat", "exp"} or not isinstance(data["sub"], str)
            or any(type(data[k]) is not int for k in ("ver", "iat", "exp"))
            or not data["iat"] <= time() < data["exp"] or data["exp"] <= data["iat"]
            or data["ver"] < 1):
        raise ValueError("无效令牌")
    return UUID(data["sub"]), data["ver"]
