"""中转预计单领域服务：按线路和节点结算实际停留，判定停留超限并给出可承诺到货时间。

规则：
- 每个线路节点按「到达时间」取当时生效的停留上限版本；同一次实际停留只对应一个版本。
- 离开事件以同一趟车的「到达时间 + 离站时间」唯一标识，补报同一离站只更新原单据。
- 没有离站时间时停留未结束，不判定超限、不累计时长。
- 超限车辆到站后仓库另做 10 分钟核验，再留 5 分钟入位缓冲，原卸货预约顺延 15 分钟；
  改约须调度另行确认，已确认的原承诺保留且可凭原编号复核。
"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from app.services.base import BaseModuleService
from app.store import _txn_ctx, store

TIME_FORMAT = "%Y-%m-%d %H:%M"
# 超限车辆到站后仓库另做 10 分钟核验，再留 5 分钟入位缓冲，共顺延 15 分钟
VERIFICATION_MINUTES = 10
SLOT_BUFFER_MINUTES = 5
REBOOKING_OFFSET_MINUTES = VERIFICATION_MINUTES + SLOT_BUFFER_MINUTES


def parse_time(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.strptime(str(value).strip(), TIME_FORMAT)
    except ValueError:
        return None


def parse_minutes(value: Any) -> int | None:
    if value is None or str(value).strip() == "":
        return None
    text = str(value).strip()
    if text.endswith("分钟"):
        text = text[:-2]
    try:
        return int(float(text))
    except ValueError:
        return None


def format_time(value: datetime) -> str:
    return value.strftime(TIME_FORMAT)


def resolve_route(origin: str, destination: str) -> dict[str, Any] | None:
    for row in store.rows("route"):
        if row.get("起点城市") == origin and row.get("终点城市") == destination:
            return row
    return None


def _versions(route: dict[str, Any]) -> list[dict[str, Any]]:
    versions = list(route.get("停留上限版本") or [])
    if not versions and parse_minutes(route.get("中转停留上限")) is not None:
        versions = [{
            "生效时间": route.get("停留上限生效时间") or "1970-01-01 00:00",
            "分钟": parse_minutes(route.get("中转停留上限")),
        }]
    return versions


def stay_limit_for(route: dict[str, Any], node: str, at: datetime) -> dict[str, Any] | None:
    """返回节点在指定时刻适用的停留上限版本（版本号、生效时间、上限分钟）。"""
    applicable = None
    for index, version in enumerate(_versions(route)):
        if version.get("节点") and version.get("节点") != node:
            continue
        effective = parse_time(version.get("生效时间")) or datetime(1970, 1, 1)
        if effective > at:
            continue
        if applicable is None or effective > (parse_time(applicable.get("生效时间")) or datetime(1970, 1, 1)):
            applicable = dict(version)
            applicable["版本号"] = index + 1
    return applicable


def publish_stay_limit_versions(module: str, entry_id: int, minutes: int, effective_at: datetime) -> dict[str, Any] | None:
    """在线路上追加一个停留上限版本；旧版本保留供已发生的停留复核。"""
    with store.edit(module):
        entry = store.find(module, entry_id)
        if entry is None:
            return None
        versions = list(_versions(entry))
        versions.append({"生效时间": format_time(effective_at), "分钟": int(minutes)})
        entry["停留上限版本"] = versions
        entry["中转停留上限"] = str(minutes)
        entry["停留上限生效时间"] = format_time(effective_at)
    return entry


class TransitService(BaseModuleService):
    MODULE = "transit"
    ENTITY = "中转预计单"
    OPERATION_TERM = "登记中转"
    ACTION_HOLD = None
    LIST_FIELDS = [
        "关联运单", "线路", "节点", "到达时间", "离站时间", "备案时长",
        "实际停留分钟", "适用上限分钟", "上限版本", "超限分钟",
        "中转预计到达", "卸货预约", "原卸货预约", "候补卸货时段", "可承诺到货",
        "承诺状态", "核验加时", "异常编号",
        "登记编号", "负责人", "生效版本", "备注说明",
    ]
    REQUIRED_FIELDS = ["关联运单", "节点", "到达时间"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {
        "登记中转": "已确认",
        "确认离站": "已确认",
        "确认原卸货预约": "已确认",
        "确认改约卸货时间": "已确认",
        "改约卸货时间": "已确认",
        "提交确认": "待确认",
        "撤回记录": "已撤回",
    }
    NEGATIVE_ACTIONS = ["撤回记录"]

    def _create_entry(self, values: dict[str, Any]):
        # 同一趟车同一节点的同一次到达只对应一张中转预计单，补报离站合并到原单
        existing = next(
            (
                r for r in store.rows(self.MODULE)
                if r.get("status") != "已撤回"
                and str(r.get("关联运单")) == str(values.get("关联运单"))
                and r.get("节点") == values.get("节点")
                and r.get("到达时间") == values.get("到达时间")
            ),
            None,
        )
        if existing is not None:
            for field in ("离站时间", "卸货预约", "候补卸货时段", "登记编号", "负责人", "备注说明"):
                if values.get(field):
                    existing[field] = values[field]
            self._recompute(existing)
            return existing, []
        entry, _ = super()._create_entry(values)
        self._recompute(entry)
        return entry, []

    def _pre_action_check(self, entry: dict[str, Any], action: str) -> str | None:
        # 在事务内刷新派生字段，使适用版本、超限判定随记录持久化
        self._recompute(entry)
        if action == "确认离站":
            if parse_time(entry.get("离站时间")) is None:
                return "缺少离站时间，不能确认停留已结束"
        elif action in ("改约卸货时间", "确认改约卸货时间"):
            if entry.get("超限分钟") in (None, ""):
                return "该中转未判定停留超限，无需改约卸货时间"
            if entry.get("超限分钟") == 0:
                return "该中转未超限，按原预约卸货，无需改约"
            if entry.get("卸货预约") == entry.get("候补卸货时段") and entry.get("候补卸货时段"):
                return "卸货预约已经改约，需调度另行确认原预约"
            if entry.get("承诺状态") != "已超限待改约":
                return "该中转不处于待改约状态"
        elif action == "确认原卸货预约":
            if entry.get("超限分钟") not in (None, "", 0):
                return "超限车辆的原卸货预约已经改约，不能再按原时段办理；原承诺保留供复核"
        return None

    def _cross_module_side_effect(self, entry: dict[str, Any], action: str) -> None:
        if action in ("改约卸货时间", "确认改约卸货时间") and entry.get("status") == "已确认":
            self.confirm_rebooking(entry)
        elif action == "确认原卸货预约" and entry.get("status") == "已确认":
            self.confirm_original_booking(entry)
        elif action in ("登记中转", "确认离站") and entry.get("status") == "已确认":
            self._apply_to_waybill(entry)

    # ── 结算 ──

    def _recompute(self, entry: dict[str, Any]) -> None:
        waybill = self._waybill_for(entry)
        route = self._route_for(entry, waybill)
        node = str(entry.get("节点", ""))
        arrival = parse_time(entry.get("到达时间"))
        departure = parse_time(entry.get("离站时间"))

        # 1. 按到达时间锁定唯一的适用上限版本
        limit = stay_limit_for(route, node, arrival) if route and arrival else None
        if route:
            entry["线路"] = f"{route.get('起点城市')}-{route.get('终点城市')}"
        entry["适用上限分钟"] = limit.get("分钟") if limit else None
        entry["上限版本"] = f"v{limit['版本号']}@{limit['生效时间']}" if limit else ""

        # 2. 实际停留：没有离站时间就是未结束
        actual = int((departure - arrival).total_seconds() // 60) if arrival and departure else None
        entry["实际停留分钟"] = actual
        reported = parse_minutes(entry.get("停留时长"))
        minutes = actual if actual is not None else reported
        entry["备案时长"] = f"{minutes}分钟" if minutes is not None else ""

        # 3. 超限判定：同一次停留只有一个适用标准和一次异常
        limit_minutes = entry.get("适用上限分钟")
        over = max(actual - int(limit_minutes), 0) if actual is not None and limit_minutes is not None else None
        entry["超限分钟"] = over
        # 异常编号由线路编号、节点和到达时间确定：补报同一离站不会生成第二个异常
        if over:
            arrival_key = str(entry.get("到达时间", ""))
            for ch in ("-", ":", " "):
                arrival_key = arrival_key.replace(ch, "")
            entry["异常编号"] = f"STAY-{route.get('登记编号', '')}-{node}-{arrival_key}"
        elif over == 0:
            entry["异常编号"] = ""
        elif entry.get("异常编号") is None:
            entry["异常编号"] = ""

        # 4. 原卸货预约基数：已对外确认的预约优先；改约后原预约保留不变
        next_leg = self._next_leg_eta(entry, waybill, route)
        booking = entry.get("卸货预约")
        rebooked = entry.get("候补卸货时段")
        if booking and (not rebooked or booking != rebooked):
            original = booking
        else:
            original = entry.get("原卸货预约") or (waybill or {}).get("卸货预约") or next_leg
        entry["原卸货预约"] = original

        # 5. 超限车辆到站后另做核验（10 分钟）并留 5 分钟入位缓冲：原 10:00 改约到 10:15
        verify = VERIFICATION_MINUTES if over else 0
        entry["核验加时"] = f"{verify}分钟" if over else ""
        offset = REBOOKING_OFFSET_MINUTES if over else 0
        base = parse_time(original)
        if base is not None:
            entry["中转预计到达"] = format_time(base + timedelta(minutes=offset))
            entry["可承诺到货"] = entry["中转预计到达"]
        if over and not entry.get("候补卸货时段"):
            entry["候补卸货时段"] = entry.get("中转预计到达") or ""

        # 6. 承诺状态：已确认的原约定保留，改约需调度另行确认
        if over:
            entry["承诺状态"] = (
                "改约待通知货主"
                if entry.get("卸货预约") and entry.get("卸货预约") == entry.get("候补卸货时段")
                else "已超限待改约"
            )
        elif entry.get("卸货预约"):
            entry["承诺状态"] = "按原约定"
        else:
            entry["承诺状态"] = "未承诺"

        self._apply_to_waybill(entry)

    def _waybill_for(self, entry: dict[str, Any]) -> dict[str, Any] | None:
        target = str(entry.get("关联运单", ""))
        return next(
            (wb for wb in store.rows("waybill") if str(wb.get("id", "")) == target),
            None,
        )

    def _route_for(self, entry: dict[str, Any], waybill: dict[str, Any] | None) -> dict[str, Any] | None:
        if waybill:
            dispatch = next(
                (d for d in store.rows("dispatch") if str(d.get("id", "")) == str(waybill.get("调度单号", ""))),
                None,
            )
            if dispatch:
                shipment = next(
                    (s for s in store.rows("shipment") if str(s.get("id", "")) == str(dispatch.get("分配运单", ""))),
                    None,
                )
                if shipment:
                    route = resolve_route(shipment.get("起运地"), shipment.get("目的地"))
                    if route:
                        return route
        if entry.get("线路"):
            origin, _, destination = str(entry["线路"]).partition("-")
            route = resolve_route(origin, destination)
            if route:
                return route
        return None

    def _next_leg_eta(self, entry: dict[str, Any], waybill: dict[str, Any] | None, route: dict[str, Any] | None) -> str:
        """下一段正常预计：优先用该节点自带的下段预计，否则按节点到达顺延 24 小时。"""
        for field in ("下一站到达", "下一段预计到达"):
            if entry.get(field):
                return str(entry[field])
        arrival = parse_time(entry.get("到达时间"))
        if arrival is not None:
            return format_time(arrival + timedelta(hours=24))
        return ""

    # ── 跨模块关联 ──

    def _apply_to_waybill(self, entry: dict[str, Any]) -> None:
        """把中转预计单关联到电子运单，标出需要重新通知货主的承诺变化。"""
        if not str(entry.get("关联运单", "")):
            return
        if entry.get("超限分钟") in (None, ""):
            return  # 停留未结算或尚未离站，不向运单发布承诺变化

        def mutate() -> None:
            waybill = self._waybill_for(entry)
            if waybill is None:
                return
            if entry.get("超限分钟"):
                waybill["abnormal"] = True
            waybill["承诺到货"] = entry.get("可承诺到货") or waybill.get("预计到达")
            waybill["承诺规则"] = entry.get("上限版本") or waybill.get("承诺规则", "")
            waybill["中转预计单"] = entry.get("id")
            waybill["卸货预约"] = entry.get("卸货预约") or ""
            waybill["原卸货预约"] = entry.get("原卸货预约") or ""
            changes = waybill.setdefault("承诺变更", [])
            existing = next((c for c in changes if c.get("中转预计单") == entry.get("id")), None)
            confirmed = bool(existing and existing.get("调度已确认"))
            record = {
                "中转预计单": entry.get("id"),
                "异常编号": entry.get("异常编号"),
                "上限版本": entry.get("上限版本"),
                "原卸货预约": entry.get("原卸货预约"),
                "新卸货预约": entry.get("候补卸货时段") if entry.get("超限分钟") else "",
                "待调度确认": bool(entry.get("超限分钟")) and not confirmed,
                "需重新通知货主": bool(entry.get("超限分钟")),
                "调度已确认": confirmed,
            }
            if existing is not None:
                existing.update(record)
            else:
                changes.append(record)

        if _txn_ctx.get() is not None:
            mutate()
        else:
            with store.edit("waybill"):
                mutate()

    def confirm_original_booking(self, entry: dict[str, Any]) -> None:
        """调度尝试确认原卸货预约：超限车辆必须改约，原预约不再放行。"""
        with store.edit("waybill"):
            waybill = self._waybill_for(entry)
            if waybill is None:
                return
            for change in waybill.get("承诺变更", []):
                if change.get("中转预计单") == entry.get("id"):
                    change["原预约确认结果"] = "不可按原预约办理，需改约"
                    change["原承诺仍有效"] = True

    def confirm_rebooking(self, entry: dict[str, Any]) -> None:
        with store.edit(self.MODULE):
            stored = store.find(self.MODULE, entry.get("id"))
            if stored is None:
                return
            stored["卸货预约"] = stored.get("候补卸货时段")
            stored["承诺状态"] = "改约待通知货主"
            # 动作响应沿用事务内的记录对象，同步回填避免返回旧承诺状态
            entry["卸货预约"] = stored["卸货预约"]
            entry["承诺状态"] = stored["承诺状态"]
        with store.edit("waybill"):
            waybill = self._waybill_for(entry)
            if waybill is None:
                return
            waybill["卸货预约"] = entry.get("候补卸货时段") or ""
            for change in waybill.get("承诺变更", []):
                if change.get("中转预计单") == entry.get("id"):
                    change["待调度确认"] = False
                    change["调度已确认"] = True
                    change["已确认卸货预约"] = entry.get("候补卸货时段")
