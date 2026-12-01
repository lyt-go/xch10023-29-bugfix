"""转送规则领域服务：字段、状态和动作来自业务配置，数据处理骨架由基类复用。

发布与撤回按规则申请记账：撤回后再用旧发布推进确认会被拒绝；
管理员确需重开时使用 /reopen 生成一份可辨认的新申请与新发布编号。
"""
from __future__ import annotations

from app.services.base import BaseModuleService


class RouteService(BaseModuleService):
    MODULE = "route"
    ENTITY = "转送规则"
    OPERATION_TERM = "发布规则"
    ACTION_HOLD = None
    LIST_FIELDS = ["消息类别", "目的端点", "匹配顺序", "登记编号", "负责人", "生效版本", "附注"]
    REQUIRED_FIELDS = ["消息类别", "目的端点", "匹配顺序"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"发布规则": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]
    PUBLISH_ACTION = "发布规则"
    REVOKE_ACTION = "撤回记录"
    ENDPOINT_FIELD = "目的端点"
