"""应用业务异常层次定义。

AppException 是可安全返回给客户端的业务错误基类，携带 HTTP 状态码、稳定的机器可读 code
和默认中文提示；main.py 的全局异常处理器据此生成 {"code": ..., "message": ...} 的 JSON 响应，
状态码为 401 时还会附加 WWW-Authenticate: Bearer 响应头。各子类通过类属性覆盖默认值。
"""


class AppException(Exception):
    """可向客户端展示的业务错误。"""

    # 默认 HTTP 状态码，子类按语义覆盖。
    status_code = 400
    # 稳定的机器可读错误码，写入错误响应的 code 字段。
    code = "BAD_REQUEST"
    # 未显式传入 message 时使用的默认中文提示。
    default_message = "请求不合法"

    def __init__(self, message: str | None = None):
        """以可公开的 message 初始化业务异常。未传消息时使用子类默认提示，供全局处理器生成响应。

        输入：
            message（str | None，可公开的错误提示）。
        输出：None，无返回值。
        """
        self.message = message if message is not None else self.default_message
        super().__init__(self.message)


class MigrationRequiredException(AppException):
    """数据库结构尚未升级到当前版本，需管理员执行迁移（HTTP 503）。"""

    status_code = 503
    code = "MIGRATION_REQUIRED"
    default_message = "用户租户数据库尚未升级，请联系管理员执行迁移"


class AuthenticationException(AppException):
    """缺少 Bearer 凭据、令牌无效/过期，或账号状态、角色归属不再有效（HTTP 401）。"""

    status_code = 401
    code = "AUTHENTICATION_FAILED"
    default_message = "登录状态无效或已过期"


class ForbiddenException(AppException):
    """已认证但角色或租户归属无权执行该操作（HTTP 403）。"""

    status_code = 403
    code = "FORBIDDEN"
    default_message = "无权进行此操作"


class LoginRateLimitException(AppException):
    """登录失败次数超过限流阈值（HTTP 429）。"""

    status_code = 429
    code = "TOO_MANY_LOGIN_ATTEMPTS"
    default_message = "登录失败次数过多，请稍后再试"


class InvalidCredentialsException(AppException):
    """登录邮箱不存在、密码错误或账号已停用（HTTP 401），对外不区分具体原因。"""

    status_code = 401
    code = "INVALID_CREDENTIALS"
    default_message = "邮箱或密码错误"


class InvalidInviteCodeException(AppException):
    """邀请码为空、不存在、已被重置，或对应租户已停用（HTTP 400）。"""

    code = "INVALID_INVITE_CODE"
    default_message = "邀请码无效或租户已停用"


class TenantDisabledException(AppException):
    """租户依赖校验发现账号所属租户已停用时抛出（HTTP 403），供租户业务接口依赖使用。

    登录、本人资料和改密不经过该检查；租户停用不阻止成员使用当前管理/成员读取接口。
    """

    status_code = 403
    code = "TENANT_DISABLED"
    default_message = "租户已停用"


class PasswordPolicyException(AppException):
    """新密码不符合策略或与原密码相同（HTTP 400）。"""

    status_code = 400
    code = "PASSWORD_POLICY_VIOLATION"
    default_message = "密码不符合要求"


class IncorrectPasswordException(AppException):
    """修改密码时原密码校验失败（HTTP 400）。"""

    status_code = 400
    code = "OLD_PASSWORD_INCORRECT"
    default_message = "原密码错误"


class EmailAlreadyExistsException(AppException):
    """注册邮箱已被占用（HTTP 409）。"""

    status_code = 409
    code = "EMAIL_ALREADY_EXISTS"
    default_message = "该邮箱已注册"


class NotFoundException(AppException):
    """目标资源不存在，或租户角色访问了其他租户的资源（HTTP 404）。"""

    status_code = 404
    code = "NOT_FOUND"
    default_message = "资源不存在"


class AdminRemovalException(AppException):
    """移除成员前需先解除其租户管理员任命（HTTP 409）。"""

    status_code = 409
    code = "ADMIN_REMOVAL_REQUIRES_DEMOTION"
    default_message = "请先解除管理员任命，再移除成员"
