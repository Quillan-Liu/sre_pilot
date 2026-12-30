"""异常处理器模块测试：注册映射、统一错误响应与日志脱敏契约。

覆盖 backend.api.error_handlers.register_exception_handlers 注册到应用的
AppException、DBAPIError、Starlette HTTPException、RequestValidationError、
Exception 五类处理器，以及 401/422/503/500 的响应体、响应头与日志行为。
所有用例都在独立 FastAPI 应用上触发异常，不改动 backend.main.app 的既有路由，
也不依赖真实数据库；真实旧库缺列场景由 test_models_scripts.py 的接口测试覆盖。
"""

import inspect
import logging
from types import SimpleNamespace

import psycopg
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.exceptions import RequestValidationError
from fastapi.testclient import TestClient
from pydantic import BaseModel
from sqlalchemy.exc import DBAPIError
from starlette.exceptions import HTTPException as StarletteHTTPException

from backend import main as main_module
from backend.api import error_handlers
from backend.api.error_handlers import register_exception_handlers
from backend.core.exceptions import AuthenticationException, AppException, ForbiddenException
from backend.main import app as main_app

# 构造 DBAPIError 时固定的敏感 SQL 与参数；任何响应或日志都不得出现这些内容。
_SECRET_STATEMENT = "SELECT password_hash FROM users WHERE email = 'leak@example.test'"
_SECRET_PARAM = "SuperSecretParam!"


class OperationalError(psycopg.OperationalError):
    """psycopg.OperationalError 的测试替身：仅覆盖只读的 diag 属性使其可写入约束名。"""

    @property
    def diag(self):
        """返回测试注入的诊断对象；未注入时为 None。"""
        return self.__dict__.get("_diag")

    @diag.setter
    def diag(self, value):
        """保存测试注入的诊断对象。"""
        self.__dict__["_diag"] = value


def _dbapi_error(message, *, sqlstate=None, constraint=None):
    """构造携带指定驱动消息与模拟诊断字段的 DBAPIError。

    输入：
        message（str，驱动异常消息，用于触发迁移检测分支或未知异常分支）。
        sqlstate（str | None，写入 orig.sqlstate 的模拟 PostgreSQL SQLSTATE）。
        constraint（str | None，写入 orig.diag.constraint_name 的模拟约束名）。
    输出：DBAPIError，statement 与 params 固定携带敏感 SQL 与敏感参数，供测试验证
    响应与日志均不泄露；orig 为 psycopg.OperationalError 的测试替身子类。
    异常：无；构造过程不抛出异常。
    """
    orig = OperationalError(message)
    if sqlstate is not None:
        setattr(orig, "sqlstate", sqlstate)
    if constraint is not None:
        setattr(orig, "diag", SimpleNamespace(constraint_name=constraint))
    return DBAPIError(_SECRET_STATEMENT, {"password": _SECRET_PARAM}, orig)


def _make_client(exception=None):
    """创建注册了异常处理器的独立应用及测试客户端。

    输入：
        exception（Exception | None，不为 None 时注册 GET /test/boom 路由，
        并在每次请求时抛出该异常实例）。
    输出：TestClient，应用已调用 register_exception_handlers；raise_server_exceptions=False
    使未处理异常按服务端真实行为映射为 500 响应，而不是在测试客户端中重新抛出。
    异常：无；应用与路由构造不抛出异常。
    """
    application = FastAPI()
    register_exception_handlers(application)
    if exception is not None:

        async def boom():
            """测试路由：抛出构造客户端时传入的异常实例。"""
            raise exception

        application.add_api_route("/test/boom", boom, methods=["GET"])
    return TestClient(application, raise_server_exceptions=False)


class _ValidationPayload(BaseModel):
    """校验测试用请求体：缺少或类型不符的字段会触发 422 校验错误。"""

    email: str
    password: str


async def _raise_auth_error():
    """测试路由：抛出 401 的 AuthenticationException。"""
    raise AuthenticationException()


async def _raise_forbidden_error():
    """测试路由：抛出 403 的 ForbiddenException。"""
    raise ForbiddenException()


async def _accept_payload(payload: _ValidationPayload):
    """测试路由：请求体通过校验时返回固定成功标记。

    输入：payload（_ValidationPayload，已通过 FastAPI 校验的请求体）。
    输出：dict，固定为 {"ok": True}。
    """
    return {"ok": True}


async def _raise_http_dict_error():
    """测试路由：抛出 detail 为字典且带自定义响应头的 418 HTTPException。"""
    raise HTTPException(
        status_code=418,
        detail={"code": "TEAPOT", "message": "短而粗的茶壶"},
        headers={"X-Error-Source": "handler-test"},
    )


async def _raise_http_plain_error():
    """测试路由：抛出 detail 为字符串且带 Allow 头的 405 HTTPException。"""
    raise HTTPException(
        status_code=405,
        detail="method not allowed",
        headers={"Allow": "POST"},
    )


@pytest.fixture()
def handled_app():
    """构造独立 FastAPI 应用，注册全部异常处理器并挂载业务/校验/HTTP 异常测试路由。

    输入：无（pytest fixture；不使用数据库，不修改 backend.main.app 的既有路由）。
    输出：FastAPI，已调用 register_exception_handlers，并提供 /test/auth-required、
    /test/forbidden、/test/validate、/test/http-dict、/test/http-plain 五个测试路由。
    异常：无；fixture 构造不抛出异常。
    """
    application = FastAPI()
    register_exception_handlers(application)
    application.add_api_route("/test/auth-required", _raise_auth_error, methods=["GET"])
    application.add_api_route("/test/forbidden", _raise_forbidden_error, methods=["GET"])
    application.add_api_route("/test/validate", _accept_payload, methods=["POST"])
    application.add_api_route("/test/http-dict", _raise_http_dict_error, methods=["GET"])
    application.add_api_route("/test/http-plain", _raise_http_plain_error, methods=["GET"])
    return application


def test_register_exception_handlers_registers_all_five_handlers(handled_app):
    """register_exception_handlers 为五类异常注册本模块处理器，main.app 复用同一组实现。

    输入：handled_app（fixture）；同时读取 backend.main.app 的 exception_handlers。
    输出：None；断言 AppException、DBAPIError、Starlette HTTPException、
    RequestValidationError、Exception 五个键都指向 error_handlers 模块内对应函数，
    且 backend.main.app 的注册结果与独立应用一致；不符时抛出 AssertionError。
    """
    expected = {
        AppException: error_handlers.app_error,
        DBAPIError: error_handlers.database_error,
        StarletteHTTPException: error_handlers.http_error,
        RequestValidationError: error_handlers.validation_error,
        Exception: error_handlers.unexpected_error,
    }
    for exc_class, handler in expected.items():
        assert handled_app.exception_handlers[exc_class] is handler
        assert main_app.exception_handlers[exc_class] is handler


def test_authentication_error_returns_401_with_bearer_challenge_only(handled_app):
    """401 业务异常带 WWW-Authenticate: Bearer，非 401 的业务异常不附加该头。

    输入：handled_app（fixture）；分别请求 /test/auth-required 与 /test/forbidden。
    输出：None；断言 401 响应体为 {"code": "AUTHENTICATION_FAILED",
    "message": "登录状态无效或已过期"} 且 www-authenticate=Bearer；403 响应体为
    {"code": "FORBIDDEN", "message": "无权进行此操作"} 且没有 www-authenticate 头；
    不符时抛出 AssertionError。
    """
    client = TestClient(handled_app, raise_server_exceptions=False)

    unauthorized = client.get("/test/auth-required")
    assert unauthorized.status_code == 401, unauthorized.text
    assert unauthorized.json() == {
        "code": "AUTHENTICATION_FAILED",
        "message": "登录状态无效或已过期",
    }
    assert unauthorized.headers.get("www-authenticate") == "Bearer"

    forbidden = client.get("/test/forbidden")
    assert forbidden.status_code == 403, forbidden.text
    assert forbidden.json() == {"code": "FORBIDDEN", "message": "无权进行此操作"}
    assert "www-authenticate" not in forbidden.headers


def test_validation_error_returns_fixed_body_without_echoing_input(handled_app):
    """422 校验错误返回固定文案，响应文本不含字段名、提交值或堆栈信息。

    输入：handled_app（fixture）；向 /test/validate 提交 email 正常但 password 为
    整数的 JSON，触发字段类型错误并使原始校验详情携带输入值。
    输出：None；断言状态码 422，响应体恰为 {"code": "VALIDATION_ERROR",
    "message": "参数不合法"}，响应文本不含 password、非法值、email 取值或 traceback。
    """
    client = TestClient(handled_app, raise_server_exceptions=False)
    response = client.post(
        "/test/validate",
        json={"email": "validation-leak@example.test", "password": 123456789},
    )
    assert response.status_code == 422, response.text
    assert response.json() == {"code": "VALIDATION_ERROR", "message": "参数不合法"}
    for leaked in ("password", "123456789", "validation-leak@example.test"):
        assert leaked not in response.text, leaked
    assert "traceback" not in response.text.lower()


def test_http_exception_keeps_status_detail_and_headers(handled_app):
    """HTTPException 转为统一 JSON，保留状态码与响应头；字典详情直接作为响应体。

    输入：handled_app（fixture）；请求 /test/http-dict（detail 为字典、带自定义头 418）
    与 /test/http-plain（detail 为字符串、带 Allow 头 405）。
    输出：None；断言 418 响应体等于原字典并保留 X-Error-Source；405 响应体为
    {"code": "METHOD_NOT_ALLOWED", "message": "method not allowed"} 并保留 Allow: POST。
    """
    client = TestClient(handled_app, raise_server_exceptions=False)

    structured = client.get("/test/http-dict")
    assert structured.status_code == 418, structured.text
    assert structured.json() == {"code": "TEAPOT", "message": "短而粗的茶壶"}
    assert structured.headers.get("x-error-source") == "handler-test"

    plain = client.get("/test/http-plain")
    assert plain.status_code == 405, plain.text
    assert plain.json() == {"code": "METHOD_NOT_ALLOWED", "message": "method not allowed"}
    assert plain.headers.get("allow") == "POST"


@pytest.mark.parametrize(
    ("message", "sqlstate", "constraint"),
    [
        ("schema mismatch", "42703", None),
        ("schema mismatch", "42P01", None),
        (
            'new row for relation "users" violates check constraint "users_role_check"',
            "23514",
            "users_role_check",
        ),
        (
            'new row for relation "users" violates check constraint "ck_users_role"',
            "23514",
            "ck_users_role",
        ),
    ],
    ids=[
        "postgres-undefined-column",
        "postgres-undefined-table",
        "postgres-users-role-check",
        "postgres-legacy-role-check",
    ],
)
def test_migration_related_database_errors_return_503_without_logging(
    caplog, message, sqlstate, constraint
):
    """旧库缺表/缺列或旧角色约束冲突返回 503 迁移提示，且不输出数据库错误日志。

    输入：
        caplog（pytest.LogCaptureFixture，捕获 backend.main 的 ERROR 日志）。
        message（str，驱动异常消息）。
        sqlstate（str | None，模拟驱动提供的 SQLSTATE 属性）。
        constraint（str | None，模拟驱动诊断信息中的约束名）。
    输出：None；断言状态码 503、响应体恰为固定迁移提示、响应不含敏感 SQL/参数，
    且 caplog 中没有 backend.main 的 database error 记录；不符时抛出 AssertionError。
    """
    caplog.set_level(logging.ERROR, logger="backend.main")
    caplog.clear()
    client = _make_client(_dbapi_error(message, sqlstate=sqlstate, constraint=constraint))

    response = client.get("/test/boom")

    assert response.status_code == 503, response.text
    assert response.json() == {
        "code": "MIGRATION_REQUIRED",
        "message": "用户租户数据库尚未升级，请联系管理员执行迁移",
    }
    assert _SECRET_PARAM not in response.text
    assert "password_hash" not in response.text
    assert "SELECT" not in response.text
    records = [record for record in caplog.records if record.name == "backend.main"]
    assert not records, [record.getMessage() for record in records]


def test_unknown_database_error_logs_no_sql_and_returns_fixed_500(caplog):
    """非迁移类数据库异常记录脱敏 error 日志并返回固定 500，不泄露 SQL 与参数。

    输入：caplog 夹具；GET /test/boom，路由抛出携带敏感 SQL 与参数、驱动消息含
    敏感标记的 DBAPIError。
    输出：None；断言 500 响应体固定为 INTERNAL_ERROR，响应文本不含 SQL、参数、驱动
    消息原文、表列名、异常类型名或 traceback；backend.main 的 database error 日志
    仅含路径/sqlstate/约束/异常类型名，不含 SQL、参数与驱动消息，且不带异常堆栈。
    """
    caplog.set_level(logging.ERROR, logger="backend.main")
    caplog.clear()
    client = _make_client(_dbapi_error("syntax error at or near secret"))

    response = client.get("/test/boom")

    assert response.status_code == 500, response.text
    assert response.json() == {"code": "INTERNAL_ERROR", "message": "服务器内部错误"}
    for leaked in (
        _SECRET_PARAM,
        "password_hash",
        "SELECT",
        "syntax error at or near secret",
        "OperationalError",
    ):
        assert leaked not in response.text, leaked
    assert "traceback" not in response.text.lower()

    records = [record for record in caplog.records if record.name == "backend.main"]
    assert len(records) == 1, [record.getMessage() for record in records]
    record = records[0]
    assert record.levelno == logging.ERROR
    assert record.getMessage() == (
        "database error path=/test/boom sqlstate=None constraint=None error=OperationalError"
    )
    assert record.exc_info is None
    logged = record.getMessage()
    for hidden in (_SECRET_PARAM, "password_hash", "SELECT", "near secret"):
        assert hidden not in logged, hidden


def test_unrelated_check_constraint_database_error_returns_500(caplog):
    """SQLSTATE 23514 但约束名与 role/guest/member/users_check 无关时按未知异常处理。

    输入：caplog 夹具；GET /test/boom，路由抛出 sqlstate=23514、约束名为 status_check
    且消息仅提到 users 表 CHECK 约束的 DBAPIError。
    输出：None；断言返回 500 INTERNAL_ERROR（而非 503 迁移提示），并产生一条
    backend.main 的 database error 日志，日志含 sqlstate=23514 与约束名 status_check。
    """
    caplog.set_level(logging.ERROR, logger="backend.main")
    caplog.clear()
    error = _dbapi_error(
        'new row for relation "users" violates check constraint "status_check"',
        sqlstate="23514",
        constraint="status_check",
    )
    client = _make_client(error)

    response = client.get("/test/boom")

    assert response.status_code == 500, response.text
    assert response.json() == {"code": "INTERNAL_ERROR", "message": "服务器内部错误"}
    records = [record for record in caplog.records if record.name == "backend.main"]
    assert [record.getMessage() for record in records] == [
        "database error path=/test/boom sqlstate=23514 constraint=status_check "
        "error=OperationalError"
    ]


def test_unhandled_exception_returns_fixed_500_and_logs_stack(caplog):
    """未处理异常向客户端返回固定 500，服务端日志保留完整异常堆栈。

    输入：caplog 夹具；GET /test/boom，路由抛出带敏感标记的 RuntimeError。
    输出：None；断言 500 响应体固定为 INTERNAL_ERROR，响应文本不含异常消息、异常类型、
    堆栈或敏感标记；backend.main 的 unhandled error 日志记录请求路径与异常类型名，
    并通过 exc_info 携带当前异常堆栈，日志文本包含响应中被隐藏的敏感标记。
    """
    caplog.set_level(logging.ERROR, logger="backend.main")
    caplog.clear()
    secret = "InternalSecretValue-42"
    client = _make_client(RuntimeError(f"unhandled {secret}"))

    response = client.get("/test/boom")

    assert response.status_code == 500, response.text
    assert response.json() == {"code": "INTERNAL_ERROR", "message": "服务器内部错误"}
    for leaked in (secret, "RuntimeError", "Traceback", "unhandled"):
        assert leaked not in response.text, leaked

    records = [record for record in caplog.records if record.name == "backend.main"]
    assert len(records) == 1, [record.getMessage() for record in records]
    record = records[0]
    assert record.levelno == logging.ERROR
    assert record.getMessage() == "unhandled error path=/test/boom type=RuntimeError"
    assert record.exc_info is not None
    assert record.exc_info[0] is RuntimeError
    assert secret in caplog.text


def test_main_only_wires_handlers_and_keeps_no_handler_details():
    """main.py 只负责注册处理器：不再暴露异常处理细节对象或旧处理器函数名。

    输入：无；读取 backend.main 模块对象、源码文本与 backend.main.app.exception_handlers。
    输出：None；断言 main 模块不包含 JSONResponse、RequestValidationError、DBAPIError、
    HTTPException、HTTPStatus、AppException、MigrationRequiredException 导入及五个旧
    处理器函数名；源码中不出现 @app.exception_handler 或 add_exception_handler 调用；
    同时 app 的五类处理器均指向 error_handlers 模块实现。
    """
    for name in (
        "JSONResponse",
        "RequestValidationError",
        "DBAPIError",
        "HTTPException",
        "HTTPStatus",
        "AppException",
        "MigrationRequiredException",
        "app_error",
        "database_error",
        "http_error",
        "validation_error",
        "unexpected_error",
    ):
        assert not hasattr(main_module, name), name

    assert main_module.register_exception_handlers is register_exception_handlers
    source = inspect.getsource(main_module)
    assert "@app.exception_handler" not in source
    assert "add_exception_handler" not in source

    expected = {
        AppException: error_handlers.app_error,
        DBAPIError: error_handlers.database_error,
        StarletteHTTPException: error_handlers.http_error,
        RequestValidationError: error_handlers.validation_error,
        Exception: error_handlers.unexpected_error,
    }
    for exc_class, handler in expected.items():
        assert main_app.exception_handlers[exc_class] is handler
