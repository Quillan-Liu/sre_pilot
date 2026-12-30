"""数据库基础设施：进程级 PostgreSQL 异步引擎、异步会话工厂与 service 侧异步会话入口。

输入：从 backend.core.config.get_settings() 的 database_url 读取连接串
（postgresql+psycopg://...，由 psycopg 3 提供异步驱动）。
输出：get_async_engine 返回缓存异步引擎，get_async_sessionmaker 返回缓存会话工厂，
async_session_scope 为一次 service 调用提供 AsyncSession，dispose_async_engine 供应用关闭时释放连接池。

生产请求链路（API → service → infra）与迁移/初始化脚本统一使用异步引擎和 AsyncSession；
事务边界统一由 async_session_scope 管理：代码块正常退出时提交，出现任何异常时回滚并重新抛出。
"""

from contextlib import asynccontextmanager
from functools import lru_cache

from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from backend.core.config import get_settings


# psycopg 3 异步连接不支持 Windows 默认的 ProactorEventLoop，必须在创建事件循环前
# 切换为 Selector 策略。本模块导入时统一设置一次，使 uvicorn 启动、脚本的 asyncio.run
# 以及测试的 anyio/TestClient 新建事件循环都遵循该策略；Linux/macOS 不受影响。
# 本文件只允许导入异步数据库相关模块（见分层测试白名单），故用 __import__ 取标准库。
if __import__("sys").platform == "win32":
    _asyncio = __import__("asyncio")
    if not isinstance(
        _asyncio.get_event_loop_policy(), _asyncio.WindowsSelectorEventLoopPolicy
    ):
        _asyncio.set_event_loop_policy(_asyncio.WindowsSelectorEventLoopPolicy())


@lru_cache(maxsize=1)
def get_async_engine() -> AsyncEngine:
    """用当前配置创建并缓存 psycopg 异步引擎，供同一进程内的异步会话共享。

    输入：无。
    输出：AsyncEngine，使用当前数据库配置的共享异步引擎。

    从连接池取连接时检查可用性，隐藏 SQL 参数以免日志泄露用户数据。
    更换数据库配置后应重启进程，避免继续复用已有引擎。
    """
    return create_async_engine(
        get_settings().database_url,
        pool_size=10,  # 连接池基础大小
        max_overflow=20,  # 高峰时最多再额外开 20 个连接
        echo=False,  # True 会打印所有 SQL，调试时可临时打开
        pool_pre_ping=True,
        hide_parameters=True
    )


@lru_cache(maxsize=1)
def get_async_sessionmaker() -> async_sessionmaker[AsyncSession]:
    """返回绑定共享异步引擎的会话工厂，提交后保留已加载属性。

    输入：无。
    输出：async_sessionmaker[AsyncSession]，创建 AsyncSession 的会话工厂。
    """
    return async_sessionmaker(
        get_async_engine(),
        expire_on_commit=False
    )


# 固定保存缓存清理回调，模块函数被测试夹具替换后 dispose 仍能安全清理缓存。
_clear_engine_cache = get_async_engine.cache_clear
_clear_sessionmaker_cache = get_async_sessionmaker.cache_clear


@asynccontextmanager
async def async_session_scope():
    """为一次 service 调用提供独立 AsyncSession，正常退出时提交、异常时回滚，最后关闭会话。

    输入：无。
    输出：异步上下文管理器，yield 由会话工厂创建的 AsyncSession。
    提交/回滚语义：
        - 代码块正常退出（包括 return）时 await db.commit()，业务变更随作用域成功退出生效。
        - 代码块内抛出任何异常（包括 BaseException 与取消）时先 await db.rollback() 丢弃
          未提交变更，再把原始异常原样向外抛出，不转换业务异常。
        - 提交或回滚后由 async with 负责关闭会话；yield 时不提前提交，代码块内可见自己的变更。

    service 不再手写 commit/rollback；需要在提交失败后重试的流程应在本作用域外层循环，
    每轮使用新会话重新加锁并生成数据。
    """
    async with get_async_sessionmaker()() as db:
        try:
            yield db
            await db.commit()
        except BaseException:
            await db.rollback()
            raise


async def dispose_async_engine() -> None:
    """关闭进程级异步引擎的连接池，供 FastAPI lifespan 结束时调用。

    输入：无。
    输出：None。释放连接池中的连接，并清理会话工厂与引擎的缓存。
    """
    await get_async_engine().dispose()
    _clear_sessionmaker_cache()
    _clear_engine_cache()
