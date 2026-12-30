"""认证与管理服务的纯命令对象：service 的业务入口入参，不依赖 FastAPI、Pydantic 或 ORM。

输入：由 API 层把已校验的 Request DTO 逐字段映射为对应 Command。
输出：不可变命令对象，供 service 读取业务字段；业务校验仍在 service 内完成。
"""

from dataclasses import dataclass
from uuid import UUID


# ---------------------------------------------------------------------------
# 认证服务命令
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class LoginCommand:
    """登录命令：邮箱、密码与绑定层解析的客户端地址。"""

    email: str
    password: str
    client_ip: str = "unknown"


@dataclass(frozen=True)
class RegisterCommand:
    """注册命令：邮箱、密码、显示名与可选邀请码（空串表示不加入租户）。"""

    email: str
    password: str
    display_name: str
    invite_code: str = ""


@dataclass(frozen=True)
class JoinTenantCommand:
    """加入租户命令：仅邀请码。"""

    invite_code: str


@dataclass(frozen=True)
class ChangePasswordCommand:
    """修改密码命令：原密码与新密码。"""

    old_password: str
    new_password: str


@dataclass(frozen=True)
class EditProfileCommand:
    """修改本人资料命令：新显示名。"""

    display_name: str


# ---------------------------------------------------------------------------
# 管理服务命令
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TenantListCommand:
    """平台租户列表命令：分页参数与名称关键字。"""

    page: int = 1
    page_size: int = 20
    keyword: str = ""


@dataclass(frozen=True)
class CreateTenantCommand:
    """创建租户命令：租户名称。"""

    name: str


@dataclass(frozen=True)
class SetTenantStatusCommand:
    """设置租户状态命令：目标租户编号与状态。"""

    tenant_id: UUID
    status: str


@dataclass(frozen=True)
class PlatformUserListCommand:
    """平台用户列表命令：分页、关键字与可选角色/状态/租户筛选。"""

    page: int = 1
    page_size: int = 20
    keyword: str = ""
    role: str | None = None
    status: str | None = None
    tenant_id: UUID | None = None


@dataclass(frozen=True)
class SetUserStatusCommand:
    """设置账号状态命令：目标账号编号与状态。"""

    user_id: UUID
    status: str


@dataclass(frozen=True)
class SetMemberRoleCommand:
    """任免租户成员角色命令：目标租户、账号与角色。"""

    tenant_id: UUID
    user_id: UUID
    role: str


@dataclass(frozen=True)
class RenameTenantCommand:
    """重命名租户命令：目标租户编号与新名称。"""

    tenant_id: UUID
    name: str


@dataclass(frozen=True)
class GetInviteCodeCommand:
    """读取邀请码命令：目标租户编号。"""

    tenant_id: UUID


@dataclass(frozen=True)
class ResetInviteCodeCommand:
    """重置邀请码命令：目标租户编号。"""

    tenant_id: UUID


@dataclass(frozen=True)
class ListMembersCommand:
    """租户成员列表命令：目标租户、分页参数与显示名关键字。"""

    tenant_id: UUID
    page: int = 1
    page_size: int = 20
    keyword: str = ""


@dataclass(frozen=True)
class RemoveMemberCommand:
    """移除成员命令：目标租户编号与账号编号。"""

    tenant_id: UUID
    user_id: UUID
