"""事件循环工厂：为 Windows 下的 psycopg 异步数据库连接提供 SelectorEventLoop。

输入：无（uvicorn 的 loop factory 调用时传入空参数）。
输出：asyncio.AbstractEventLoop，可直接交给 asyncio.Runner/uvicorn 使用。
"""

import asyncio
import sys


def selector_loop_factory() -> asyncio.AbstractEventLoop:
    """创建与 psycopg 异步兼容的事件循环。

    输入：无。
    输出：Windows 下返回 SelectorEventLoop；其他平台返回当前策略的新事件循环。
    """
    if sys.platform == "win32":
        return asyncio.SelectorEventLoop()
    return asyncio.new_event_loop()
