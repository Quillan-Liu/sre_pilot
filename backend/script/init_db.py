"""在运行 migrate.py 之后创建首位平台管理员（PostgreSQL 异步会话）。

平台管理员只能由本脚本在首次部署时创建；公开注册、角色修改接口都不能授予平台权限。
已有平台管理员（包括已停用的）时直接跳过，不覆盖既有账号。

输入：无命令行参数；交互运行时从终端读取邮箱、显示名与两次密码，数据库连接来自
backend.infra.database.async_session_scope（受 DATABASE_URL 控制）。
输出：main 为协程，成功时向标准输出打印新管理员 UUID；跳过或失败时打印提示/错误信息。
异常：输入不合法或数据库异常由 main 及 __main__ 入口转换为 SystemExit。
"""
import asyncio
import re
import sys
from getpass import getpass
from pathlib import Path

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError, OperationalError, ProgrammingError

from backend.core.security import hash_password, normalize_email, validate_password_policy
from backend.infra.database import async_session_scope
from backend.infra.models import User

EMAIL_PATTERN = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")


async def existing_admin(db):
    """使用传入会话查询任一平台管理员的 UUID，没有记录时返回 None。

    输入：db (AsyncSession)，执行查询的异步数据库会话。
    输出：UUID | None，首条匹配记录的账号 ID，无记录时为 None。

    停用账号也算已初始化，重复执行脚本不会因此创建额外的平台账号。
    """
    return await db.scalar(select(User.id).where(User.role == "PLATFORM_ADMIN").limit(1))


def validate_admin_fields(email: str, name: str) -> tuple[str, str]:
    """校验并返回规范化后的邮箱和去空白后的显示名。

    输入：email（str），待创建的登录邮箱，允许首尾空白；name（str），显示名，
    允许首尾空白。
    输出：tuple[str, str]，(规范化后的邮箱, 去除首尾空白的显示名)，邮箱长度
    不超过 254 且符合 EMAIL_PATTERN，显示名长度为 1–50。
    异常：邮箱格式不合法或显示名长度不合法时抛出 ValueError，消息可直接展示给用户。
    """
    email = normalize_email(email)
    name = name.strip()
    if len(email) > 254 or not EMAIL_PATTERN.fullmatch(email):
        raise ValueError("邮箱格式不正确")
    if not 1 <= len(name) <= 50:
        raise ValueError("显示名须为 1–50 个字符")
    return email, name


async def main():
    """交互创建首位平台管理员，已存在时直接退出，成功时输出账号 UUID。

    输入：无。运行时从终端读取邮箱、显示名和两次密码。
    输出：None，初始化结果打印到终端。

    先检查账号再提示输入，避免等待用户输入时占用写锁。PostgreSQL 下在写入事务内
    锁表并复查，防止并发初始化。输入不合法时通过 SystemExit 中止，数据库约束冲突
    交给命令行入口处理。
    """
    async with async_session_scope() as db:
        if await existing_admin(db):
            print("已有平台管理员，跳过初始化")
            return

    email = input("管理员邮箱：")
    name = input("显示名：")
    try:
        email, name = validate_admin_fields(email, name)
    except ValueError as exc:
        raise SystemExit(str(exc)) from None
    password = getpass("密码：")
    if password != getpass("确认密码："):
        raise SystemExit("两次输入不一致")
    try:
        validate_password_policy(password)
    except ValueError as exc:
        raise SystemExit(str(exc)) from None

    admin = User(
        email=email,
        display_name=name,
        role="PLATFORM_ADMIN",
        tenant_id=None,
        password_hash=hash_password(password),
    )
    async with async_session_scope() as db, db.begin():
        await db.execute(text("LOCK TABLE users IN SHARE ROW EXCLUSIVE MODE"))
        if await existing_admin(db):
            print("已有平台管理员，跳过初始化")
            return
        db.add(admin)
    print(admin.id)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except IntegrityError:
        raise SystemExit("初始化失败：邮箱已存在或账号不符合数据库约束") from None
    except (OperationalError, ProgrammingError):
        raise SystemExit(
            "初始化失败：数据库不可用或表结构尚未升级，请先运行 python -m backend.script.migrate"
        ) from None
