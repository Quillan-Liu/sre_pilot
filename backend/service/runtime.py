"""service 层运行时依赖：保存抽象的 UnitOfWork 工厂，由应用启动装配时注入具体实现。

service 只依赖端口与领域对象，不导入 SQLAlchemy、ORM、infra 或适配器；具体工作单元实现由
backend.main 在应用装配阶段调用 configure_unit_of_work_factory 一次性绑定。测试既可以替换
各服务模块导入的 create_unit_of_work，也可以通过本模块重新配置工厂来注入假实现。
"""

from __future__ import annotations

from collections.abc import Callable

from backend.service.ports.unit_of_work import UnitOfWork

# 工厂契约：每次调用返回一个尚未进入的 UnitOfWork 实例。
UnitOfWorkFactory = Callable[[], UnitOfWork]

# 当前进程使用的工作单元工厂；未装配时为 None，由应用入口启动时设置。
_unit_of_work_factory: UnitOfWorkFactory | None = None


def configure_unit_of_work_factory(factory: UnitOfWorkFactory) -> None:
    """绑定工作单元工厂。输入：factory（无参可调用对象，返回 UnitOfWork）。输出：None。"""
    global _unit_of_work_factory
    _unit_of_work_factory = factory


def create_unit_of_work() -> UnitOfWork:
    """创建一个尚未进入的工作单元。输入：无。输出：UnitOfWork，每次调用返回独立实例。

    异常：RuntimeError，应用尚未装配工作单元工厂时；正常启动的进程不会出现该情况。
    """
    if _unit_of_work_factory is None:
        raise RuntimeError(
            "UnitOfWork 工厂尚未装配；请在应用装配阶段调用 configure_unit_of_work_factory"
        )
    return _unit_of_work_factory()
