"""端口层异常：把数据库约束冲突表达为 service 可识别的领域化错误，不泄漏 SQLAlchemy。

输入：无。输出：供适配器抛出、service 捕获的端口异常类型。
"""


class InviteCodeConflict(Exception):
    """租户邀请码唯一约束冲突。

    service 捕获后回滚本轮工作单元并生成新邀请码重试；适配器负责把数据库唯一约束
    冲突转换成本异常，SQLAlchemy 的 IntegrityError 不会进入 service。
    """
