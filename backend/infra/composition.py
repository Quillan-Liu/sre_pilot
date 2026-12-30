"""基础设施组合：把端口绑定到 SQLAlchemy 适配器，供 main.py 启动时装配到 service.runtime。

输入：无。输出：create_unit_of_work 每次返回一个尚未进入的 UnitOfWork 实例。
本模块只由应用入口引用；service 通过自身 runtime 获取工厂，不反向依赖 infra。
测试可替换 service.identity.create_unit_of_work（或本模块同名函数）注入假实现；
临时数据库场景则借助 infra.database 已有的测试注入点。
"""

from backend.infra.adapters.sqlalchemy.unit_of_work import SqlAlchemyUnitOfWork
from backend.service.ports.unit_of_work import UnitOfWork


def create_unit_of_work() -> UnitOfWork:
    """创建一个新的 SQLAlchemy 工作单元。输入：无。输出：UnitOfWork，每次调用独立实例。"""
    return SqlAlchemyUnitOfWork()
