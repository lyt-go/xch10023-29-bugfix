"""留存规则领域服务：字段、状态和动作来自业务配置，数据处理骨架由基类复用。

发布/撤回语义与转送规则共用同一套台账，避免旧发布在撤回后继续生效。
"""
from __future__ import annotations

from app.services.base import BaseModuleService


class RetentionService(BaseModuleService):
    MODULE = "retention"
    ENTITY = "留存规则"
    OPERATION_TERM = "发布规则"
    ACTION_HOLD = None
    LIST_FIELDS = ["保留日期", "清理范围", "归档位置", "登记编号", "负责人", "生效版本", "附注"]
    REQUIRED_FIELDS = ["保留日期", "清理范围", "归档位置"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"发布规则": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]
    PUBLISH_ACTION = "发布规则"
    REVOKE_ACTION = "撤回记录"
