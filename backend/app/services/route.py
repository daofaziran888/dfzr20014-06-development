"""线路规划领域服务：管理固定运输线路，线路数据用于计算运单里程和预估时效。"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from app.services.base import BaseModuleService
from app.services.transit import publish_stay_limit_versions, resolve_route, stay_limit_for
from app.store import store


class RouteService(BaseModuleService):
    MODULE = "route"
    ENTITY = "固定线路"
    OPERATION_TERM = "维护线路"
    ACTION_HOLD = None
    LIST_FIELDS = ["起点城市", "终点城市", "标准里程", "常规时效", "中转停留上限", "停留上限生效时间", "登记编号", "负责人", "生效版本", "备注说明"]
    REQUIRED_FIELDS = ["起点城市", "终点城市", "标准里程"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"维护线路": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def get_route_info(self, origin: str, destination: str) -> dict[str, Any] | None:
        """根据起止点查找已确认的线路信息，返回标准里程、常规时效和停留上限版本。"""
        rows = store.rows(self.MODULE)
        for row in rows:
            if row.get("起点城市") == origin and row.get("终点城市") == destination and row.get("status") == "已确认":
                return row
        return None

    def resolve_route(self, origin: str, destination: str) -> dict[str, Any] | None:
        """只读解析线路（含停留上限版本），未确认的线路也可用于在途复核。"""
        return resolve_route(origin, destination)

    def stay_limit_for(self, route: dict[str, Any], node: str, at: datetime) -> dict[str, Any] | None:
        return stay_limit_for(route, node, at)

    def publish_stay_limit(self, entry_id: int, minutes: int, effective_at: datetime) -> dict[str, Any] | None:
        """线路发布新的中转停留上限；既有在途运单按节点到达时间取适用版本。"""
        return publish_stay_limit_versions(self.MODULE, entry_id, minutes, effective_at)

    def _validate_business(self, values: dict[str, Any]) -> str | None:
        try:
            mileage = float(values.get("标准里程", 0))
            if mileage <= 0:
                return "标准里程必须大于0"
        except (ValueError, TypeError):
            return "标准里程必须为有效数字"
        return None