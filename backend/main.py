"""SRE Pilot 的 FastAPI 应用入口：创建应用、挂载路由、启动生命周期与注册全局异常处理器。

输入：导入本模块时无需参数；运行时从环境变量及根目录 .env 经 Settings 读取配置。
输出：模块级 app（FastAPI 实例），供 uvicorn 或测试客户端使用。
异常：导入阶段不执行启动校验；应用启动时 lifespan 会校验日志级别与 JWT 密钥。
"""

import sys
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI

if __name__ == "__main__" and not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend.api.error_handlers import register_exception_handlers
from backend.api.router import api_router
from backend.core.config import get_settings
from backend.core.logger import configure_logging
from backend.infra.composition import create_unit_of_work as create_sqlalchemy_unit_of_work
from backend.infra.database import dispose_async_engine
from backend.service.runtime import configure_unit_of_work_factory

# 应用装配阶段一次性绑定抽象 UnitOfWork 工厂，具体 SQLAlchemy 实现由 infra 提供。
configure_unit_of_work_factory(create_sqlalchemy_unit_of_work)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """应用启动时配置统一日志并校验 JWT 密钥，关闭时释放异步数据库引擎连接池。

    启动时先调用 configure_logging() 初始化日志（LOG_LEVEL 非法时在此抛出异常中止启动），
    再校验 JWT 密钥；少于 32 个字符即抛出 RuntimeError 并中止启动。
    退出时无论启动校验后的运行是否异常，都在 finally 中 await dispose_async_engine()。

    输入：
        app（FastAPI，当前应用）。
    输出：异步上下文管理器，启动校验通过后 yield None。
    异常：LOG_LEVEL 非法时 configure_logging() 抛出 ValidationError；JWT 密钥去掉首尾
    空白后少于 32 个字符时抛出 RuntimeError，均中止应用启动。
    """
    configure_logging()
    if len(get_settings().jwt_secret_key.get_secret_value().strip()) < 32:
        raise RuntimeError("JWT_SECRET_KEY 至少需要 32 个字符")
    try:
        yield
    finally:
        await dispose_async_engine()


app = FastAPI(title="SRE Pilot", lifespan=lifespan)
app.include_router(api_router)
register_exception_handlers(app)


if __name__ == "__main__":
    import uvicorn

    loop = "backend.core.loop:selector_loop_factory" if sys.platform == "win32" else "auto"
    uvicorn.run(app, host="127.0.0.1", port=8000, loop=loop)
