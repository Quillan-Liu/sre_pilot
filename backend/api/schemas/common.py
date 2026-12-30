"""跨资源共用的请求/响应模型与公共类型定义。

本模块是 api.schemas 包最底层的公共依赖：只依赖 core.security，不导入租户、用户、认证或查询模块。
- 公共字面量类型统一约束角色、状态、名称、邮箱与邀请码，供各资源模型复用。
- RequestBody 统一所有请求体的 extra="forbid"、隐藏校验输入和邮箱前置规范化。
- Page[T] 为所有分页响应提供统一的 items/total/page/page_size 信封。
- ErrorResponse 描述全局处理器返回的固定 code/message 错误结构。
"""

from typing import Annotated, Generic, Literal, TypeVar

from pydantic import BaseModel, ConfigDict, StringConstraints, field_validator

from backend.core.security import normalize_email


# 租户管理接口可授予或修改的两种租户角色。
TenantRole = Literal["TENANT_ADMIN", "TENANT_USER"]
# 平台账号的四种合法角色，与数据库 ck_users_role 约束一致。
Role = Literal["PLATFORM_ADMIN", "TENANT_ADMIN", "TENANT_USER", "USER"]
# 账号与租户的启停状态。
Status = Literal["ACTIVE", "DISABLED"]
# 显示名：去首尾空白后 1–50 个字符。
Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=50)]
# 邮箱：最长 254 个字符，且需符合简单的 local@domain.tld 格式；去空白与小写化由 RequestBody.clean_email 完成。
Email = Annotated[str, StringConstraints(max_length=254, pattern=r"^[^\s@]+@[^\s@]+\.[^\s@]+$")]
# 邀请码：去首尾空白后最长 128 个字符；是否为空或有效由业务层查询租户判断。
InviteCode = Annotated[str, StringConstraints(strip_whitespace=True, max_length=128)]

# 分页响应中单条记录的类型变量，由 Page[T] 绑定具体响应模型。
T = TypeVar("T")


class RequestBody(BaseModel):
    """所有请求体的基类：拒绝未知字段，并在校验错误中隐藏原始输入值。

    配置：
        extra="forbid"：提交未声明的字段（如 role、tenant_id、status、token_version）会返回 422。
        hide_input_in_errors=True：校验错误不回显客户端输入，避免泄露密码等敏感内容。

    子类声明 email 字段时会自动复用 clean_email 做前置规范化。
    """

    # 统一请求体配置：拒绝额外字段，校验错误中隐藏提交值。
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    @field_validator("email", mode="before", check_fields=False)
    @classmethod
    def clean_email(cls, value):
        """对邮箱执行格式校验前的规范化。非字符串原样交给字段类型校验器处理。

        输入：
            value（object，待校验的邮箱原始值）。
        输出：object，规范化后的邮箱或原始非字符串值。
        抛出：无；normalize_email 只对字符串去空白并转小写。
        """
        return normalize_email(value) if isinstance(value, str) else value


class Page(BaseModel, Generic[T]):
    """通用分页响应信封，供各资源的 *Page 响应模型继承复用。

    约束：
        items 为本页记录、total 为过滤后总数、page 为当前页码、page_size 为每页数量；
        字段不做额外字段过滤以外的业务校验，保持与原有分页响应完全一致的 JSON shape。
    """

    # 本页记录列表，元素类型由具体 Page[T] 注入。
    items: list[T]
    # 过滤后记录总数，不受当前分页限制。
    total: int
    # 当前页码，从 1 开始。
    page: int
    # 当前每页数量。
    page_size: int


class ErrorResponse(BaseModel):
    """全局异常处理器返回的统一错误响应结构。

    约束：
        仅包含非空字符串 code 与 message 两个字段，不暴露字段名、提交值或堆栈信息。
    """

    # 统一错误码，例如 VALIDATION_ERROR 或 AUTHENTICATION_FAILED。
    code: str
    # 面向客户端的固定错误提示。
    message: str
