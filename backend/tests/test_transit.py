"""中转停留超限场景测试：跨版本上限、补报去重、承诺复核与卸货改约。"""
from __future__ import annotations

import json
import tempfile
import unittest
from contextlib import closing
from datetime import datetime
from pathlib import Path

from app.seed import SEED_ROWS
from app.services.dispatch import DispatchService
from app.services.route import RouteService
from app.services.shipment import ShipmentService
from app.services.transit import TransitService
from app.services.waybill import WaybillService
from app.store import _txn_ctx, store


def load(module):
    return json.loads(json.dumps(SEED_ROWS[module], ensure_ascii=False))


class TransitStayTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self.tmp.name) / "test.sqlite3")
        _txn_ctx.set(None)
        store.path = Path(self.db_path)
        store.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(store.connect()) as db, db:
            db.execute("DROP TABLE IF EXISTS modules")
            db.execute("CREATE TABLE IF NOT EXISTS modules (name TEXT PRIMARY KEY, records TEXT NOT NULL)")
            db.executemany(
                "INSERT OR IGNORE INTO modules VALUES (?,?)",
                [(name, json.dumps(rows, ensure_ascii=False)) for name, rows in SEED_ROWS.items()],
            )
        self.transit = TransitService()
        self.route = RouteService()

    def tearDown(self):
        _txn_ctx.set(None)
        self.tmp.cleanup()

    # ── 场景搭建 ──

    def build_trip(self):
        """搭建同一趟车：上海→武汉，08:00 到转运站，次日 10:00 为已确认卸货预约。"""
        shipment, _ = ShipmentService().create_entry({
            "货物品名": "钢材", "起运地": "上海", "目的地": "武汉",
            "要求到达日期": "2026-12-10",
        })
        ShipmentService().run_action(shipment["id"], "发布需求")
        dispatch, _ = DispatchService().create_entry({
            "承运商": "快捷货运", "分配运单": str(shipment["id"]),
            "车辆编号": "沪A12345", "发车时间": "2026-12-01 07:00",
        })
        DispatchService().run_action(dispatch["id"], "下发调度")
        waybill = next(
            wb for wb in store.rows("waybill") if wb.get("调度单号") == str(dispatch["id"])
        )
        route = self.route.get_route_info("上海", "武汉")
        self.assertIsNotNone(route)
        return waybill, route

    def sits(self, waybill, *, arrive, leave=None, node="中转站", booking=None, extra=None):
        payload = {
            "关联运单": str(waybill["id"]), "节点": node,
            "到达时间": arrive, "下一站到达": "2026-12-02 09:55",
        }
        if leave:
            payload["离站时间"] = leave
        if booking:
            payload["卸货预约"] = booking
        payload.update(extra or {})
        entry, _ = self.transit.create_entry(payload)
        return entry

    # ── 上限版本 ──

    def test_arrival_pins_old_limit_and_new_version_keeps_confirmed_promise(self):
        waybill, route = self.build_trip()
        entry = self.sits(waybill, arrive="2026-12-02 08:00", booking="2026-12-03 10:00")
        self.assertEqual(entry["适用上限分钟"], 60)
        self.assertEqual(entry["上限版本"], "v1@2026-10-01 00:00")
        self.assertEqual(entry["原卸货预约"], "2026-12-03 10:00")
        self.assertEqual(entry["可承诺到货"], "2026-12-03 10:00")

        self.route.publish_stay_limit(route["id"], 90, datetime(2026, 12, 2, 8, 45))
        late = self.sits(
            waybill, arrive="2026-12-02 08:00", leave="2026-12-02 09:20",
            booking="2026-12-03 10:00",
        )
        # 同一次停留仍取到达时生效的 60 分钟，不因 08:45 的新版本漂移
        self.assertEqual(late["适用上限分钟"], 60)
        self.assertEqual(late["实际停留分钟"], 80)
        self.assertEqual(late["超限分钟"], 20)
        # 已对外确认的旧承诺保留且可复核
        self.assertEqual(store.find("waybill", waybill["id"])["原卸货预约"], "2026-12-03 10:00")

    # ── 补报去重 ──

    def test_repeat_departure_report_does_not_double_count(self):
        waybill, route = self.build_trip()
        self.route.publish_stay_limit(route["id"], 90, datetime(2026, 12, 2, 8, 45))
        first = self.sits(waybill, arrive="2026-12-02 08:00", leave="2026-12-02 09:20",
                         booking="2026-12-03 10:00")
        first_id = first["id"]
        self.transit.run_action(first_id, "登记中转")
        for _ in range(2):
            again = self.sits(waybill, arrive="2026-12-02 08:00", leave="2026-12-02 09:20",
                              booking="2026-12-03 10:00")
            self.assertEqual(again["实际停留分钟"], 80)
            self.assertEqual(again["异常编号"], first["异常编号"])
            self.transit.run_action(again["id"], "确认离站")
        # 补报者与原单共用同一异常编号，运单不新增承诺变更
        changes = store.find("waybill", waybill["id"])["承诺变更"]
        self.assertEqual(len(changes), 1)
        self.assertEqual(changes[0]["异常编号"], first["异常编号"])

    def test_no_departure_means_stay_not_finished(self):
        waybill, route = self.build_trip()
        entry = self.sits(waybill, arrive="2026-12-02 08:00", booking="2026-12-03 10:00")
        self.run_departure_without_time(entry)
        stored = store.find("transit", entry["id"])
        self.assertIsNone(stored["实际停留分钟"])
        self.assertIsNone(stored["超限分钟"])
        self.assertEqual(stored["异常编号"], "")

    def run_departure_without_time(self, entry):
        # 直接写一个缺少离站时间的记录再尝试确认离站
        entry["离站时间"] = ""
        result, msg = self.transit.run_action(entry["id"], "确认离站")
        self.assertIsNone(result)
        self.assertIn("离站", msg)

    # ── 迟到事件不倒退 ──

    def test_late_upstream_node_does_not_regress_confirmed_next_arrival(self):
        waybill, route = self.build_trip()
        from app.services.tracking import TrackingService
        tracking = TrackingService()
        next_node, _ = tracking.create_entry({
            "关联运单": str(waybill["id"]), "当前坐标": "下一仓",
            "到达时间": "2026-12-02 09:55",
        })
        tracking.run_action(next_node["id"], "上报位置")
        late, _ = tracking.create_entry({
            "关联运单": str(waybill["id"]), "当前坐标": "中转站",
            "到达时间": "2026-12-02 08:00",
        })
        tracking.run_action(late["id"], "上报位置")
        self.assertEqual(store.find("waybill", waybill["id"])["预计到达"], "2026-12-03 09:55")

    # ── 改约与调度确认 ──

    def test_over_limit_vehicle_moves_to_1015_and_needs_dispatch_confirmation(self):
        waybill, route = self.build_trip()
        entry = self.sits(waybill, arrive="2026-12-02 08:00", booking="2026-12-03 10:00")
        self.assertEqual(entry["超限分钟"], None)
        self.transit.run_action(entry["id"], "登记中转")

        self.route.publish_stay_limit(route["id"], 90, datetime(2026, 12, 2, 8, 45))
        leave = self.sits(waybill, arrive="2026-12-02 08:00", leave="2026-12-02 09:20",
                          booking="2026-12-03 10:00")
        self.transit.run_action(leave["id"], "登记中转")
        self.assertEqual(leave["承诺状态"], "已超限待改约")
        self.assertEqual(leave["候补卸货时段"], "2026-12-03 10:15")

        # 原 10:00 承诺保留，调度确认备选 10:15
        rejected, msg = self.transit.run_action(leave["id"], "改约卸货时间")
        self.assertIsNotNone(rejected)
        self.assertEqual(store.find("transit", leave["id"])["卸货预约"], "2026-12-03 10:15")
        self.assertEqual(store.find("waybill", waybill["id"])["原卸货预约"], "2026-12-03 10:00")
        changes = store.find("waybill", waybill["id"])["承诺变更"]
        self.assertEqual(changes[0]["待调度确认"], False)
        self.assertEqual(changes[0]["调度已确认"], True)

    def test_under_limit_vehicle_keeps_original_booking(self):
        waybill, route = self.build_trip()
        self.route.publish_stay_limit(route["id"], 90, datetime(2026, 12, 2, 8, 45))
        entry = self.sits(waybill, arrive="2026-12-02 08:00", leave="2026-12-02 08:50",
                          booking="2026-12-03 10:00")
        # 8:00 到达仍锁 60 分钟；50 分钟停留未超限
        self.assertEqual(entry["适用上限分钟"], 60)
        self.assertEqual(entry["上限版本"], "v1@2026-10-01 00:00")
        self.assertEqual(entry["超限分钟"], 0)
        self.assertEqual(entry["承诺状态"], "按原约定")
        self.transit.run_action(entry["id"], "登记中转")
        result, msg = self.transit.run_action(entry["id"], "改约卸货时间")
        self.assertIsNone(result)
        self.assertIn("未超限", msg)

    def test_rebooking_needs_dispatch_again(self):
        waybill, route = self.build_trip()
        entry = self.sits(waybill, arrive="2026-12-02 08:00", leave="2026-12-02 09:20",
                          booking="2026-12-03 10:00")
        self.transit.run_action(entry["id"], "登记中转")
        self.transit.run_action(entry["id"], "确认改约卸货时间")
        again, msg = self.transit.run_action(entry["id"], "确认改约卸货时间")
        self.assertIsNone(again)
        self.assertIn("已经改约", msg)

    # ── 两场预约的调度尝试 ──

    def test_dispatch_can_only_confirm_the_alternative_slot(self):
        waybill, route = self.build_trip()
        # 08:00 到达，先按 60 分钟标准登记
        entry = self.sits(waybill, arrive="2026-12-02 08:00", booking="2026-12-03 10:00")
        self.transit.run_action(entry["id"], "登记中转")
        # 08:45 线路发布 90 分钟；09:20 实际离站，补报两次
        self.route.publish_stay_limit(route["id"], 90, datetime(2026, 12, 2, 8, 45))
        for _ in range(2):
            self.sits(waybill, arrive="2026-12-02 08:00", leave="2026-12-02 09:20",
                      booking="2026-12-03 10:00")
        leave = self.transit.get_entry(entry["id"])
        self.transit.run_action(leave["id"], "确认离站")
        # 实际停留 80 分钟，按到达时 60 分钟标准判定超限 20 分钟，只产生一次异常
        self.assertEqual(leave["适用上限分钟"], 60)
        self.assertEqual(leave["超限分钟"], 20)
        self.assertEqual(leave["承诺状态"], "已超限待改约")
        self.assertEqual(leave["候补卸货时段"], "2026-12-03 10:15")

        # 调度尝试确认原 10:00 预约：不允许；原承诺保留仅作复核
        blocked, msg = self.transit.run_action(entry["id"], "确认原卸货预约")
        self.assertIsNone(blocked)
        self.assertIn("改约", msg)
        # 备选 10:15 可由调度另行确认
        booked, msg = self.transit.run_action(entry["id"], "确认改约卸货时间")
        self.assertIsNotNone(booked)
        stored = store.find("waybill", waybill["id"])
        self.assertEqual(stored["卸货预约"], "2026-12-03 10:15")
        self.assertEqual(stored["原卸货预约"], "2026-12-03 10:00")
        self.assertEqual(stored["承诺规则"], "v1@2026-10-01 00:00")
        self.assertEqual(leave["异常编号"], stored["承诺变更"][0]["异常编号"])
        self.assertEqual(len(stored["承诺变更"]), 1)

    # ── 可复核 ──

    def test_waybill_carries_reviewable_rule_and_eta(self):
        waybill, route = self.build_trip()
        entry = self.sits(waybill, arrive="2026-12-02 08:00", leave="2026-12-02 09:20",
                          booking="2026-12-03 10:00")
        self.transit.run_action(entry["id"], "登记中转")
        stored = store.find("waybill", waybill["id"])
        self.assertEqual(stored["中转预计单"], entry["id"])
        self.assertEqual(stored["承诺规则"], "v1@2026-10-01 00:00")
        self.assertEqual(stored["承诺到货"], "2026-12-03 10:15")
        self.assertTrue(stored["abnormal"])


if __name__ == "__main__":
    unittest.main()
