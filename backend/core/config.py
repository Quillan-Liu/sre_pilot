"""应用配置：基于 pydantic-settings 读取环境变量及根目录 .env，并缓存 Settings 实例。

输入：环境变量（DATABASE_URL、JWT_SECRET_KEY、JWT_ALGORITHM、LOG_LEVEL 等）和根目录 .env 文件。
输出：Settings 配置对象及 get_settings() 返回的缓存实例。
"""

from functools import lru_cache

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from .paths import PROJECT_ROOT

LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")
JWT_ALGORITHMS = ("HS256", "HS384", "HS512")


class Settings(BaseSettings):
    """应用配置模型，字段可由环境变量或 .env 覆盖，并对取值范围和日志级别做校验。

    输入：环境变量或构造参数（如 LOG_LEVEL、JWT_EXPIRE_HOURS、BCRYPT_COST）。
    输出：校验并规范化后的配置实例；非法值（如不支持的 LOG_LEVEL）抛出 ValidationError。
    """

    model_config = SettingsConfigDict(
        env_file=PROJECT_ROOT / ".env", env_file_encoding="utf-8", extra="ignore"
    )
    database_url: str = "postgresql+psycopg://sre_pilot:123456@127.0.0.1:5432/sre_pilot"
    jwt_secret_key: SecretStr = SecretStr("")
    jwt_expire_hours: int = Field(8, ge=1)
    jwt_algorithm: str = "HS256"
    bcrypt_cost: int = Field(12, ge=4, le=31)
    log_level: str = "INFO"

    @field_validator("log_level")
    @classmethod
    def _normalize_log_level(cls, value: str) -> str:
        """将 LOG_LEVEL 统一为大写；不在合法级别内时抛出带可选值的清晰错误。

        输入：
            value（str，环境变量 LOG_LEVEL 或代码传入的日志级别）。
        输出：str，规范化后的日志级别名称。
        """
        normalized = value.strip().upper()
        if normalized not in LOG_LEVELS:
            raise ValueError(
                f"LOG_LEVEL 必须是 {'/'.join(LOG_LEVELS)} 之一，当前值: {value!r}"
            )
        return normalized

    @field_validator("jwt_algorithm")
    @classmethod
    def _normalize_jwt_algorithm(cls, value: str) -> str:
        """将 JWT_ALGORITHM 规范化并校验是否属于基于对称密钥的合法 HMAC 算法。

        输入：
            value（str，环境变量 JWT_ALGORITHM 或代码传入的签名算法）。
        输出：str，规范化后的算法名；非法值抛出带可选值的清晰错误。
        """
        normalized = value.strip().upper()
        if normalized not in JWT_ALGORITHMS:
            raise ValueError(
                f"JWT_ALGORITHM 必须是 {'/'.join(JWT_ALGORITHMS)} 之一，当前值: {value!r}"
            )
        return normalized


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """加载环境变量及根目录 .env 中的配置。首次读取后缓存 Settings，运行中修改配置需清理缓存或重启进程。

    输入：无。
    输出：Settings，缓存的应用配置。
    """
    return Settings()
