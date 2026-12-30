"""统一日志配置：backend.* 使用 stdout 输出，审计日志固定 INFO 且保留传播。

输入：Settings.log_level（来自环境变量 LOG_LEVEL）或 configure_logging() 的显式级别参数。
输出：模块级配置好的 logger；get_logger()/get_audit_logger() 返回可直接记录日志的包装对象。
"""

import logging
import sys

from .config import LOG_LEVELS, get_settings

LOGGER_NAME = "backend"
AUDIT_LOGGER_NAME = "backend.audit"
HANDLER_NAME = "sre-pilot-backend-stdout"
HANDLER_MARKER = "_sre_pilot_backend_handler"
LOG_FORMAT = "%(asctime)s [%(levelname)s] %(name)s: %(message)s"
# 第三方库的调试日志噪音较大，统一压到 WARNING，不随 LOG_LEVEL=DEBUG 放开。
NOISY_LOGGERS = ("sqlalchemy.engine", "sqlalchemy.pool", "httpx", "httpcore")

_LEVEL_VALUES = {getattr(logging, name) for name in LOG_LEVELS}


class _Logger:
    """对标准 logging.Logger 的轻量包装，同时支持模板与结构化两种调用方式。

    用法：
        logger.info("login ok user=%s", user_id)      # 模板写法，兼容旧调用
        logger.info(event="login", user="u1")          # 结构化写法，输出 "event | user='u1'"
        logger.error("failed", exc_info=True)          # 显式输出异常堆栈
        logger.exception("failed")                    # 等价于 error(..., exc_info=True)
        logger.warning("template %s", value)

    未定义的属性（name、level、handlers、propagate、setLevel 等）全部代理到内部
    标准 logger，便于调用方和测试按标准 Logger 的方式访问。

    输入：logger（logging.Logger，被包装的标准 logger）。
    输出：_Logger 实例，提供 debug/info/warning/error/critical/exception 方法并代理其他属性。
    """

    def __init__(self, logger):
        """保存被包装的标准 logger，不走 __setattr__ 的转发逻辑。

        输入：
            logger（logging.Logger，被包装的标准 logger）。
        输出：None，无返回值。
        """
        object.__setattr__(self, "_logger", logger)

    def __getattr__(self, item):
        """把包装类未定义的属性代理到内部标准 logger。

        输入：
            item（str，属性名，如 name、level、handlers、propagate、setLevel）。
        输出：内部 logger 上对应属性的值；属性不存在时抛出 AttributeError。
        """
        return getattr(self._logger, item)

    def __setattr__(self, name, value):
        """把包装类的属性赋值转发到内部标准 logger，仅 _logger 自身保存在包装对象上。

        输入：
            name（str，属性名）。
            value（任意类型，待赋的值）。
        输出：None，无返回值。
        """
        if name == "_logger":
            object.__setattr__(self, name, value)
        else:
            setattr(self._logger, name, value)

    @staticmethod
    def _fmt(event, **kw):
        """把事件名和关键字字段格式化为 ``event | key='value'``。

        输入：
            event（str，事件名或消息前缀）。
            kw（dict，结构化字段，按传入顺序输出，值使用 repr 表示）。
        输出：str，无字段时仅返回事件名，有字段时返回 ``event | key='value' | ...``。
        """
        if not kw:
            return str(event)
        fields = " | ".join(f"{key}={value!r}" for key, value in kw.items())
        return f"{event} | {fields}"

    def _log(self, method_name, event, args, kw, exc_info=None):
        """按调用方式选择模板或结构化格式，并调用内部 logger 的对应级别方法。

        输入：
            method_name（str，内部 logger 的方法名，如 "info"、"error"）。
            event（str，事件名或 % 模板）。
            args（tuple，位置参数；非空时按标准 logging 的 % 模板写法处理）。
            kw（dict，结构化字段；仅在 args 为空时使用）。
            exc_info（bool | None，真值时原样传给内部 logger，False/None 时不传该参数）。
        输出：None，无返回值。
        """
        method = getattr(self._logger, method_name)
        if args:
            # 有位置参数时按标准 logging 的 % 模板写法处理，保留原有日志内容。
            if exc_info:
                method(event, *args, exc_info=exc_info)
            else:
                method(event, *args)
        else:
            message = self._fmt(event, **kw)
            if exc_info:
                method(message, exc_info=exc_info)
            else:
                method(message)

    def debug(self, event, *args, **kw):
        """记录 DEBUG 级别日志，支持模板写法和结构化写法。

        输入：
            event（str，事件名或 % 模板）。
            args（tuple，模板位置参数；非空时按 % 模板处理）。
            kw（dict，无位置参数时作为结构化字段输出）。
        输出：None，无返回值。
        """
        self._log("debug", event, args, kw)

    def info(self, event, *args, **kw):
        """记录 INFO 级别日志，支持模板写法和结构化写法。

        输入：
            event（str，事件名或 % 模板）。
            args（tuple，模板位置参数；非空时按 % 模板处理）。
            kw（dict，无位置参数时作为结构化字段输出）。
        输出：None，无返回值。
        """
        self._log("info", event, args, kw)

    def warning(self, event, *args, **kw):
        """记录 WARNING 级别日志，支持模板写法和结构化写法。

        输入：
            event（str，事件名或 % 模板）。
            args（tuple，模板位置参数；非空时按 % 模板处理）。
            kw（dict，无位置参数时作为结构化字段输出）。
        输出：None，无返回值。
        """
        self._log("warning", event, args, kw)

    def error(self, event, *args, exc_info=False, **kw):
        """记录 ERROR 级别日志，支持模板写法和结构化写法；仅显式要求时输出异常堆栈。

        输入：
            event（str，事件名或 % 模板）。
            args（tuple，模板位置参数；非空时按 % 模板处理）。
            exc_info（bool，默认 False，不附加异常堆栈；为 True 时输出当前异常堆栈）。
            kw（dict，无位置参数时作为结构化字段输出）。
        输出：None，无返回值。
        """
        self._log("error", event, args, kw, exc_info=exc_info)

    def critical(self, event, *args, **kw):
        """记录 CRITICAL 级别日志，支持模板写法和结构化写法。

        输入：
            event（str，事件名或 % 模板）。
            args（tuple，模板位置参数；非空时按 % 模板处理）。
            kw（dict，无位置参数时作为结构化字段输出）。
        输出：None，无返回值。
        """
        self._log("critical", event, args, kw)

    def exception(self, event, *args, exc_info=True, **kw):
        """记录 ERROR 级别异常日志，默认输出当前异常堆栈。

        输入：
            event（str，事件名或 % 模板）。
            args（tuple，模板位置参数；非空时按 % 模板处理）。
            exc_info（bool，默认 True，输出当前异常堆栈；无活动异常时可显式传 False 关闭）。
            kw（dict，无位置参数时作为结构化字段输出）。
        输出：None，无返回值。
        """
        self._log("error", event, args, kw, exc_info=exc_info)


def _resolve_level(level):
    """把显式级别或 Settings 中的 LOG_LEVEL 转换为 logging 数值级别。

    输入：
        level（str | int | None，显式级别；None 时读取缓存配置 Settings.log_level）。
    输出：int，logging 模块使用的数值级别。
    非法时抛出 ValueError，错误信息说明合法取值。
    """
    if level is None:
        level = get_settings().log_level
    if isinstance(level, str):
        normalized = level.strip().upper()
        if normalized not in LOG_LEVELS:
            raise ValueError(
                f"非法日志级别 {level!r}，LOG_LEVEL 必须是 {'/'.join(LOG_LEVELS)} 之一"
            )
        return getattr(logging, normalized)
    if isinstance(level, int) and not isinstance(level, bool) and level in _LEVEL_VALUES:
        return level
    raise ValueError(
        f"非法日志级别 {level!r}，LOG_LEVEL 必须是 {'/'.join(LOG_LEVELS)} 之一"
    )


def configure_logging(level=None):
    """配置 backend.* 日志级别与 stdout 输出，可重复调用且不重复添加 handler。

    输入：
        level（str | int | None，显式日志级别；None 时使用 Settings.log_level / LOG_LEVEL）。
    输出：None，无返回值。

    实现要点：
        - 只在 backend logger 上挂一个带 HANDLER_MARKER 的 stdout handler，重复调用时复用；
        - 不使用 logging.basicConfig(force=True)，不清空、不替换任何已有 handler
          （包括 uvicorn、测试和 caplog 挂接的 handler）；
        - 同时设置 root 与 backend logger 级别，重复调用时更新为最新级别；
        - sqlalchemy.engine/sqlalchemy.pool/httpx/httpcore 固定压到 WARNING；
        - backend.audit 通过 get_audit_logger() 固定为 INFO，即使 LOG_LEVEL=WARNING
          也能输出审计日志，并继续向父级传播供 caplog / 外部 handler 捕获。
    """
    resolved = _resolve_level(level)
    backend_logger = logging.getLogger(LOGGER_NAME)
    backend_logger.setLevel(resolved)
    logging.getLogger().setLevel(resolved)
    for name in NOISY_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)
    get_audit_logger()

    handler = next(
        (
            existing
            for existing in backend_logger.handlers
            if getattr(existing, HANDLER_MARKER, False)
        ),
        None,
    )
    if handler is None:
        handler = logging.StreamHandler(sys.stdout)
        setattr(handler, HANDLER_MARKER, True)
        handler.set_name(HANDLER_NAME)
        backend_logger.addHandler(handler)
    handler.setFormatter(logging.Formatter(LOG_FORMAT))
    # handler 自身不按 LOG_LEVEL 过滤，保证 audit 的 INFO 在 backend 级别更高时仍能输出。
    handler.setLevel(logging.NOTSET)


def get_logger(name="backend"):
    """按名称返回 _Logger 包装的 logger，不做任何 handler 配置或级别修改。

    输入：
        name（str，logger 名称，默认 "backend"）。
    输出：_Logger，包装 logging.getLogger(name) 的日志对象。
    """
    return _Logger(logging.getLogger(name))


def get_audit_logger():
    """返回管理审计 logger：名称 backend.audit，级别固定 INFO，保持向父级传播。

    输入：无。
    输出：_Logger，包装标准 logger backend.audit。不添加 handler，输出由
    configure_logging() 挂在 backend 上的 handler 或测试/caplog 挂在父级的 handler 负责。
    """
    audit_logger = logging.getLogger(AUDIT_LOGGER_NAME)
    audit_logger.setLevel(logging.INFO)
    audit_logger.propagate = True
    return _Logger(audit_logger)
