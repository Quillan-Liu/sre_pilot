"""统一日志模块测试：级别配置、幂等 handler、结构化/模板调用、异常堆栈与审计日志。

输入：通过 monkeypatch 设置或清除 LOG_LEVEL，通过独立 handler 或 caplog 捕获日志记录。
输出：pytest 断言结果；每个用例结束后恢复 Settings 缓存与被修改的 logger 状态。
"""

import logging
import re
import sys
from datetime import datetime, timezone

import pytest
from pydantic import ValidationError

from backend.core import logger as core_log
from backend.core.config import get_settings
from backend.core.logger import (
    HANDLER_MARKER,
    LOG_FORMAT,
    configure_logging,
    get_audit_logger,
    get_logger,
)
from backend.service import management
from backend.service.management import audit_log

# configure_logging 会修改级别或挂接 handler 的 logger 名称；空字符串代表 root logger。
_WATCHED_LOGGER_NAMES = (
    "",
    "backend",
    "backend.audit",
    "backend.main",
    "backend.service.management",
    "sqlalchemy.engine",
    "sqlalchemy.pool",
    "httpx",
    "httpcore",
)


@pytest.fixture(autouse=True)
def _isolate_logging_and_settings(monkeypatch):
    """隔离每个用例的 LOG_LEVEL、Settings 缓存和 logger 状态，避免用例间相互污染。

    输入：
        monkeypatch（pytest.MonkeyPatch，用于清除 LOG_LEVEL 环境变量并在用例后恢复）。
    输出：yield None；用例结束后恢复受监控 logger 的 handler 列表、级别和 propagation。
    """
    monkeypatch.delenv("LOG_LEVEL", raising=False)
    saved = []
    for name in _WATCHED_LOGGER_NAMES:
        logger_obj = logging.getLogger(name)
        saved.append(
            (logger_obj, list(logger_obj.handlers), logger_obj.level, logger_obj.propagate)
        )
    get_settings.cache_clear()
    yield
    for logger_obj, handlers, level, propagate in saved:
        logger_obj.handlers[:] = handlers
        logger_obj.setLevel(level)
        logger_obj.propagate = propagate
    get_settings.cache_clear()


class _ListHandler(logging.Handler):
    """测试专用 handler：把收到的日志记录保存在内存列表中，不向终端输出。"""

    def __init__(self, level=logging.NOTSET):
        """初始化记录列表与 handler 级别。

        输入：
            level（int，handler 过滤级别，默认 NOTSET 表示接收所有到达 handler 的记录）。
        输出：None，无返回值。
        """
        super().__init__(level=level)
        self.records: list[logging.LogRecord] = []

    def emit(self, record):
        """保存一条日志记录，供断言检查级别、消息和异常信息。

        输入：
            record（logging.LogRecord，待处理的日志记录）。
        输出：None，无返回值。
        """
        self.records.append(record)


def _attach_capture(name="backend"):
    """在指定 logger 上挂接独立的内存捕获 handler。

    输入：
        name（str，logger 名称，默认 "backend"；backend 子 logger 的记录会向上传播到这里）。
    输出：_ListHandler，已挂接到目标 logger 的捕获 handler。
    """
    handler = _ListHandler()
    logging.getLogger(name).addHandler(handler)
    return handler


def test_default_log_level_is_info(monkeypatch):
    """未设置 LOG_LEVEL 时 Settings 默认 INFO，configure_logging 将 root 与 backend 设为 INFO。

    输入：monkeypatch（清除 LOG_LEVEL 环境变量）。
    输出：None，无返回值；断言失败时抛出 AssertionError。
    """
    monkeypatch.delenv("LOG_LEVEL", raising=False)
    get_settings.cache_clear()

    assert get_settings().log_level == "INFO"

    configure_logging()

    assert logging.getLogger("backend").level == logging.INFO
    assert logging.getLogger().level == logging.INFO
    assert logging.getLogger("backend.audit").level == logging.INFO


@pytest.mark.parametrize(
    ("raw", "expected_name", "expected_value"),
    [
        ("debug", "DEBUG", logging.DEBUG),
        ("Warning", "WARNING", logging.WARNING),
        ("CRITICAL", "CRITICAL", logging.CRITICAL),
    ],
)
def test_custom_log_level_from_env_is_case_insensitive(
    monkeypatch, raw, expected_name, expected_value
):
    """LOG_LEVEL 大小写兼容：Settings 规范化为大写，configure_logging 应用对应数值级别。

    输入：
        monkeypatch（设置 LOG_LEVEL 环境变量）。
        raw（str，环境变量原始值）。
        expected_name（str，规范化后的级别名称）。
        expected_value（int，对应的 logging 数值级别）。
    输出：None，无返回值；断言失败时抛出 AssertionError。
    """
    monkeypatch.setenv("LOG_LEVEL", raw)
    get_settings.cache_clear()

    settings = get_settings()
    assert settings.log_level == expected_name

    configure_logging()

    assert logging.getLogger("backend").level == expected_value
    assert logging.getLogger().level == expected_value
    assert logging.getLogger("backend.audit").level == logging.INFO


@pytest.mark.parametrize("raw", ["TRACE", "verbose", "INFOO", ""])
def test_invalid_log_level_is_rejected_with_clear_error(monkeypatch, raw):
    """非法 LOG_LEVEL（含空字符串）在加载配置时抛出带合法取值说明的 ValidationError。

    输入：
        monkeypatch（设置非法 LOG_LEVEL 环境变量）。
        raw（str，非法级别值）。
    输出：None，无返回值；断言失败时抛出 AssertionError。
    """
    monkeypatch.setenv("LOG_LEVEL", raw)
    get_settings.cache_clear()

    with pytest.raises(ValidationError) as excinfo:
        get_settings()

    message = str(excinfo.value)
    assert "LOG_LEVEL" in message
    assert "DEBUG/INFO/WARNING/ERROR/CRITICAL" in message


def test_configure_logging_rejects_invalid_explicit_level():
    """显式传入非法级别时 configure_logging 抛出 ValueError，且不依赖 Settings。

    输入：无。
    输出：None，无返回值；断言失败时抛出 AssertionError。
    """
    with pytest.raises(ValueError, match="LOG_LEVEL 必须是 DEBUG/INFO/WARNING/ERROR/CRITICAL 之一"):
        configure_logging("NOPE")


def test_configure_logging_reads_invalid_env_level_and_raises(monkeypatch):
    """未传显式级别时 configure_logging 读取 Settings；LOG_LEVEL 非法会向上抛错。

    输入：monkeypatch（设置非法的 LOG_LEVEL 环境变量）。
    输出：None，无返回值；断言失败时抛出 AssertionError。
    """
    monkeypatch.setenv("LOG_LEVEL", "TRACE")
    get_settings.cache_clear()

    with pytest.raises(ValidationError):
        configure_logging()


def test_configure_logging_updates_level_on_repeat_calls():
    """重复调用 configure_logging 时更新 root/backend 级别，审计 logger 保持 INFO。

    输入：无。
    输出：None，无返回值；断言失败时抛出 AssertionError。
    """
    configure_logging("ERROR")
    assert logging.getLogger("backend").level == logging.ERROR
    assert logging.getLogger().level == logging.ERROR

    configure_logging("DEBUG")
    assert logging.getLogger("backend").level == logging.DEBUG
    assert logging.getLogger().level == logging.DEBUG
    assert logging.getLogger("backend.audit").level == logging.INFO


def test_configure_logging_is_idempotent_and_preserves_existing_handlers(caplog):
    """重复 configure 只保留一个带标记的 stdout handler，并保留测试/caplog 已挂接的 handler。

    输入：
        caplog（pytest.LogCaptureFixture，pytest 挂在 root 上的捕获 handler 提供者）。
    输出：None，无返回值；断言失败时抛出 AssertionError。
    """
    backend = logging.getLogger("backend")
    root = logging.getLogger()
    backend_handler = _attach_capture("backend")
    root_handler = _attach_capture("")
    caplog_handler = caplog.handler

    configure_logging("INFO")
    first_backend_handlers = list(backend.handlers)
    first_root_handlers = list(root.handlers)

    for _ in range(3):
        configure_logging("DEBUG")

    assert list(backend.handlers) == first_backend_handlers
    assert list(root.handlers) == first_root_handlers
    assert backend_handler in backend.handlers
    assert root_handler in root.handlers
    assert caplog_handler in root.handlers

    marked = [h for h in backend.handlers if getattr(h, HANDLER_MARKER, False)]
    assert len(marked) == 1
    handler = marked[0]
    assert isinstance(handler, logging.StreamHandler)
    assert handler.get_name() == core_log.HANDLER_NAME
    assert handler.formatter is not None
    assert handler.formatter._fmt == LOG_FORMAT
    assert handler.level == logging.NOTSET


def test_configure_logging_creates_stdout_handler_with_expected_format():
    """configure_logging 新建的标记 handler 输出到 sys.stdout，格式与 LOG_FORMAT 一致。

    输入：无。
    输出：None，无返回值；断言失败时抛出 AssertionError。
    """
    backend = logging.getLogger("backend")
    for existing in [
        h for h in backend.handlers if getattr(h, HANDLER_MARKER, False)
    ]:
        backend.removeHandler(existing)

    configure_logging("INFO")

    marked = [h for h in backend.handlers if getattr(h, HANDLER_MARKER, False)]
    assert len(marked) == 1
    handler = marked[0]
    assert isinstance(handler, logging.StreamHandler)
    assert handler.stream is sys.stdout
    assert handler.formatter is not None
    assert handler.formatter._fmt == LOG_FORMAT
    assert handler.level == logging.NOTSET


@pytest.mark.parametrize(
    "name", ["sqlalchemy.engine", "sqlalchemy.pool", "httpx", "httpcore"]
)
def test_noisy_library_loggers_are_capped_at_warning(name):
    """sqlalchemy/httpx/httpcore 相关 logger 即使 LOG_LEVEL=DEBUG 也固定压到 WARNING。

    输入：
        name（str，第三方 logger 名称）。
    输出：None，无返回值；断言失败时抛出 AssertionError。
    """
    configure_logging("DEBUG")

    assert logging.getLogger(name).level == logging.WARNING


def test_repeated_configure_does_not_duplicate_output():
    """重复调用 configure_logging 后，一条审计日志只被独立 handler 收到一次。

    输入：无。
    输出：None，无返回值；断言失败时抛出 AssertionError。
    """
    handler = _attach_capture("backend")

    for _ in range(3):
        configure_logging("INFO")

    get_audit_logger().info("audit event", actor="a1")

    records = [record for record in handler.records if record.name == "backend.audit"]
    assert len(records) == 1
    assert records[0].getMessage() == "audit event | actor='a1'"


def test_get_logger_returns_named_wrapper_and_proxies_attributes():
    """get_logger 返回包装对象：名称正确、代理标准 Logger 属性且不额外配置 handler。

    输入：无。
    输出：None，无返回值；断言失败时抛出 AssertionError。
    """
    backend = logging.getLogger("backend")
    handlers_before = list(backend.handlers)

    default_logger = get_logger()
    named_logger = get_logger("backend.main")
    inner = logging.getLogger("backend.main")

    assert default_logger.name == "backend"
    assert named_logger.name == "backend.main"
    assert named_logger._logger is inner
    assert named_logger.handlers is inner.handlers
    assert named_logger.parent is logging.getLogger("backend")
    assert list(backend.handlers) == handlers_before

    named_logger.setLevel(logging.DEBUG)
    assert inner.level == logging.DEBUG
    assert named_logger.level == logging.DEBUG
    named_logger.level = logging.NOTSET
    assert inner.level == logging.NOTSET
    named_logger.setLevel(logging.NOTSET)


def test_get_audit_logger_name_level_propagation_and_no_added_handler():
    """审计 logger 包装的标准 logger 名为 backend.audit、级别 INFO、保留传播且不自带 handler。

    输入：无。
    输出：None，无返回值；断言失败时抛出 AssertionError。
    """
    inner = logging.getLogger("backend.audit")
    handlers_before = list(inner.handlers)

    audit = get_audit_logger()

    assert audit.name == "backend.audit"
    assert audit._logger is inner
    assert inner.level == logging.INFO
    assert inner.propagate is True
    assert list(inner.handlers) == handlers_before
    assert management.audit._logger is inner


def test_audit_logger_caplog_capture_at_info_even_when_level_is_warning(caplog):
    """LOG_LEVEL=WARNING 时审计 INFO 仍能发出并被 caplog 按 backend.audit 名称捕获。

    输入：
        caplog（pytest.LogCaptureFixture，设置 backend.audit 的捕获级别并读取记录）。
    输出：None，无返回值；断言失败时抛出 AssertionError。
    """
    configure_logging("WARNING")
    caplog.set_level(logging.INFO, logger="backend.audit")

    actor_id = "11111111-1111-1111-1111-111111111111"
    target_id = "22222222-2222-2222-2222-222222222222"
    audit_log(actor_id, "set_tenant_status", target_id)

    records = [record for record in caplog.records if record.name == "backend.audit"]
    assert len(records) == 1
    assert records[0].levelno == logging.INFO
    message = records[0].getMessage()
    assert actor_id in message
    assert "set_tenant_status" in message
    assert target_id in message


def test_warning_level_suppresses_normal_info_but_not_audit_info():
    """LOG_LEVEL=WARNING 时普通 backend INFO 被抑制，审计 INFO 与普通 WARNING 仍输出。

    输入：无。
    输出：None，无返回值；断言失败时抛出 AssertionError。
    """
    handler = _attach_capture("backend")
    configure_logging("WARNING")

    ordinary = get_logger("backend.main")
    audit = get_audit_logger()
    ordinary.info("hidden info")
    ordinary.warning("visible warning")
    audit.info(event="audit action", actor="a1")

    records = handler.records
    assert not any(
        record.name == "backend.main"
        and record.levelno == logging.INFO
        and record.getMessage() == "hidden info"
        for record in records
    )
    assert any(
        record.name == "backend.main"
        and record.levelno == logging.WARNING
        and record.getMessage() == "visible warning"
        for record in records
    )
    audit_records = [record for record in records if record.name == "backend.audit"]
    assert len(audit_records) == 1
    assert audit_records[0].levelno == logging.INFO
    assert audit_records[0].getMessage() == "audit action | actor='a1'"


def test_logger_supports_structured_and_template_calls():
    """包装 logger 的 debug/info/warning 同时支持 % 模板写法和结构化关键字写法。

    输入：无。
    输出：None，无返回值；断言失败时抛出 AssertionError。
    """
    configure_logging("DEBUG")
    handler = _attach_capture("backend")
    logger = get_logger("backend.main")

    logger.debug("template %s=%d", "answer", 42)
    logger.info(event="login", user_id="u1", attempts=2)
    logger.warning("plain message")
    logger.info("percent 100% ok")

    messages = [
        (record.levelno, record.getMessage())
        for record in handler.records
        if record.name == "backend.main"
    ]
    assert messages == [
        (logging.DEBUG, "template answer=42"),
        (logging.INFO, "login | user_id='u1' | attempts=2"),
        (logging.WARNING, "plain message"),
        (logging.INFO, "percent 100% ok"),
    ]


def test_error_without_active_exception_does_not_emit_traceback():
    """error 默认 exc_info=False：无活动异常时按模板/结构化输出，不出现 NoneType: None。

    输入：无。
    输出：None，无返回值；断言失败时抛出 AssertionError。
    """
    configure_logging("INFO")
    handler = _attach_capture("backend")
    logger = get_logger("backend.main")

    logger.error("plain failure code=%s", "E1")
    logger.error(event="structured failure", code="E2")

    messages = [record.getMessage() for record in handler.records if record.name == "backend.main"]
    assert messages == [
        "plain failure code=E1",
        "structured failure | code='E2'",
    ]
    assert all(record.exc_info is None for record in handler.records)
    joined = "\n".join(messages)
    assert "NoneType: None" not in joined
    assert "Traceback" not in joined


def test_error_and_exception_emit_traceback_when_requested():
    """error(exc_info=True) 与 exception() 附带当前异常堆栈，并保留各自消息格式。

    输入：无。
    输出：None，无返回值；断言失败时抛出 AssertionError。
    """
    configure_logging("INFO")
    handler = _attach_capture("backend")
    logger = get_logger("backend.main")

    try:
        raise ZeroDivisionError("division by zero")
    except ZeroDivisionError:
        logger.error("explicit failure", exc_info=True)
        logger.exception("unhandled error path=%s type=%s", "/api/x", "ZeroDivisionError")

    try:
        raise RuntimeError("boom")
    except RuntimeError:
        logger.exception("structured crash", reason="test")

    records = [record for record in handler.records if record.name == "backend.main"]
    assert len(records) == 3
    assert all(record.exc_info is not None for record in records)
    assert all(record.levelno == logging.ERROR for record in records)
    assert records[0].exc_info[0] is ZeroDivisionError
    assert records[1].exc_info[0] is ZeroDivisionError
    assert records[2].exc_info[0] is RuntimeError
    assert [record.getMessage() for record in records] == [
        "explicit failure",
        "unhandled error path=/api/x type=ZeroDivisionError",
        "structured crash | reason='test'",
    ]


@pytest.mark.parametrize(
    "action",
    [
        "create_tenant",
        "set_tenant_status",
        "set_user_status",
        "set_member_role",
        "rename_tenant",
        "reset_invite_code",
        "remove_member",
    ],
)
def test_audit_log_format_is_utc_and_contains_only_expected_fields(caplog, action):
    """审计日志格式为 time/actor/action/target 四项，时间为 UTC 且不包含敏感信息。

    输入：
        caplog（pytest.LogCaptureFixture，捕获 backend.audit 的 INFO 记录）。
        action（str，被审计的管理操作名称）。
    输出：None，无返回值；断言失败时抛出 AssertionError。
    """
    configure_logging("INFO")
    caplog.set_level(logging.INFO, logger="backend.audit")

    actor_id = "11111111-1111-1111-1111-111111111111"
    target_id = "22222222-2222-2222-2222-222222222222"
    secrets = ("SuperSecretPw!", "Bearer abc", "password_hash", "INV-SECRET-123")

    audit_log(actor_id, action, target_id)

    records = [record for record in caplog.records if record.name == "backend.audit"]
    assert len(records) == 1
    record = records[0]
    assert record.levelno == logging.INFO

    message = record.getMessage()
    match = re.fullmatch(
        r"time=(?P<time>\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}(?:\.\d+)?\+\d{2}:\d{2}) "
        r"actor=(?P<actor>\S+) action=(?P<action>\S+) target=(?P<target>\S+)",
        message,
    )
    assert match is not None, message
    assert match["actor"] == actor_id
    assert match["action"] == action
    assert match["target"] == target_id

    timestamp = datetime.fromisoformat(match["time"])
    assert timestamp.tzinfo is not None
    assert timestamp.utcoffset() == timezone.utc.utcoffset(None)

    for secret in secrets:
        assert secret not in message, secret
