"""在途跟踪领域服务：上报位置节点，按节点排序更新运单预计到达，并关联中转预计单。"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from app.services.base import BaseModuleService
from app.services.transit import parse_time
from app.store import store


class TrackingService(BaseModuleService):
    MODULE = "tracking"
    ENTITY = "位置节点"
    OPERATION_TERM = "上报位置"
    ACTION_HOLD = None
    LIST_FIELDS = ["关联运单", "当前坐标", "到达时间", "停留时长", "中转预计单", "登记编号", "负责人", "生效版本", "备注说明"]
    REQUIRED_FIELDS = ["关联运单", "当前坐标", "到达时间"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"上报位置": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def _cross_module_side_effect(self, entry: dict[str, Any], action: str) -> None:
        if action == "上报位置" and entry.get("status") == "已确认":
            waybill_id = str(entry.get("关联运单", ""))
            arrival = entry.get("到达时间", "")
            if not waybill_id or not arrival:
                return
            arr_dt = parse_time(arrival)
            if arr_dt is None:
                return
            normal = arr_dt + timedelta(hours=24)
            # 已经确认的后续节点到站优先：迟发的上一站事件不能把它倒退
            later = [
                parse_time(r.get("到达时间"))
                for r in store.rows(self.MODULE)
                if str(r.get("关联运单")) == waybill_id
                and r.get("status") == "已确认"
                and parse_time(r.get("到达时间")) is not None
                and parse_time(r.get("到达时间")) > arr_dt
            ]
            if later:
                normal = max(normal, max(later) + timedelta(hours=24))
            with store.edit("waybill"):
                wb_rows = store.rows("waybill")
                for wb in wb_rows:
                    if str(wb.get("id", "")) == waybill_id:
                        wb["预计到达"] = normal.strftime("%Y-%m-%d %H:%M")
                        break

    def get_last_tracking(self, waybill_id: int) -> dict[str, Any] | None:
        """返回指定运单的最新一条跟踪记录。"""
        rows = store.rows(self.MODULE)
        candidates = [r for r in rows if str(r.get("关联运单")) == str(waybill_id)]
        if not candidates:
            return None
        return max(candidates, key=lambda r: r.get("id", 0))
