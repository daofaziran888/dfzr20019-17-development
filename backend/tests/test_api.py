"""Verify the same contracts served by uvicorn, using an isolated registry and queue."""

import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from app.dispatch_feature import (
    Delivery,
    Lease,
    Receipt,
    acknowledge,
    claim,
    enqueue,
    jobs,
)
import app.handover_feature as handover
from app.handover_feature import ExportPayload, ReviewPayload
from app.intake_fields import PAYLOADS
from fastapi import HTTPException, Response
from pydantic import ValidationError


class DispatchTests(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(
            patch.dict(os.environ, {"DISPATCH_DB": str(Path(temp) / "deliveries.db")})
        )

    def test_acknowledgement_and_replay(self):
        delivery = Delivery(reference="example", message="检查回执")
        original = enqueue(delivery)
        lease = claim(Lease(worker="one"))
        self.assertEqual(lease["id"], original["id"])
        with self.assertRaises(HTTPException) as error:
            acknowledge(original["id"], Receipt(token="stale"))
        self.assertEqual(error.exception.status_code, 409)
        acknowledge(original["id"], Receipt(token=lease["token"]))
        self.assertEqual(enqueue(delivery)["state"], "已完成")
        self.assertEqual(len(jobs()), 1)

    def test_field_contracts_match_openapi(self):
        for key, model in PAYLOADS.items():
            with self.subTest(key=key):
                schema = model.model_json_schema()
                values = {field: "记录" for field in schema["required"]}
                self.assertEqual(
                    model(**values).model_dump(by_alias=True, exclude_none=True), values
                )
                with self.assertRaises(ValidationError):
                    model(**(values | {"未知字段": "无效"}))
                with self.assertRaises(ValidationError):
                    model()


class FakeStore:
    """按模块返回内存行，模拟统计快照与异常事件的当前台账。"""

    def __init__(self, stats, anomalies):
        self.data = {"stats": stats, "anomaly_detect": anomalies}

    def rows(self, module):
        return self.data[module]

    def find(self, module, entry_id):
        return next((row for row in self.data[module] if row["id"] == entry_id), None)


def snapshot(entry_id, code, period, status, anomaly_count, version="口径V1"):
    return {
        "id": entry_id,
        "status": status,
        "pending": status != "已确认",
        "abnormal": False,
        "统计时段": period,
        "接收读数": "1200",
        "异常批数": anomaly_count,
        "投递成功率": "99.1%",
        "登记编号": code,
        "负责人": "分析员",
        "生效版本": version,
        "备注说明": "",
    }


def anomaly(entry_id, code, period, status, note="原始处理", deviation="1.2mm"):
    return {
        "id": entry_id,
        "status": status,
        "pending": status != "已确认",
        "abnormal": False,
        "批次编号": code,
        "异常类型": "位移超限",
        "偏离阈值": deviation,
        "发生时段": period,
        "登记编号": code,
        "负责人": "检测员",
        "生效版本": "口径V1",
        "备注说明": note,
    }


class HandoverTests(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(
            patch.dict(os.environ, {"HANDOVER_DB": str(Path(temp) / "handover.db")})
        )
        self.stats = [
            snapshot(1, "STAT-0001", "2026-09-01", "已确认", "2"),
            snapshot(2, "STAT-0002", "2026-09-02", "待确认", "1"),
            snapshot(3, "STAT-0003", "2026-09-03", "已确认", "0"),
            snapshot(4, "STAT-0004", "2026-09-04", "已确认", "3"),
            snapshot(5, "STAT-0005", "2026-09-05", "已确认", "1"),
            snapshot(6, "STAT-0006", "2026-09-06", "已确认", "1"),
        ]
        self.anomalies = [
            anomaly(31, "A31", "2026-09-01", "已确认"),
            anomaly(32, "A32", "2026-09-01", "已确认"),
            anomaly(33, "A33", "2026-09-02", "待确认"),
            anomaly(51, "A51", "2026-09-05", "已确认"),
            anomaly(52, "A52", "2026-09-05", "待确认"),
            anomaly(61, "A31", "2026-09-06", "已确认"),
        ]
        fake = FakeStore(self.stats, self.anomalies)
        self.enterContext(patch.object(handover, "store", fake))

    def export(self, ids):
        return handover.export_package(
            ExportPayload(snapshot_ids=ids, exported_by="分析员")
        )

    def review(self, package_no, event_no):
        return handover.open_review(
            package_no,
            ReviewPayload(event_no=event_no, applicant="接班人"),
            Response(),
        )

    def test_export_freezes_criteria_and_events(self):
        package = self.export([1])
        self.assertEqual(package["version"], 1)
        self.assertEqual(package["status"], "有效")
        period = package["periods"][0]
        self.assertEqual(period["时段状态"], "已确认")
        self.assertEqual(period["计数口径"]["异常批数"], 2)
        self.assertEqual(period["计数口径"]["生效版本"], "口径V1")
        self.assertEqual(
            [event["event_no"] for event in period["events"]], ["A31", "A32"]
        )
        reread = handover.get_package(package["package_no"])
        self.assertEqual(reread["periods"][0]["计数口径"], period["计数口径"])

    def test_pending_period_never_shown_as_zero(self):
        pending = self.export([2])["periods"][0]
        self.assertEqual(pending["时段状态"], "待补证")
        self.assertIsNone(pending["计数口径"]["异常批数"])
        self.assertEqual(pending["events"], [])
        clean = self.export([3])["periods"][0]
        self.assertEqual(clean["时段状态"], "无异常")
        self.assertEqual(clean["计数口径"]["异常批数"], 0)
        partial = self.export([5])["periods"][0]
        self.assertEqual(partial["时段状态"], "部分待补证")
        self.assertEqual(partial["待补证事件数"], 1)
        self.assertEqual(partial["待补证事件"], ["A52"])

    def test_count_must_match_same_confirmation(self):
        with self.assertRaises(HTTPException) as error:
            self.export([4])
        self.assertEqual(error.exception.status_code, 409)
        self.assertIn("同次确认", error.exception.detail)

    def test_review_idempotent_and_package_scoped(self):
        first = self.export([1])
        second = self.export([6])
        opened = self.review(first["package_no"], "A31")
        self.assertFalse(opened["deduplicated"])
        review_no = opened["review"]["review_no"]
        again = self.review(first["package_no"], "A31")
        self.assertTrue(again["deduplicated"])
        self.assertEqual(again["review"]["review_no"], review_no)
        other = self.review(second["package_no"], "A31")
        self.assertNotEqual(other["review"]["review_no"], review_no)
        self.assertEqual(other["review"]["证据"]["id"], 61)
        with self.assertRaises(HTTPException) as error:
            self.review(first["package_no"], "A99")
        self.assertEqual(error.exception.status_code, 409)

    def test_correction_flow_preserves_both_versions(self):
        v1 = self.export([1])
        self.anomalies[0]["备注说明"] = "更正后处理"
        self.anomalies[0]["偏离阈值"] = "0.8mm"
        v2 = self.export([1])
        self.assertEqual(v2["version"], 2)
        self.assertEqual(v2["corrections"]["A31"]["类型"], "事实更正")
        self.assertEqual(handover.get_package(v1["package_no"])["status"], "已被更正")
        self.assertEqual(handover.get_package(v2["package_no"])["status"], "有效")

        entry = handover.event_entry(v1["package_no"], "A31")
        self.assertEqual(entry["证据"]["备注说明"], "原始处理")
        self.assertEqual(entry["review_path"], "对照更正申请")
        self.assertEqual(entry["correction"]["package_no"], v2["package_no"])

        with self.assertRaises(HTTPException) as error:
            self.review(v1["package_no"], "A31")
        self.assertEqual(error.exception.status_code, 409)
        self.assertEqual(error.exception.detail["review_path"], "对照更正申请")
        self.assertEqual(error.exception.detail["证据"]["备注说明"], "原始处理")

        response = Response()
        request = handover.file_correction_request(
            v1["package_no"],
            ReviewPayload(event_no="A31", applicant="接班人"),
            response,
        )
        self.assertEqual(response.status_code, 201)
        self.assertEqual(request["correction_request"]["原案证据"]["备注说明"], "原始处理")
        self.assertEqual(request["correction_request"]["更正证据"]["备注说明"], "更正后处理")
        duplicate = handover.file_correction_request(
            v1["package_no"],
            ReviewPayload(event_no="A31", applicant="接班人"),
            Response(),
        )
        self.assertEqual(
            duplicate["correction_request"]["request_no"],
            request["correction_request"]["request_no"],
        )

        latest = self.review(v2["package_no"], "A31")
        self.assertEqual(latest["review"]["kind"], "原案复查")
        self.assertEqual(latest["review"]["证据"]["备注说明"], "更正后处理")

        reread_v1 = handover.get_package(v1["package_no"])
        self.assertEqual(
            reread_v1["periods"][0]["events"][0]["证据"]["备注说明"], "原始处理"
        )
        with self.assertRaises(HTTPException) as error:
            handover.file_correction_request(
                v2["package_no"],
                ReviewPayload(event_no="A31", applicant="接班人"),
                Response(),
            )
        self.assertEqual(error.exception.status_code, 409)
