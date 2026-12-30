"""FastAPI 全局异常处理器：统一把业务、数据库、HTTP、参数校验与未处理异常转换为 JSON 响应。

本模块由 backend.main 在创建应用并挂载路由后调用 register_exception_handlers(app) 完成注册；
处理器只负责把异常转换为响应并记录必要的日志，不创建应用、不挂载路由，也不访问数据库。

输入：register_exception_handlers(app) 的 app（FastAPI，待注册处理器的应用实例）。
输出：无返回值；注册后应用对 AppException、DBAPIError、Starlette HTTPException、
RequestValidationError 与未处理的 Exception 使用本模块的处理器，响应体、状态码、
响应头、日志内容与脱敏规则均与迁移前 backend.main 中的实现一致。
异常：本模块导入时不抛出异常；各处理器本身不向外抛出业务异常；日志沿用原
backend.main logger 输出。
"""

from http import HTTPStatus

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy.exc import DBAPIError
from starlette.exceptions import HTTPException

from backend.core.exceptions import AppException, MigrationRequiredException
from backend.core.logger import get_logger

# 沿用异常处理器原先位于 backend.main 时的 logger 名称，使日志格式中的 logger 名与迁移前逐字一致。
logger = get_logger("backend.main")


async def app_error(request: Request, exc: AppException) -> JSONResponse:
    """将业务异常映射为含错误码和提示的 JSON 响应。认证失败时附加 Bearer 认证响应头。

    本处理器原定义于 backend.main，现迁入 backend.api.error_handlers，由
    register_exception_handlers(app) 注册到应用，行为与原实现一致。

    输入：
        request（Request，当前 HTTP 请求）。
        exc（AppException，当前捕获的业务异常，携带 code、message 与 status_code）。
    输出：JSONResponse，响应体为 {"code": exc.code, "message": exc.message}，状态码为
    exc.status_code；仅当状态码为 401 时附加响应头 WWW-Authenticate: Bearer。
    异常：无；正常返回 JSONResponse，不向外抛出业务异常。
    """
    headers = {"WWW-Authenticate": "Bearer"} if exc.status_code == 401 else None
    return JSONResponse(
        {"code": exc.code, "message": exc.message}, status_code=exc.status_code, headers=headers
    )


async def database_error(request: Request, exc: DBAPIError) -> JSONResponse:
    """识别旧库缺表/缺列或旧角色约束冲突并返回 503 迁移提示，其他数据库异常返回固定 500。

    本处理器原定义于 backend.main，现迁入 backend.api.error_handlers，由
    register_exception_handlers(app) 注册到应用，行为与原实现一致。

    输入：request（Request，当前请求），exc（DBAPIError，数据库驱动异常）。
    输出：JSONResponse，503 迁移提示（复用 app_error 与 MigrationRequiredException 构造），
    其他数据库异常在记录 error 日志后返回 500 {"code": "INTERNAL_ERROR", "message": "服务器内部错误"}；
    不向客户端返回 SQL 或数据库连接信息。
    日志：非迁移类异常仅记录请求路径、sqlstate、约束名与驱动异常类型名，不输出 SQL、
    参数或驱动异常消息原文。
    异常：无；处理过程不向外抛出异常。
    """
    orig = exc.orig
    state = getattr(orig, "sqlstate", None)
    diag = getattr(orig, "diag", None)
    constraint = getattr(diag, "constraint_name", None)
    message = str(orig)
    lowered = message.lower()
    constraint_name = (constraint or "").lower()

    missing_object = state in {"42703", "42P01"}
    legacy_check = False
    if state == "23514" and "users" in lowered:
        legacy_check = "role" in constraint_name or "role" in lowered or "users_check" in constraint_name
    if missing_object or legacy_check:
        return await app_error(request, MigrationRequiredException())
    logger.error(
        "database error path=%s sqlstate=%s constraint=%s error=%s",
        request.url.path, state, constraint, type(orig).__name__,
    )
    return JSONResponse(
        {"code": "INTERNAL_ERROR", "message": "服务器内部错误"}, status_code=500
    )


async def http_error(request: Request, exc: HTTPException) -> JSONResponse:
    """将框架 HTTP 异常转为统一 JSON 响应，保留状态码和响应头。已有字典详情时直接使用。

    本处理器原定义于 backend.main，现迁入 backend.api.error_handlers，由
    register_exception_handlers(app) 注册到应用，行为与原实现一致。

    输入：
        request（Request，当前 HTTP 请求）。
        exc（HTTPException，当前捕获的异常，含 starlette.exceptions.HTTPException 子类
        fastapi.HTTPException）。
    输出：JSONResponse，detail 为字典时直接作为响应体；否则响应体为
    {"code": HTTPStatus(exc.status_code).name, "message": str(exc.detail)}；状态码与
    响应头沿用 exc。
    异常：detail 非字典且 exc.status_code 不是标准 HTTP 状态码时，构造 HTTPStatus 会
    抛出 ValueError（与原实现一致）。
    """
    data = exc.detail
    if not isinstance(data, dict):
        data = {"code": HTTPStatus(exc.status_code).name, "message": str(data)}
    return JSONResponse(data, status_code=exc.status_code, headers=exc.headers)


async def validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
    """返回固定的 422 校验错误，不包含字段名或输入值，避免回显客户端自选字段和敏感内容。

    本处理器原定义于 backend.main，现迁入 backend.api.error_handlers，由
    register_exception_handlers(app) 注册到应用，行为与原实现一致。

    输入：
        request（Request，当前 HTTP 请求）。
        exc（RequestValidationError，当前捕获的异常；其字段名与输入值不写入响应）。
    输出：JSONResponse，状态码 422，响应体固定为
    {"code": "VALIDATION_ERROR", "message": "参数不合法"}。
    异常：无；不向外抛出异常。
    """
    return JSONResponse({"code": "VALIDATION_ERROR", "message": "参数不合法"}, status_code=422)


async def unexpected_error(request: Request, exc: Exception) -> JSONResponse:
    """将未处理异常转换为固定的 500 响应，避免向客户端暴露堆栈和内部数据。

    本处理器原定义于 backend.main，现迁入 backend.api.error_handlers，由
    register_exception_handlers(app) 注册到应用，行为与原实现一致。

    输入：
        request（Request，当前 HTTP 请求）。
        exc（Exception，当前捕获的未处理异常）。
    输出：JSONResponse，状态码 500，响应体固定为
    {"code": "INTERNAL_ERROR", "message": "服务器内部错误"}。
    日志：以 exception 级别记录请求路径与异常类型名（含异常堆栈），不写入响应。
    异常：无；不向外抛出异常。
    """
    logger.exception("unhandled error path=%s type=%s", request.url.path, type(exc).__name__)
    return JSONResponse({"code": "INTERNAL_ERROR", "message": "服务器内部错误"}, status_code=500)


def register_exception_handlers(app: FastAPI) -> None:
    """在给定 FastAPI 应用上注册全部全局异常处理器，替代 main.py 中的装饰器注册。

    注册顺序与迁移前 backend.main 的装饰器顺序一致：AppException、DBAPIError、
    Starlette HTTPException、RequestValidationError、Exception；已存在的同名默认
    处理器（如 HTTPException、RequestValidationError）会被本模块的实现覆盖。

    输入：
        app（FastAPI，待注册的应用实例，通常为 backend.main.app）。
    输出：None，无返回值；副作用为写入 app.exception_handlers，不挂载路由、不修改数据库。
    异常：传入对象不支持 add_exception_handler（如非 Starlette/FastAPI 应用）时抛出
    AttributeError，调用方需保证传入 FastAPI 实例。
    """
    app.add_exception_handler(AppException, app_error)
    app.add_exception_handler(DBAPIError, database_error)
    app.add_exception_handler(HTTPException, http_error)
    app.add_exception_handler(RequestValidationError, validation_error)
    app.add_exception_handler(Exception, unexpected_error)
