"""严格分层依赖、唯一 JWT 鉴权与权限下沉的验收测试。

分层契约（api → service；service 内 ports/domain 不依赖外层；infra.adapters 实现 ports 并依赖 infra.models）：
- backend/api/** 生产文件不导入 backend.infra.* 或 backend.infra.models；除 error_handlers.py 仅引用
  sqlalchemy.exc.DBAPIError 外不导入 sqlalchemy；不出现会话访问或 DB/Session/get_db 接线名称。
- 路由函数只接收一个统一 Request DTO（参数名 request）与一个通过 Depends(get_current_user)
  注入的 user 参数；公开接口只有 request，无输入接口只有 user；不注入 service 对象、数据库或权限别名。
- api/deps.py 只保留 get_current_user；api/requests.py 只用 FastAPI 原生
  Path/Query/Body 把参数组装成 DTO。
- service/auth 与 service/management 公共入口自行经 backend.service.runtime 创建工作单元
  （UnitOfWork）管理事务，内部 helper 接收 uow 并通过 ports 的 UserRepository/TenantRepository
  访问领域对象；三个 service 都不导入 sqlalchemy、ORM 模型、infra、adapters、schemas 或
  backend.api，identity 不导入 FastAPI；service/dependencies.py 已删除。
- backend 顶层代码层只保留 api、service、infra、core 四个目录；main.py、script、tests 为非层入口/脚本/测试，
  旧顶层 services、domain、ports、adapters、schemas、models 与 composition.py 均不再存在。
- JWT 签发/解析纯函数只在 core.security；auth 服务调用签发，identity 服务按 token 查库并校验
  账号状态、token_version、角色/租户归属。
- 权限规则全部在 service：平台列表/管理接口仅 PLATFORM_ADMIN，/tenants/* 共享接口由 service 的
  authorize_actor 按平台/租户角色与归属判定。
- infra.database 只提供异步引擎、async_sessionmaker、AsyncSession 与 async_session_scope，
  不保留任何同步引擎/会话入口。
- 测试夹具在 infra.database 的 get_async_engine/get_async_sessionmaker 处集中注入指向
  PostgreSQL 随机临时库的 NullPool 异步引擎，不使用 app.dependency_overrides。
"""

from __future__ import annotations

import ast
import inspect
import time
import uuid
from dataclasses import fields as dataclass_fields
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Annotated, get_args, get_origin

import jwt
import pytest
from fastapi.params import Depends as DependsMetadata
from fastapi.params import Query as QueryMetadata
from fastapi.routing import APIRoute
from pydantic import BaseModel
from sqlalchemy import select

from backend.api import deps as api_deps
from backend.core.config import get_settings
from backend.core.exceptions import AuthenticationException, ForbiddenException
from backend.core.security import create_access_token
from backend.infra import database as database_module
from backend.infra.models import User
from backend.main import app
from backend.api.schemas.user import UserPublic
from backend.service import auth as auth_service
from backend.service import identity
from backend.service import management as management_service
from backend.service.commands import PlatformUserListCommand, TenantListCommand
from backend.service.domain.user import Tenant as DomainTenant
from backend.service.domain.user import User as DomainUser
from backend.service.results import TenantPageResult, UserPageResult
from backend.tests.support import (
    ROOT_EMAIL,
    assert_error,
    bearer,
    create_tenant,
    login_session,
    plain_user,
    tenant_user,
)

BACKEND_DIR = Path(__file__).resolve().parents[1]
API_DIR = BACKEND_DIR / "api"
SERVICE_DEPENDENCIES = BACKEND_DIR / "service" / "dependencies.py"

# 既有例外：backend/api/error_handlers.py 需要向 FastAPI 注册 sqlalchemy.exc.DBAPIError
# 异常类型，只引用异常类，不创建会话、不构造查询、不访问数据库；其他 API 生产文件不得导入 sqlalchemy。
API_SQLALCHEMY_IMPORT_ALLOWLIST = {"error_handlers.py": {"sqlalchemy.exc"}}
ALLOWED_DBAPIERROR_NAMES = {"DBAPIError"}

# 直接数据库访问的识别规则：对名为 db/session 的对象访问会话方法、访问对象的 .db/.session
# 属性、调用 SQL 查询构造器，或在 API 代码中引用 DB/Session/get_db 等数据库接线名称。
SESSION_NAMES = {"db", "session"}
SESSION_RELATED_NAMES = {
    "DB", "Session", "AsyncSession", "SessionLocal", "get_db",
    "get_async_engine", "get_async_sessionmaker", "async_session_scope",
}
DB_ACCESS_METHODS = {
    "get", "scalar", "scalars", "scalar_one", "scalar_one_or_none", "execute",
    "exec_driver_sql", "query", "commit", "rollback", "flush", "refresh", "add",
    "delete", "merge", "begin", "close",
}
SQL_QUERY_CALLS = {"select", "insert", "update", "delete"}
AWAITABLE_DB_METHODS = {
    "get", "scalar", "scalars", "scalar_one", "scalar_one_or_none", "execute",
    "exec_driver_sql", "commit", "rollback", "flush", "refresh", "delete", "merge", "close",
}

# 每个已注册业务路由允许出现的端点参数集合：公开接口只有 request，无输入接口只有 user。
EXPECTED_ROUTE_ARGS = {
    ("POST", "/api/v1/auth/register"): {"request"},
    ("POST", "/api/v1/auth/login"): {"request"},
    ("POST", "/api/v1/auth/join-tenant"): {"request", "user"},
    ("GET", "/api/v1/auth/me"): {"user"},
    ("POST", "/api/v1/auth/change-password"): {"request", "user"},
    ("PATCH", "/api/v1/auth/me"): {"request", "user"},
    ("POST", "/api/v1/auth/leave-tenant"): {"user"},
    ("GET", "/api/v1/platform/tenants"): {"request", "user"},
    ("POST", "/api/v1/platform/tenants"): {"request", "user"},
    ("PATCH", "/api/v1/platform/tenants/{tenant_id}/status"): {"request", "user"},
    ("GET", "/api/v1/platform/users"): {"request", "user"},
    ("PATCH", "/api/v1/platform/users/{user_id}/status"): {"request", "user"},
    ("PATCH", "/api/v1/platform/tenants/{tenant_id}/users/{user_id}/role"): {"request", "user"},
    ("PATCH", "/api/v1/tenants/{tenant_id}"): {"request", "user"},
    ("GET", "/api/v1/tenants/{tenant_id}/invite-code"): {"request", "user"},
    ("POST", "/api/v1/tenants/{tenant_id}/invite-code/reset"): {"request", "user"},
    ("GET", "/api/v1/tenants/{tenant_id}/users"): {"request", "user"},
    ("DELETE", "/api/v1/tenants/{tenant_id}/users/{user_id}/membership"): {"request", "user"},
}

AUTH_PUBLIC_FUNCTIONS = [
    "login", "register", "join_tenant", "change_password", "edit_profile", "leave_tenant",
]
MANAGEMENT_PUBLIC_FUNCTIONS = [
    "list_tenants", "create_tenant", "set_tenant_status", "list_users", "set_user_status",
    "set_member_role", "rename_tenant", "get_invite_code", "reset_invite_code",
    "list_members", "remove_member",
]


def _api_production_files() -> list[Path]:
    """列出 backend/api 下全部生产 Python 文件，按路径排序以保证失败信息稳定。

    输入：无，使用模块级 API_DIR。
    输出：list[Path]，backend/api/**/*.py 的绝对路径列表（含 __init__.py 与 v1 路由）。
    """
    return sorted(API_DIR.rglob("*.py"))


def _production_python_files() -> list[Path]:
    """列出 backend 下非测试的生产 Python 文件（含 infra、script 与根模块），按路径排序。

    输入：无，使用模块级 BACKEND_DIR。
    输出：list[Path]，排除相对路径中任一层为 tests 的 .py 文件。
    """
    files: list[Path] = []
    for path in BACKEND_DIR.rglob("*.py"):
        parts = path.relative_to(BACKEND_DIR).parts
        if "tests" in parts or "__pycache__" in parts:
            continue
        files.append(path)
    return sorted(files)


def _parse(path: Path) -> ast.Module:
    """读取并解析 Python 文件为 AST，供静态导入与调用检查使用。

    输入：path（Path），Python 源文件路径。
    输出：ast.Module，文件语法树。
    """
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def _imported_modules(tree: ast.Module) -> set[str]:
    """收集语法树中所有 import/from-import 的模块名（不展开 imported 名称）。

    输入：tree（ast.Module），已解析的模块语法树。
    输出：set[str]，模块全名集合，例如 "backend.infra.database"、"sqlalchemy.orm"。
    """
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            modules.add(node.module)
    return modules


def _models_imports(tree: ast.Module) -> list[str]:
    """收集语法树中所有以任意形式导入 backend.infra.models 的记录（含 from backend.infra import models）。

    输入：tree（ast.Module），已解析的模块语法树。
    输出：list[str]，每项为 import 语句的简短描述；无导入时为空列表。
    """
    found: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "backend.infra.models" or alias.name.startswith("backend.infra.models."):
                    found.append(f"import {alias.name}")
        elif isinstance(node, ast.ImportFrom):
            if node.module and (
                node.module == "backend.infra.models" or node.module.startswith("backend.infra.models.")
            ):
                names = ", ".join(alias.name for alias in node.names)
                found.append(f"from {node.module} import {names}")
            elif node.module == "backend.infra" and any(
                alias.name == "models" for alias in node.names
            ):
                found.append("from backend.infra import models")
    return found


def _top_level_function_names(tree: ast.Module) -> set[str]:
    """返回模块顶层定义的函数名，用于确认关键依赖/规则函数定义在预期位置。

    输入：tree（ast.Module），已解析的模块语法树。
    输出：set[str]，顶层同步/异步函数名集合（不含类方法与嵌套函数）。
    """
    return {
        node.name
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }


def _top_level_class_names(tree: ast.Module) -> set[str]:
    """返回模块顶层定义的类名。

    输入：tree（ast.Module），已解析的模块语法树。
    输出：set[str]，顶层类名集合。
    """
    return {node.name for node in tree.body if isinstance(node, ast.ClassDef)}


def _module_level_assigned_names(tree: ast.Module) -> set[str]:
    """返回模块顶层赋值目标中的普通名称（含赋值与带注解赋值）。

    输入：tree（ast.Module），已解析的模块语法树。
    输出：set[str]，模块顶层赋值/注解赋值的普通名称集合。
    """
    names: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    names.add(target.id)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            names.add(node.target.id)
    return names


def _db_access_violations(tree: ast.Module) -> list[str]:
    """查找语法树中的直接数据库访问/会话接触模式，返回可读的违规描述列表。

    识别规则：
    - 形如 db.<会话方法> 或 session.<会话方法> 的属性访问（db.get/db.scalar/db.execute 等）；
    - 任何 .db 或 .session 属性访问（防止 API 经 service.db 接触会话）；
    - 名为 select/insert/update/delete 的函数调用（SQLAlchemy 查询构造器）；
    - 引用 DB/Session/SessionLocal/get_db 名称。

    输入：tree（ast.Module），待检查的模块语法树。
    输出：list[str]，每项形如 "db.get (line 75)"；无违规时为空列表。
    """
    violations: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute):
            if node.attr in {"db", "session"}:
                violations.append(f".{node.attr} (line {node.lineno})")
            if (
                isinstance(node.value, ast.Name)
                and node.value.id in SESSION_NAMES
                and node.attr in DB_ACCESS_METHODS
            ):
                violations.append(f"{node.value.id}.{node.attr} (line {node.lineno})")
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            if node.func.id in SQL_QUERY_CALLS:
                violations.append(f"{node.func.id}() (line {node.lineno})")
        if isinstance(node, ast.Name) and node.id in SESSION_RELATED_NAMES:
            violations.append(f"name {node.id} (line {node.lineno})")
    return violations


def _annotation_names(annotation: ast.expr | None) -> set[str]:
    """收集类型注解 AST 中出现的名称与属性名，用于发现 DB/Session 类型注解。

    输入：annotation（ast.expr | None），参数或返回值注解节点。
    输出：set[str]，注解中所有 Name.id 与 Attribute.attr；无注解时为空集合。
    """
    if annotation is None:
        return set()
    names: set[str] = set()
    for node in ast.walk(annotation):
        if isinstance(node, ast.Name):
            names.add(node.id)
        elif isinstance(node, ast.Attribute):
            names.add(node.attr)
    return names


def _api_routes() -> dict[tuple[str, str], object]:
    """收集 /api/v1 下所有已注册 API 路由的 endpoint，按 (HTTP 方法, 路径) 索引。

    兼容直接注册的 APIRoute 与 FastAPI 通过 included router 延迟展开的路由。

    输入：无，读取 backend.main.app.routes。
    输出：dict[tuple[str, str], object]，值为路由 endpoint 函数。
    """
    routes: dict[tuple[str, str], object] = {}
    for route in app.routes:
        if isinstance(route, APIRoute):
            contexts = [route]
        elif hasattr(route, "effective_route_contexts"):
            contexts = list(route.effective_route_contexts())
        else:
            continue
        for context in contexts:
            path = getattr(context, "path", None)
            methods = getattr(context, "methods", None) or set()
            endpoint = getattr(context, "endpoint", None)
            if not path or not path.startswith("/api/v1/") or endpoint is None:
                continue
            for method in methods:
                routes[(method, path)] = endpoint
    return routes


def _public_entry_uses_unit_of_work(tree: ast.Module, name: str) -> bool:
    """判断顶层异步函数体内是否以 async with create_unit_of_work() 管理工作单元。

    输入：tree（ast.Module），模块语法树；name（str），顶层函数名。
    输出：bool，函数体内存在 create_unit_of_work() 异步上下文管理器时为 True。
    """
    node = next(
        item for item in tree.body
        if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name == name
    )
    for sub in ast.walk(node):
        if not isinstance(sub, ast.AsyncWith):
            continue
        for item in sub.items:
            call = item.context_expr
            if (
                isinstance(call, ast.Call)
                and isinstance(call.func, ast.Name)
                and call.func.id == "create_unit_of_work"
            ):
                return True
    return False


def _unawaited_db_calls(tree: ast.Module) -> list[str]:
    """查找对 db/session 的异步数据库方法调用中缺少 await 的位置。

    输入：tree（ast.Module），待检查模块的语法树。
    输出：list[str]，每项形如 "db.commit (line 75)"；无遗漏时为空列表。

    只检查异步可等待方法（get/scalar/execute/commit/rollback 等）且对象名为
    db/session；db.add 等同步方法不在检查范围内。直接处于 Await 节点下的调用视为已 await。
    """
    awaited_calls = {
        id(node.value) for node in ast.walk(tree) if isinstance(node, ast.Await)
    }
    violations: list[str] = []
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
            continue
        owner = node.func.value
        if (
            isinstance(owner, ast.Name)
            and owner.id in {"db", "session"}
            and node.func.attr in AWAITABLE_DB_METHODS
            and id(node) not in awaited_calls
        ):
            violations.append(f"{owner.id}.{node.func.attr} (line {node.lineno})")
    return violations


# ---------------------------------------------------------------------------
# 静态分层断言
# ---------------------------------------------------------------------------


def test_backend_exposes_only_four_code_layers_and_removes_legacy_top_level_modules():
    """backend 顶层代码层只保留 api/service/infra/core，旧顶层目录与 composition.py 均已移除。

    输入：无，读取 backend 目录的子目录与非层入口文件的存在性。
    输出：无返回值；api、service、infra、core 四个代码层存在，main.py/script/tests 保留，
    services/domain/ports/adapters/schemas/models 与 composition.py 不存在时断言失败。
    异常：AssertionError。
    """
    layer_directories = {
        path.name for path in BACKEND_DIR.iterdir()
        if path.is_dir() and path.name not in {
            "tests", "script", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache",
        }
    }
    assert layer_directories == {"api", "service", "infra", "core"}, layer_directories
    assert (BACKEND_DIR / "main.py").is_file()
    assert (BACKEND_DIR / "script").is_dir()
    assert (BACKEND_DIR / "tests").is_dir()
    for legacy in (
        "services", "domain", "ports", "adapters", "schemas", "models", "composition.py",
    ):
        assert not (BACKEND_DIR / legacy).exists(), legacy


def test_api_layer_has_no_infra_models_imports_or_database_access():
    """backend/api 的全部生产文件不导入 adapters/infra/models，不引用数据库接线名称，也不含数据访问调用。

    输入：无，扫描 backend/api/**/*.py 的 AST。
    输出：无返回值；发现 backend.infra.adapters.*、backend.infra.* 或 backend.infra.models 导入、
    DB/Session/get_db 名称引用、
    db.get/db.scalar/db.execute/select 等模式或 .db/.session 属性访问时断言失败。
    异常：AssertionError，携带全部违规项；文件语法错误时抛出 SyntaxError。
    """
    offenders: list[str] = []
    for path in _api_production_files():
        tree = _parse(path)
        relative = path.relative_to(BACKEND_DIR).as_posix()
        infra_imports = sorted(
            module
            for module in _imported_modules(tree)
            if module == "backend.infra" or module.startswith("backend.infra.")
        )
        if infra_imports:
            offenders.append(f"{relative}: imports {infra_imports}")
        adapter_imports = sorted(
            module
            for module in _imported_modules(tree)
            if module == "backend.infra.adapters" or module.startswith("backend.infra.adapters.")
        )
        if adapter_imports:
            offenders.append(f"{relative}: imports {adapter_imports}")
        for model_import in _models_imports(tree):
            offenders.append(f"{relative}: {model_import}")
        for violation in _db_access_violations(tree):
            offenders.append(f"{relative}: {violation}")
    assert not offenders, "API 层出现 adapters/infra/models 依赖、会话接线或直接数据库访问:\n" + "\n".join(
        offenders
    )


def test_api_layer_sqlalchemy_import_is_limited_to_error_handler_exception_type():
    """API 生产文件不得导入 sqlalchemy；仅既有 error_handlers.py 可导入 DBAPIError 异常类。

    输入：无，扫描 backend/api/**/*.py 的 import 节点。
    输出：无返回值；除 allowlist 中 error_handlers.py 的
    `from sqlalchemy.exc import DBAPIError` 外，任何 sqlalchemy 模块或符号导入都会断言失败。
    异常：AssertionError，携带全部违规项；文件语法错误时抛出 SyntaxError。
    """
    offenders: list[str] = []
    for path in _api_production_files():
        tree = _parse(path)
        relative = path.relative_to(API_DIR).as_posix()
        allowed_modules = API_SQLALCHEMY_IMPORT_ALLOWLIST.get(relative, set())
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "sqlalchemy" or alias.name.startswith("sqlalchemy."):
                        if alias.name not in allowed_modules:
                            offenders.append(
                                f"{relative}: import {alias.name} (line {node.lineno})"
                            )
            elif (
                isinstance(node, ast.ImportFrom)
                and node.module
                and (node.module == "sqlalchemy" or node.module.startswith("sqlalchemy."))
            ):
                names = {alias.name for alias in node.names}
                if node.module not in allowed_modules or names != ALLOWED_DBAPIERROR_NAMES:
                    offenders.append(
                        f"{relative}: from {node.module} import {sorted(names)} "
                        f"(line {node.lineno})"
                    )
    assert not offenders, "API 层出现未许可的 sqlalchemy 导入:\n" + "\n".join(offenders)


def test_api_route_handlers_do_not_accept_database_session_parameters():
    """API 生产文件中所有函数（含路由处理器与绑定函数）都不接收 db/session 参数或 DB/Session 注解。

    输入：无，遍历 backend/api/**/*.py 的全部函数定义（位置参数、仅位置参数、关键字参数）。
    输出：无返回值；参数名为 db/session/db_session，或注解中出现 DB/Session/SessionLocal 名称时
    断言失败并列出文件、函数与参数。
    异常：AssertionError，携带全部违规项；文件语法错误时抛出 SyntaxError。
    """
    offenders: list[str] = []
    for path in _api_production_files():
        tree = _parse(path)
        relative = path.relative_to(BACKEND_DIR).as_posix()
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                arguments = [
                    *node.args.posonlyargs,
                    *node.args.args,
                    *node.args.kwonlyargs,
                ]
                for argument in arguments:
                    if argument.arg in {"db", "session", "db_session"}:
                        offenders.append(f"{relative}:{node.name} 参数名 {argument.arg}")
                    forbidden_annotations = _annotation_names(argument.annotation) & {
                        "DB", "Session", "SessionLocal",
                    }
                    if forbidden_annotations:
                        offenders.append(
                            f"{relative}:{node.name} 参数 {argument.arg} 注解含 "
                            f"{sorted(forbidden_annotations)}"
                        )
    assert not offenders, "API 函数仍接收数据库会话:\n" + "\n".join(offenders)


def test_every_route_uses_one_request_dto_and_current_user():
    """全部 18 个业务路由只接收统一 Request DTO 与显式 Depends(get_current_user) 注入的 user。

    输入：无，遍历 backend.main.app.routes 中 /api/v1 的 APIRoute 及其 endpoint 签名。
    输出：无返回值；路由集合与 EXPECTED_ROUTE_ARGS 不一致、参数名超出 request/user、
    user 不是通过 Depends(get_current_user) 注入、request 不是 Request DTO（直接 Pydantic 模型或 Depends 绑定）
    时断言失败。
    异常：AssertionError。
    """
    routes = _api_routes()
    assert set(routes) == set(EXPECTED_ROUTE_ARGS), sorted(set(routes) ^ set(EXPECTED_ROUTE_ARGS))

    for (method, path), endpoint in sorted(routes.items()):
        params = inspect.signature(endpoint).parameters
        assert set(params) == EXPECTED_ROUTE_ARGS[(method, path)], (method, path, params)

        if "user" in params:
            assert params["user"].annotation is identity.AuthenticatedUser, (method, path)
            assert isinstance(params["user"].default, DependsMetadata), (method, path)
            assert params["user"].default.dependency is api_deps.get_current_user, (method, path)
        if "request" in params:
            annotation = params["request"].annotation
            if get_origin(annotation) is Annotated:
                dto = get_args(annotation)[0]
                depends_metadata = [
                    item for item in get_args(annotation)[1:]
                    if isinstance(item, DependsMetadata)
                ]
                query_metadata = [
                    item for item in get_args(annotation)[1:]
                    if isinstance(item, QueryMetadata)
                ]
                if depends_metadata:
                    assert len(depends_metadata) == 1, (method, path)
                    dependency = depends_metadata[0].dependency
                    assert dependency.__module__ == "backend.api.requests", (method, path)
                else:
                    # 纯 query 接口直接以 Annotated[DTO, Query()] 扁平绑定。
                    assert len(query_metadata) == 1, (method, path)
            else:
                dto = annotation
            assert inspect.isclass(dto) and issubclass(dto, BaseModel), (method, path, dto)

    # 公开接口只有 request，无输入接口只有 user。
    assert set(_api_routes()[("POST", "/api/v1/auth/login")].__annotations__) == {
        "request"
    }
    assert set(_api_routes()[("POST", "/api/v1/auth/register")].__annotations__) == {
        "request"
    }
    assert set(_api_routes()[("GET", "/api/v1/auth/me")].__annotations__) == {"user"}
    assert set(
        _api_routes()[("POST", "/api/v1/auth/leave-tenant")].__annotations__
    ) == {"user"}


def test_api_deps_only_exposes_single_jwt_dependency():
    """api/deps.py 只定义 get_current_user 函数，不定义别名，并委托 service.identity.authenticate。

    输入：无，解析 backend/api/deps.py 的 AST 并读取运行时模块属性。
    输出：无返回值；不导出 CurrentUser/Current/Platform/Admin/DB/AuthDep/ManagementDep 等
    任何别名，不导入 infra/models/sqlalchemy，get_current_user 通过 Depends 注入。
    异常：AssertionError。
    """
    tree = _parse(API_DIR / "deps.py")
    assert _top_level_function_names(tree) == {"get_current_user"}
    assert _module_level_assigned_names(tree) == set()
    modules = _imported_modules(tree)
    assert "backend.service.identity" in modules
    forbidden = sorted(
        module
        for module in modules
        if module in {"sqlalchemy", "backend.infra", "backend.infra.models"}
        or module.startswith(("sqlalchemy.", "backend.infra.", "backend.infra.models."))
    )
    assert not forbidden, forbidden
    assert not _db_access_violations(tree)

    for name in ("CurrentUser", "Current", "Platform", "Admin", "DB", "AuthDep", "ManagementDep"):
        assert not hasattr(api_deps, name), name
    signature = inspect.signature(api_deps.get_current_user)
    credentials = signature.parameters["credentials"]
    assert isinstance(credentials.default, DependsMetadata)
    assert credentials.default.dependency is not None


def test_jwt_issuance_parsing_and_authentication_are_layered():
    """JWT 纯函数只在 core.security；auth 调用签发，identity 按 token 经端口查账号校验，API 只有 deps 委托认证。

    输入：无，解析 core.security、service.auth、service.identity 与全部 api 生产文件的导入。
    输出：无返回值；auth/identity 导入 core.security，identity 经 backend.service.runtime 取得
    端口实现（不导入 infra.database）；API 不导入 jwt，除 api/schemas/common.py 只导入
    normalize_email 外不导入 core.security；只有 api/deps.py 可导入 service.identity 的认证函数，
    路由文件仅允许导入 AuthenticatedUser 类型用于参数注解。
    异常：AssertionError。
    """
    security_tree = _parse(BACKEND_DIR / "core" / "security.py")
    assert {"create_access_token", "decode_access_token"} <= _top_level_function_names(
        security_tree
    )
    assert "sqlalchemy" not in _imported_modules(security_tree)

    auth_modules = _imported_modules(_parse(BACKEND_DIR / "service" / "auth.py"))
    assert "backend.core.security" in auth_modules
    assert "backend.service.runtime" in auth_modules
    assert "backend.infra.database" not in auth_modules

    identity_tree = _parse(BACKEND_DIR / "service" / "identity.py")
    identity_modules = _imported_modules(identity_tree)
    assert "backend.core.security" in identity_modules
    assert "backend.service.runtime" in identity_modules
    assert "authenticate" in _top_level_function_names(identity_tree)
    assert "current_user" not in _top_level_function_names(identity_tree)

    for path in _api_production_files():
        relative = path.relative_to(BACKEND_DIR).as_posix()
        tree = _parse(path)
        modules = _imported_modules(tree)
        assert not any(module == "jwt" or module.startswith("jwt.") for module in modules), relative
        assert "jwt" not in modules, relative
        if relative == "api/schemas/common.py":
            security_names = {
                alias.name
                for node in ast.walk(tree)
                if isinstance(node, ast.ImportFrom)
                and node.module == "backend.core.security"
                for alias in node.names
            }
            assert security_names == {"normalize_email"}, (relative, security_names)
        else:
            assert "backend.core.security" not in modules, relative
        if relative == "api/deps.py":
            continue
        if relative in {"api/v1/auth.py", "api/v1/management.py"}:
            identity_names = {
                alias.name
                for node in ast.walk(tree)
                if isinstance(node, ast.ImportFrom)
                and node.module == "backend.service.identity"
                for alias in node.names
            }
            assert identity_names == {"AuthenticatedUser"}, (relative, identity_names)
        else:
            assert "backend.service.identity" not in modules, relative


@pytest.mark.parametrize(
    "relative",
    ["service/auth.py", "service/management.py"],
)
def test_services_do_not_import_api_or_data_layers_and_use_unit_of_work(relative):
    """auth/management 服务不导入 API、数据层或 schemas，并统一经 runtime 取工作单元。

    输入：relative 参数化为 service/auth.py、service/management.py。
    输出：无返回值；出现 backend.api.*、fastapi.*、backend.service.dependencies、
    sqlalchemy.*、backend.infra.models、backend.infra.*、backend.infra.adapters.*、backend.api.schemas.*
    导入，或缺少 backend.service.runtime 时断言失败。
    异常：AssertionError。
    """
    modules = _imported_modules(_parse(BACKEND_DIR / relative))
    forbidden_prefixes = (
        "backend.api", "fastapi", "backend.service.dependencies", "sqlalchemy",
        "backend.infra.models", "backend.infra", "backend.infra.adapters", "backend.api.schemas",
    )
    forbidden = sorted(
        module
        for module in modules
        if any(
            module == prefix or module.startswith(prefix + ".")
            for prefix in forbidden_prefixes
        )
    )
    assert not forbidden, f"{relative} 不应导入: {forbidden}"
    assert "backend.service.runtime" in modules, relative


@pytest.mark.parametrize(
    "relative",
    ["service/auth.py", "service/management.py"],
)
def test_auth_and_management_services_do_not_use_sqlalchemy_or_orm_symbols(relative):
    """auth/management 服务源码中不出现 SQLAlchemy/ORM/会话作用域符号。

    输入：relative 参数化为 service/auth.py、service/management.py。
    输出：无返回值；AST 中的名称、属性名或导入别名出现
    select/update/pg_insert/IntegrityError/AsyncSession/selectinload/async_session_scope
    或后端 models/infra/adapters/schemas 名称时断言失败。
    异常：AssertionError。
    """
    tree = _parse(BACKEND_DIR / relative)
    forbidden_names = {
        "select", "update", "pg_insert", "IntegrityError", "AsyncSession",
        "selectinload", "async_session_scope", "sqlalchemy", "models", "infra",
        "adapters", "schemas",
    }
    used: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            used.add(node.id)
        elif isinstance(node, ast.Attribute):
            used.add(node.attr)
        elif isinstance(node, ast.Import):
            used.update(alias.name.split(".")[-1] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            used.update(alias.name for alias in node.names)
    assert not (used & forbidden_names), (relative, sorted(used & forbidden_names))


def test_identity_service_depends_only_on_ports_domain_and_runtime():
    """identity 服务不导入 sqlalchemy、ORM 模型、infra 或适配器，只经端口与领域对象查账号。

    输入：无，解析 service/identity.py 的导入并读取 AuthenticatedUser。
    输出：无返回值；发现 sqlalchemy/backend.infra.models/backend.infra.adapters/backend.infra/fastapi/
    backend.api 导入，或 AuthenticatedUser 不是领域 User 时断言失败。
    异常：AssertionError。
    """
    tree = _parse(BACKEND_DIR / "service" / "identity.py")
    modules = _imported_modules(tree)
    forbidden_prefixes = (
        "sqlalchemy", "backend.infra.models", "backend.infra.adapters", "backend.infra",
        "fastapi", "backend.api",
    )
    forbidden = sorted(
        module
        for module in modules
        if any(
            module == prefix or module.startswith(prefix + ".")
            for prefix in forbidden_prefixes
        )
    )
    assert not forbidden, forbidden
    assert "backend.service.runtime" in modules
    assert "backend.core.security" in modules
    assert identity.AuthenticatedUser is DomainUser


def test_ports_are_framework_free_and_adapters_use_sqlalchemy():
    """service.ports 只依赖 typing 与 domain；infra.adapters 使用 SQLAlchemy 且不反向导入外层业务模块。

    输入：无，扫描 backend/service/ports、backend/infra/adapters 下全部 .py 文件的导入。
    输出：无返回值；ports 出现 sqlalchemy/fastapi/backend.infra/api 或 service 业务模块导入，
    adapters 出现 backend.api 或 service 业务模块（ports/domain 除外）导入，或 adapters 未使用
    SQLAlchemy 与 infra.database 时断言失败。
    异常：AssertionError。
    """
    port_files = sorted((BACKEND_DIR / "service" / "ports").rglob("*.py"))
    adapter_files = sorted((BACKEND_DIR / "infra" / "adapters").rglob("*.py"))
    assert port_files and adapter_files

    service_business_modules = (
        "backend.service.auth", "backend.service.management", "backend.service.identity",
        "backend.service.commands", "backend.service.results", "backend.service.runtime",
    )
    port_forbidden = (
        "sqlalchemy", "fastapi", "backend.infra", "backend.api", *service_business_modules,
    )
    for path in port_files:
        modules = _imported_modules(_parse(path))
        bad = sorted(
            module
            for module in modules
            if any(
                module == prefix or module.startswith(prefix + ".")
                for prefix in port_forbidden
            )
        )
        assert not bad, (path, bad)

    adapter_modules: set[str] = set()
    for path in adapter_files:
        modules = _imported_modules(_parse(path))
        bad = sorted(
            module
            for module in modules
            if module == "backend.api" or module.startswith("backend.api.")
            or any(
                module == prefix or module.startswith(prefix + ".")
                for prefix in service_business_modules
            )
            or (
                module == "backend.service" or module.startswith("backend.service.")
            ) and not (
                module == "backend.service.ports" or module.startswith("backend.service.ports.")
                or module == "backend.service.domain" or module.startswith("backend.service.domain.")
            )
        )
        assert not bad, (path, bad)
        adapter_modules |= modules
    assert any(
        module == "sqlalchemy" or module.startswith("sqlalchemy.")
        for module in adapter_modules
    )
    assert "backend.infra.database" in adapter_modules


class _FakeUserRepository:
    """内存用户仓储：按编号返回预置领域账号，不接触数据库或 SQLAlchemy。"""

    def __init__(self, users):
        self._users = users

    async def get_with_tenant(self, user_id):
        """按编号返回预置账号。输入：user_id（UUID）。输出：DomainUser | None。"""
        return self._users.get(user_id)


class _FakeUnitOfWork:
    """内存工作单元：暴露 _FakeUserRepository 并记录进入/退出次数。"""

    def __init__(self, users):
        self.users = _FakeUserRepository(users)
        self.entered = 0
        self.exited = 0

    async def __aenter__(self):
        """进入工作单元。输入：无。输出：self。"""
        self.entered += 1
        return self

    async def __aexit__(self, exc_type, exc, tb):
        """退出工作单元并记录。输入：异常信息。输出：None。"""
        self.exited += 1

    async def commit(self):
        """内存实现无需提交。输入：无。输出：None。"""

    async def rollback(self):
        """内存实现无需回滚。输入：无。输出：None。"""


def _domain_account(
    role: str = "TENANT_USER", *, status: str = "ACTIVE", token_version: int = 3,
    tenant_id=None, tenant=None,
) -> DomainUser:
    """构造仅供认证规则使用的领域账号，不依赖数据库。

    输入：role、status、token_version、tenant_id、tenant（账号字段）。
    输出：DomainUser，其余字段为固定测试值。
    """
    return DomainUser(
        id=uuid.uuid4(),
        email="fake@test.com",
        display_name="Fake",
        role=role,
        status=status,
        tenant_id=tenant_id,
        tenant=tenant,
        token_version=token_version,
        last_login_at=None,
        created_at=datetime.now(timezone.utc),
    )


@pytest.mark.anyio
async def test_authenticate_with_fake_unit_of_work_needs_no_database(monkeypatch):
    """用假 UnitOfWork/UserRepository 替换运行时工厂，验证认证业务不依赖 SQLAlchemy。

    输入：monkeypatch 夹具；设置测试 JWT 密钥以签发真实令牌，并用内存仓储提供领域账号。
    输出：无返回值；有效令牌返回同一领域账号及其租户摘要，工作单元恰好进入/退出一次；
    未知账号与旧令牌版本均抛出 AuthenticationException（401），全程不访问数据库。
    异常：AssertionError。
    """
    tenant = DomainTenant(id=uuid.uuid4(), name="Fake Tenant", status="ACTIVE")
    account = _domain_account(
        "TENANT_USER", token_version=3, tenant_id=tenant.id, tenant=tenant
    )
    uow = _FakeUnitOfWork({account.id: account})
    monkeypatch.setattr(identity, "create_unit_of_work", lambda: uow)
    monkeypatch.setenv("JWT_SECRET_KEY", "test-only-slice-secret-" + "x" * 40)
    get_settings.cache_clear()
    try:
        token = create_access_token(account.id, account.token_version)
        result = await identity.authenticate(token)
        assert result is account
        assert result.tenant is tenant
        assert (uow.entered, uow.exited) == (1, 1)

        with pytest.raises(AuthenticationException):
            await identity.authenticate(create_access_token(uuid.uuid4(), 3))
        with pytest.raises(AuthenticationException):
            await identity.authenticate(create_access_token(account.id, 2))
    finally:
        get_settings.cache_clear()


def test_domain_user_validates_as_user_public_without_orm():
    """领域账号可直接通过 UserPublic 校验用于 /auth/me 响应，且不暴露内部字段。

    输入：无；构造含租户摘要的领域账号。
    输出：无返回值；UserPublic 字段与领域账号一致，tenant 摘要完整，token_version 不在响应中。
    异常：AssertionError。
    """
    tenant = DomainTenant(id=uuid.uuid4(), name="Fake Tenant", status="ACTIVE")
    account = _domain_account(
        "TENANT_ADMIN", token_version=3, tenant_id=tenant.id, tenant=tenant
    )
    public = UserPublic.model_validate(account)
    assert public.id == account.id
    assert public.email == account.email
    assert public.tenant is not None
    assert public.tenant.id == tenant.id
    assert public.tenant.name == tenant.name
    assert public.tenant.status == tenant.status
    assert not hasattr(public, "token_version")


def test_service_dependency_facade_module_and_db_aliases_are_removed():
    """service/dependencies.py、门面类、provider 与 DB 别名已从生产代码移除，认证 provider 只在 api/deps.py。

    输入：无，扫描 backend 下全部非测试生产文件的 AST 与文件系统。
    输出：无返回值；service/dependencies.py 不存在；任何生产文件不定义 DB 别名、get_db、
    AuthService/ManagementService 或 get_auth_service/get_management_service；get_current_user
    只出现在 api/deps.py。
    异常：AssertionError。
    """
    assert not SERVICE_DEPENDENCIES.exists()
    for path in _production_python_files():
        tree = _parse(path)
        relative = path.relative_to(BACKEND_DIR).as_posix()
        assert "DB" not in _module_level_assigned_names(tree), relative
        functions = _top_level_function_names(tree)
        assert "get_db" not in functions, relative
        assert "get_auth_service" not in functions, relative
        assert "get_management_service" not in functions, relative
        assert "require_platform_admin" not in functions, relative
        if "get_current_user" in functions:
            assert relative == "api/deps.py", relative
        classes = _top_level_class_names(tree)
        assert "AuthService" not in classes, relative
        assert "ManagementService" not in classes, relative


@pytest.mark.parametrize(
    ("module", "names"),
    [
        (auth_service, AUTH_PUBLIC_FUNCTIONS),
        (management_service, MANAGEMENT_PUBLIC_FUNCTIONS),
    ],
)
def test_service_public_entries_own_unit_of_work_and_helpers_take_uow(module, names):
    """service 公共入口为异步函数、不接收 db/uow，并以 async with create_unit_of_work() 自管事务。

    输入：module（service.auth 或 service.management）；names（该模块公共入口名列表）。
    输出：无返回值；公共入口是协程函数、参数不含 db/uow 且函数体使用 create_unit_of_work()，
    对应 _name helper 也是协程函数且首参为 uow，缺失时断言失败。
    异常：AssertionError。
    """
    tree = _parse(Path(inspect.getsourcefile(module)))
    for name in names:
        public = getattr(module, name)
        assert inspect.iscoroutinefunction(public), name
        parameters = list(inspect.signature(public).parameters)
        assert "db" not in parameters and "uow" not in parameters, name
        assert parameters and parameters[0] in {"request", "actor"}, (name, parameters)
        assert _public_entry_uses_unit_of_work(tree, name), name

        helper = getattr(module, f"_{name}")
        assert inspect.iscoroutinefunction(helper), name
        assert list(inspect.signature(helper).parameters)[0] == "uow", name


@pytest.mark.parametrize(
    "relative",
    ["service/auth.py", "service/identity.py", "service/management.py"],
)
def test_services_await_every_async_database_call(relative):
    """service 层中对 db 的异步数据库调用全部带 await，没有遗漏同步写法。

    输入：relative 参数化为 service/auth.py、service/identity.py、service/management.py。
    输出：无返回值；发现 db.get/scalar/execute/commit/rollback/flush/refresh 等调用不在
    Await 节点下时断言失败并列出位置。
    异常：AssertionError。
    """
    violations = _unawaited_db_calls(_parse(BACKEND_DIR / relative))
    assert not violations, f"{relative} 存在未 await 的数据库调用: {violations}"


def test_infra_database_exposes_only_async_objects():
    """infra/database.py 只定义异步引擎、异步会话工厂与异步会话入口，不保留同步对象。

    输入：无，解析 backend/infra/database.py 的 AST 并读取运行时模块属性。
    输出：无返回值；断言顶层仅有 get_async_engine/get_async_sessionmaker/async_session_scope/
    dispose_async_engine，导入仅来自 sqlalchemy.ext.asyncio，且不存在 create_engine、Session、
    sessionmaker、SessionLocal、get_engine、session_scope 等同步名称。
    异常：AssertionError。
    """
    tree = _parse(BACKEND_DIR / "infra" / "database.py")
    assert _top_level_function_names(tree) == {
        "get_async_engine", "get_async_sessionmaker", "async_session_scope",
        "dispose_async_engine",
    }
    assert _imported_modules(tree) == {
        "contextlib", "functools", "sqlalchemy.ext.asyncio", "backend.core.config",
    }
    imported_names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            imported_names.update(alias.name for alias in node.names)
    sync_names = {
        "create_engine", "Session", "sessionmaker", "SessionLocal", "get_engine",
        "session_scope", "contextmanager",
    }
    assert not (imported_names & sync_names), sorted(imported_names & sync_names)
    assert not any(
        name in _top_level_function_names(tree)
        for name in ("get_engine", "SessionLocal", "session_scope")
    )


# ---------------------------------------------------------------------------
# 数据库会话入口与测试注入
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_async_session_scope_uses_injected_test_database_and_rolls_back_on_error(env):
    """async_session_scope 经集中替换的会话工厂取得临时库 AsyncSession，异常退出时丢弃未提交变更。

    输入：env 夹具（已把 infra.database 的引擎/会话工厂替换为指向临时库的异步实例）。
    输出：无返回值；断言上下文内会话的同步引擎是 env.engine.sync_engine，且抛出异常前
    flush 的账号在退出后不存在、app.dependency_overrides 为空（不经 FastAPI 注入数据库）。
    异常：AssertionError。
    """
    assert app.dependency_overrides == {}
    async with database_module.async_session_scope() as db:
        assert db.get_bind() is env.engine.sync_engine

    email = "session.scope.rollback@test.com"
    with pytest.raises(RuntimeError):
        async with database_module.async_session_scope() as db:
            db.add(
                User(
                    email=email,
                    display_name="Rollback",
                    role="USER",
                    password_hash="not-used",
                )
            )
            await db.flush()
            raise RuntimeError("boom")

    async with database_module.async_session_scope() as db:
        assert await db.scalar(select(User).where(User.email == email)) is None


# ---------------------------------------------------------------------------
# identity 规则单元测试
# ---------------------------------------------------------------------------

_ACTIVE_TENANT = SimpleNamespace(id=uuid.uuid4(), status="ACTIVE")
_DISABLED_TENANT = SimpleNamespace(id=uuid.uuid4(), status="DISABLED")


def _account(role: str, *, status: str = "ACTIVE", token_version: int = 1,
             tenant_id=None, tenant=None) -> SimpleNamespace:
    """构造仅含认证/权限规则所需字段的账号替身，避免单元测试依赖数据库。

    输入：role（str，角色）；status（str，账号状态，默认 ACTIVE）；token_version（int，
    令牌版本，默认 1）；tenant_id（UUID | None，租户归属）；tenant（Tenant | None，已加载租户）。
    输出：SimpleNamespace，带 role/status/token_version/tenant_id/tenant 属性的账号对象。
    """
    return SimpleNamespace(
        role=role,
        status=status,
        token_version=token_version,
        tenant_id=tenant_id,
        tenant=tenant,
    )


@pytest.mark.parametrize(
    ("user", "version"),
    [
        pytest.param(None, 1, id="missing-account"),
        pytest.param(_account("USER", status="DISABLED"), 1, id="disabled-account"),
        pytest.param(_account("USER", token_version=2), 1, id="version-mismatch"),
        pytest.param(_account("PLATFORM_ADMIN", tenant_id=uuid.uuid4()), 1, id="platform-with-tenant"),
        pytest.param(_account("USER", tenant_id=uuid.uuid4()), 1, id="user-with-tenant"),
        pytest.param(
            _account("TENANT_ADMIN", tenant_id=_ACTIVE_TENANT.id, tenant=None), 1,
            id="tenant-admin-without-loaded-tenant",
        ),
        pytest.param(
            _account("TENANT_USER", tenant_id=_ACTIVE_TENANT.id, tenant=None), 1,
            id="tenant-user-without-loaded-tenant",
        ),
        pytest.param(
            _account("MEMBER", tenant_id=_ACTIVE_TENANT.id, tenant=_ACTIVE_TENANT), 1,
            id="unknown-role",
        ),
    ],
)
def test_check_active_rejects_invalid_accounts_with_authentication_exception(user, version):
    """账号缺失、停用、令牌版本不符或角色/租户归属非法时，check_active 统一抛 401 认证异常。

    输入：user（账号替身或 None）与 version（int，令牌版本），参数化覆盖 8 种拒绝条件。
    输出：无返回值；断言抛出 AuthenticationException，status_code=401 且
    code=AUTHENTICATION_FAILED。
    异常：未抛出认证异常或异常字段不符时抛出 AssertionError。
    """
    with pytest.raises(AuthenticationException) as excinfo:
        identity.check_active(user, version)
    assert excinfo.value.status_code == 401
    assert excinfo.value.code == "AUTHENTICATION_FAILED"


@pytest.mark.parametrize(
    "user",
    [
        pytest.param(_account("PLATFORM_ADMIN", token_version=3), id="platform-admin"),
        pytest.param(_account("USER", token_version=3), id="plain-user"),
        pytest.param(
            _account("TENANT_ADMIN", token_version=3, tenant_id=_ACTIVE_TENANT.id,
                     tenant=_ACTIVE_TENANT),
            id="tenant-admin",
        ),
        pytest.param(
            _account("TENANT_USER", token_version=3, tenant_id=_ACTIVE_TENANT.id,
                     tenant=_ACTIVE_TENANT),
            id="tenant-user",
        ),
    ],
)
def test_check_active_returns_same_user_for_valid_role_tenant_combinations(user):
    """四种合法角色/租户归属组合在状态 ACTIVE 且版本相符时原样返回同一账号对象。

    输入：user（账号替身，token_version=3），参数化覆盖四种合法角色。
    输出：无返回值；断言 check_active(user, 3) 是 user 本身。
    异常：抛出异常或返回不同对象时抛出 AssertionError。
    """
    assert identity.check_active(user, 3) is user


def test_check_active_does_not_check_tenant_status():
    """check_active 不检查租户启停状态；停用租户成员仍可通过个人认证。

    输入：无；构造所属租户 DISABLED 的 TENANT_USER 账号替身。
    输出：无返回值；断言 check_active 原样返回该账号，证明个人接口语义未改变。
    异常：抛出异常或返回不同对象时抛出 AssertionError。
    """
    user = _account(
        "TENANT_USER", token_version=4, tenant_id=_DISABLED_TENANT.id, tenant=_DISABLED_TENANT
    )
    assert identity.check_active(user, 4) is user


@pytest.mark.anyio
async def test_authenticate_rejects_missing_and_malformed_tokens(env):
    """identity.authenticate 对缺失/空/无法解码的令牌统一抛出 401 认证异常。

    输入：env（fixture，已集中注入临时库）；依次传入 None、空串与两个格式非法的令牌字符串。
    输出：无返回值；每次均断言 AuthenticationException，status_code=401、
    code=AUTHENTICATION_FAILED。
    异常：未抛出认证异常或字段不符时抛出 AssertionError。
    """
    for token in (None, "", "not-a-jwt", "a.b.c"):
        with pytest.raises(AuthenticationException) as excinfo:
            await identity.authenticate(token)
        assert excinfo.value.status_code == 401
        assert excinfo.value.code == "AUTHENTICATION_FAILED"


@pytest.mark.anyio
async def test_authenticate_rejects_token_with_wrong_signature(env):
    """identity.authenticate 自行校验 JWT 签名：错误密钥签发的令牌被转换为 401 认证异常。

    输入：env（fixture，已注入临时库）；用错误密钥签发含合法 sub/ver/iat/exp 的 HS256 令牌。
    输出：无返回值；断言 authenticate 抛出 AuthenticationException 401。
    异常：未抛出认证异常时抛出 AssertionError。
    """
    now = int(time.time())
    token = jwt.encode(
        {"sub": str(uuid.uuid4()), "ver": 1, "iat": now, "exp": now + 3600},
        "not-the-configured-secret-" + "x" * 40,
        algorithm="HS256",
    )
    with pytest.raises(AuthenticationException) as excinfo:
        await identity.authenticate(token)
    assert excinfo.value.status_code == 401
    assert excinfo.value.code == "AUTHENTICATION_FAILED"


@pytest.mark.anyio
async def test_authenticate_returns_valid_account_and_rejects_unknown_or_stale_account(env):
    """identity.authenticate 成功返回令牌对应账号；未知账号、旧版本令牌与停用账号均返回 401。

    输入：env（fixture）；以预置平台管理员为对象，用 create_access_token 构造有效令牌、
    随机 UUID 的未知账号令牌、错误版本令牌，并在直接修改账号状态为 DISABLED 后复用有效令牌。
    输出：无返回值；有效令牌返回同 id/邮箱的账号且 tenant 为 None（会话关闭后可访问）；
    其余三种情况均断言 AuthenticationException 401，证明 JWT 解码、查库与 check_active 都在 service 内。
    异常：未抛出认证异常或字段不符时抛出 AssertionError。
    """
    async with env.session_factory() as db:
        root = await db.scalar(select(User).where(User.email == ROOT_EMAIL))
        assert root is not None
        root_id = root.id
        token = create_access_token(root.id, root.token_version)

    account = await identity.authenticate(token)
    assert account.id == root_id
    assert account.email == ROOT_EMAIL
    assert account.tenant is None

    unknown_account_token = create_access_token(uuid.uuid4(), 1)
    with pytest.raises(AuthenticationException):
        await identity.authenticate(unknown_account_token)

    stale_token = create_access_token(root_id, 2)
    with pytest.raises(AuthenticationException):
        await identity.authenticate(stale_token)

    async with env.session_factory() as db:
        stored = await db.get(User, root_id)
        stored.status = "DISABLED"
        await db.commit()
    with pytest.raises(AuthenticationException):
        await identity.authenticate(token)


@pytest.mark.anyio
async def test_authenticate_loads_tenant_relationship_before_session_closes(client, root):
    """identity.authenticate 返回的租户账号在会话关闭后仍可读取 tenant，响应序列化不失败。

    输入：client 与 root 夹具；创建租户与租户成员会话。
    输出：无返回值；断言 authenticate 返回的账号 role 为 TENANT_USER，且 tenant.id 与租户一致。
    异常：关系未加载（DetachedInstanceError）或断言不符时失败。
    """
    tenant = create_tenant(client, root["headers"], "Identity Tenant")
    member = tenant_user(client, tenant, "identity.member@test.com", "Identity Member")

    account = await identity.authenticate(member["token"])
    assert account.role == "TENANT_USER"
    assert account.tenant is not None
    assert str(account.tenant.id) == tenant["id"]


def test_ensure_platform_admin_accepts_only_platform_admin():
    """ensure_platform_admin 对平台管理员原样放行，对其他三种角色抛 403 FORBIDDEN。

    输入：无；平台管理员、普通用户、启用租户下的租户管理员/租户用户账号替身。
    输出：无返回值；平台管理员返回同一对象；其余角色断言 ForbiddenException，
    status_code=403、code=FORBIDDEN、message=“需要平台管理员权限”。
    异常：行为不符时抛出 AssertionError。
    """
    platform_admin = _account("PLATFORM_ADMIN")
    assert identity.ensure_platform_admin(platform_admin) is platform_admin

    tenant_member = _account(
        "TENANT_USER", tenant_id=_ACTIVE_TENANT.id, tenant=_ACTIVE_TENANT
    )
    tenant_manager = _account(
        "TENANT_ADMIN", tenant_id=_ACTIVE_TENANT.id, tenant=_ACTIVE_TENANT
    )
    for actor in (_account("USER"), tenant_manager, tenant_member):
        with pytest.raises(ForbiddenException) as excinfo:
            identity.ensure_platform_admin(actor)
        assert excinfo.value.status_code == 403
        assert excinfo.value.code == "FORBIDDEN"
        assert excinfo.value.message == "需要平台管理员权限"


# ---------------------------------------------------------------------------
# 通过 service / API 验证行为等价与权限下沉
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_management_list_services_enforce_platform_admin_without_api_dependency(client, env):
    """平台列表服务自身强制 PLATFORM_ADMIN：普通用户直接调用服务也返回 403，平台管理员可查询。

    输入：client 与 env 夹具；注册普通用户后用 identity.authenticate 取得其账号，直接调用
    service.management.list_tenants/list_users；再用 root 账号调用同一服务。
    输出：无返回值；普通用户两次均断言 ForbiddenException 403 FORBIDDEN；平台管理员返回含分页字段的
    dict，证明权限已从 API 依赖下沉到 service。
    异常：AssertionError。
    """
    plain = plain_user(client, "layering.service.role@test.com", "Layering Service Role")
    plain_account = await identity.authenticate(plain["token"])
    for call in (
        lambda actor: management_service.list_tenants(TenantListCommand(), actor),
        lambda actor: management_service.list_users(PlatformUserListCommand(), actor),
    ):
        with pytest.raises(ForbiddenException) as excinfo:
            await call(plain_account)
        assert excinfo.value.status_code == 403
        assert excinfo.value.code == "FORBIDDEN"

    platform_token = login_session(client, ROOT_EMAIL, "password")["token"]
    platform_account = await identity.authenticate(platform_token)
    tenants = await management_service.list_tenants(TenantListCommand(), platform_account)
    users = await management_service.list_users(PlatformUserListCommand(), platform_account)
    assert isinstance(tenants, TenantPageResult)
    assert isinstance(users, UserPageResult)
    assert {field.name for field in dataclass_fields(tenants)} == {
        "items", "total", "page", "page_size"
    }
    assert {field.name for field in dataclass_fields(users)} == {
        "items", "total", "page", "page_size"
    }


def test_api_authentication_rejects_missing_and_invalid_bearer_tokens(client, root):
    """经 API 完整依赖链：缺少 Bearer、非法令牌、非 Bearer 方案均返回 401 AUTHENTICATION_FAILED。

    输入：client 与 root 夹具；依次不带认证头、携带 "Bearer not-a-jwt"、携带 "Basic abc"
    请求 GET /api/v1/auth/me，最后用平台管理员会话对照。
    输出：无返回值；前三者断言 401 AUTHENTICATION_FAILED 且 WWW-Authenticate=Bearer，
    对照请求返回 200。
    异常：行为不符时抛出 AssertionError。
    """
    assert_error(
        client.get("/api/v1/auth/me"), 401, "AUTHENTICATION_FAILED", www_authenticate=True
    )
    assert_error(
        client.get("/api/v1/auth/me", headers={"Authorization": "Bearer not-a-jwt"}),
        401, "AUTHENTICATION_FAILED", www_authenticate=True,
    )
    assert_error(
        client.get("/api/v1/auth/me", headers={"Authorization": "Basic abc"}),
        401, "AUTHENTICATION_FAILED", www_authenticate=True,
    )
    assert client.get("/api/v1/auth/me", headers=root["headers"]).status_code == 200


@pytest.mark.anyio
async def test_api_authentication_checks_account_state_and_token_version_through_identity(client, env):
    """经 API 验证 service 自行开库仍拒绝旧令牌版本与停用账号，且保留 WWW-Authenticate 头。

    输入：client/env 夹具；注册普通用户后直接在其会话中把 token_version 加 1 验证版本校验，
    再用递增后的版本签发新令牌并直接置 status=DISABLED 验证状态校验。
    输出：无返回值；两次 GET /api/v1/auth/me 均断言 401 AUTHENTICATION_FAILED 且
    WWW-Authenticate=Bearer。
    异常：行为不符时抛出 AssertionError。
    """
    member = plain_user(client, "layering.token@test.com", "Layering Token")
    user_id = uuid.UUID(member["user"]["id"])

    async with env.session_factory() as db:
        stored = await db.get(User, user_id)
        stored.token_version += 1
        await db.commit()
    assert_error(
        client.get("/api/v1/auth/me", headers=member["headers"]),
        401, "AUTHENTICATION_FAILED", www_authenticate=True,
    )

    async with env.session_factory() as db:
        stored = await db.get(User, user_id)
        stored.status = "DISABLED"
        await db.commit()
        fresh_token = create_access_token(stored.id, stored.token_version)
    assert_error(
        client.get("/api/v1/auth/me", headers=bearer(fresh_token)),
        401, "AUTHENTICATION_FAILED", www_authenticate=True,
    )


def test_api_platform_role_enforcement_returns_forbidden_for_non_platform_admin(client, root):
    """经 API 验证平台管理接口仅 PLATFORM_ADMIN：普通用户 403，平台管理员 200。

    输入：client 与 root 夹具；注册普通用户并以普通用户、平台管理员分别请求
    GET /api/v1/platform/tenants 与 GET /api/v1/platform/users。
    输出：无返回值；普通用户断言 403 FORBIDDEN，平台管理员返回 200。
    异常：行为不符时抛出 AssertionError。
    """
    plain = plain_user(client, "layering.role@test.com", "Layering Role")
    for path in ("/api/v1/platform/tenants", "/api/v1/platform/users"):
        assert_error(client.get(path, headers=plain["headers"]), 403, "FORBIDDEN")
        assert client.get(path, headers=root["headers"]).status_code == 200


def test_disabled_tenant_member_can_still_authenticate_and_read_own_profile(client, root):
    """停用租户的成员仍可登录并通过 JWT 认证读取本人资料（check_active 不检查租户状态）。

    输入：client 与 root 夹具；创建租户与租户用户，由平台管理员停用租户，再用成员令牌请求
    GET /api/v1/auth/me。
    输出：无返回值；断言请求返回 200 且账号角色仍为 TENANT_USER。
    异常：行为不符时抛出 AssertionError。
    """
    tenant = create_tenant(client, root["headers"], "Layering Disabled Tenant")
    member = tenant_user(client, tenant, "layering.member@test.com", "Layering Member")
    disable = client.patch(
        f"/api/v1/platform/tenants/{tenant['id']}/status",
        headers=root["headers"],
        json={"status": "DISABLED"},
    )
    assert disable.status_code == 200, disable.text

    response = client.get("/api/v1/auth/me", headers=member["headers"])
    assert response.status_code == 200, response.text
    assert response.json()["role"] == "TENANT_USER"
