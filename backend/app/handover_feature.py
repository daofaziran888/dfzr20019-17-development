"""可复查的统计交接包：导出时冻结计数口径与事件证据，复查与对照更正按包号受理。

- 分析员选中统计时段导出交接包，包内计数与事件清单取自同一次确认；
- 已导出的交接包可回读原口径，后续更正只产生新版本，旧包证据不被覆盖；
- 复查只对包内事件开放，同一事件在同一包号下重复提交返回原复查号；
- 时段分为「无异常 / 已确认 / 部分待补证 / 待补证」，待补证时段异常计数为空而非 0；
- 旧包事件存在有效更正时，复查入口仍提供旧包证据，并要求先办对照更正申请。
"""
from __future__ import annotations

from contextlib import contextmanager
import json
import os
from pathlib import Path
import sqlite3
import time

from fastapi import APIRouter, HTTPException, Response
from pydantic import BaseModel, Field

from app.store import store

router = APIRouter(prefix="/api/handover", tags=["统计交接包"])

CONFIRMED = "已确认"
PENDING_STATUS = ("草稿", "待确认")
# 时段状态：无异常 / 已确认 / 部分待补证 / 待补证
NO_ANOMALY = "无异常"
PARTIAL_PENDING = "部分待补证"
PENDING_EVIDENCE = "待补证"
# 只有这些时段状态来自已确认统计，其事件差异才构成有效更正
COUNTED_PERIOD_STATUS = (CONFIRMED, NO_ANOMALY, PARTIAL_PENDING)


class ExportPayload(BaseModel):
    snapshot_ids: list[int] = Field(min_length=1)
    exported_by: str = Field(min_length=1, max_length=100)


class ReviewPayload(BaseModel):
    event_no: str = Field(min_length=1, max_length=100)
    applicant: str = Field(min_length=1, max_length=100)


@contextmanager
def database():
    path = Path(os.environ.get("HANDOVER_DB", "runtime/handover.sqlite3"))
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        with conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS packages (package_no TEXT PRIMARY KEY, series_no TEXT NOT NULL, series_key TEXT NOT NULL, version INTEGER NOT NULL, exported_by TEXT NOT NULL, exported_at REAL NOT NULL, payload TEXT NOT NULL)"
            )
            conn.execute(
                "CREATE TABLE IF NOT EXISTS reviews (review_no TEXT PRIMARY KEY, package_no TEXT NOT NULL, event_no TEXT NOT NULL, applicant TEXT NOT NULL, created_at REAL NOT NULL, payload TEXT NOT NULL, UNIQUE(package_no, event_no))"
            )
            conn.execute(
                "CREATE TABLE IF NOT EXISTS correction_requests (request_no TEXT PRIMARY KEY, package_no TEXT NOT NULL, event_no TEXT NOT NULL, applicant TEXT NOT NULL, created_at REAL NOT NULL, payload TEXT NOT NULL, UNIQUE(package_no, event_no))"
            )
            conn.execute(
                "CREATE TABLE IF NOT EXISTS counters (name TEXT PRIMARY KEY, value INTEGER NOT NULL)"
            )
            conn.execute("BEGIN IMMEDIATE")
            yield conn
    finally:
        conn.close()


def next_no(conn, name, prefix):
    conn.execute("INSERT OR IGNORE INTO counters(name, value) VALUES (?, 0)", (name,))
    conn.execute("UPDATE counters SET value = value + 1 WHERE name=?", (name,))
    row = conn.execute("SELECT value FROM counters WHERE name=?", (name,)).fetchone()
    return f"{prefix}-{row['value']:04d}"


def load_package(conn, package_no):
    row = conn.execute(
        "SELECT * FROM packages WHERE package_no=?", (package_no,)
    ).fetchone()
    if row is None:
        raise HTTPException(404, f"交接包 {package_no} 不存在")
    return row


def decorate(conn, row):
    """拼出交接包对外视图；有效/已换版/已被更正由序列内更新的版本推导，旧包内容不改写。"""
    package = json.loads(row["payload"])
    newer = conn.execute(
        "SELECT package_no, payload FROM packages WHERE series_no=? AND version>? ORDER BY version",
        (row["series_no"], row["version"]),
    ).fetchall()
    corrected = any(json.loads(item["payload"]).get("corrections") for item in newer)
    package["status"] = "已被更正" if corrected else ("已换版" if newer else "有效")
    package["superseded_by"] = newer[-1]["package_no"] if newer else None
    return package


def event_no_of(row):
    return str(row.get("登记编号") or f"ANOM-ID{row.get('id')}")


def freeze_event(row):
    return {
        "event_no": event_no_of(row),
        "anomaly_id": row.get("id"),
        "证据": dict(row),
    }


def build_period(snapshot_id):
    """按统计快照当前确认状态冻结一个时段；计数与事件清单必须对应同次确认。"""
    snap = store.find("stats", snapshot_id)
    if snap is None:
        raise HTTPException(404, f"统计快照 {snapshot_id} 不存在或已归档")
    period_name = str(snap.get("统计时段") or "")
    related = [
        row for row in store.rows("anomaly_detect")
        if str(row.get("发生时段") or "") == period_name
    ]
    confirmed = [row for row in related if row.get("status") == CONFIRMED]
    pending = [row for row in related if row.get("status") in PENDING_STATUS]
    base = {
        "snapshot_id": snap["id"],
        "登记编号": snap.get("登记编号"),
        "统计时段": snap.get("统计时段"),
        "负责人": snap.get("负责人"),
    }
    if snap.get("status") != CONFIRMED:
        # 统计仍待补证：计数留空，绝不显示为 0 起异常
        return {
            **base,
            "时段状态": PENDING_EVIDENCE,
            "计数口径": {
                "确认状态": snap.get("status"),
                "生效版本": snap.get("生效版本"),
                "接收读数": None,
                "异常批数": None,
                "投递成功率": None,
            },
            "待补证事件数": len(pending),
            "待补证事件": [event_no_of(row) for row in pending],
            "events": [],
        }
    raw = str(snap.get("异常批数") or "").strip()
    if not raw.isdigit():
        raise HTTPException(
            409,
            f"统计快照 {snap.get('登记编号')} 的异常批数「{raw}」不是有效计数，无法与事件清单对应同次确认",
        )
    declared = int(raw)
    if declared != len(confirmed):
        raise HTTPException(
            409,
            f"统计快照 {snap.get('登记编号')} 登记异常批数 {declared} 起，同次确认的异常事件为 "
            f"{len(confirmed)} 起，计数与事件清单必须对应同次确认",
        )
    if pending:
        status = PARTIAL_PENDING
    elif declared == 0:
        status = NO_ANOMALY
    else:
        status = CONFIRMED
    return {
        **base,
        "时段状态": status,
        "计数口径": {
            "确认状态": snap.get("status"),
            "生效版本": snap.get("生效版本"),
            "接收读数": snap.get("接收读数"),
            "异常批数": declared,
            "投递成功率": snap.get("投递成功率"),
        },
        "待补证事件数": len(pending),
        "待补证事件": [event_no_of(row) for row in pending],
        "events": [freeze_event(row) for row in confirmed],
    }


def counted_events(periods):
    events = {}
    for period in periods:
        if period["时段状态"] in COUNTED_PERIOD_STATUS:
            for event in period["events"]:
                events[event["event_no"]] = event
    return events


def compute_corrections(previous_row, new_periods):
    """对比上一版本，找出本版本中带有效更正的事件；待补证时段不参与 diff。"""
    previous = json.loads(previous_row["payload"])
    old_events = counted_events(previous["periods"])
    new_events = counted_events(new_periods)
    corrections = {}
    for event_no, new_event in new_events.items():
        old_event = old_events.get(event_no)
        if old_event is None:
            corrections[event_no] = {
                "类型": "新增",
                "原包": previous["package_no"],
                "原证据": None,
                "更正证据": new_event["证据"],
            }
        elif old_event["证据"] != new_event["证据"]:
            corrections[event_no] = {
                "类型": "事实更正",
                "原包": previous["package_no"],
                "原证据": old_event["证据"],
                "更正证据": new_event["证据"],
            }
    for event_no, old_event in old_events.items():
        if event_no not in new_events:
            corrections[event_no] = {
                "类型": "移除",
                "原包": previous["package_no"],
                "原证据": old_event["证据"],
                "更正证据": None,
            }
    return corrections


def locate_event(package, event_no):
    for period in package["periods"]:
        for event in period["events"]:
            if event["event_no"] == event_no:
                return period, event
    return None, None


def find_correction(conn, row, event_no):
    """在序列内比本包更新的版本中，找该事件的第一条有效更正。"""
    newer = conn.execute(
        "SELECT package_no, version, payload FROM packages WHERE series_no=? AND version>? ORDER BY version",
        (row["series_no"], row["version"]),
    ).fetchall()
    for item in newer:
        correction = json.loads(item["payload"]).get("corrections", {}).get(event_no)
        if correction:
            return {**correction, "package_no": item["package_no"], "version": item["version"]}
    return None


def fetch_review(conn, package_no, event_no):
    row = conn.execute(
        "SELECT payload FROM reviews WHERE package_no=? AND event_no=?",
        (package_no, event_no),
    ).fetchone()
    return json.loads(row["payload"]) if row else None


def fetch_request(conn, package_no, event_no):
    row = conn.execute(
        "SELECT payload FROM correction_requests WHERE package_no=? AND event_no=?",
        (package_no, event_no),
    ).fetchone()
    return json.loads(row["payload"]) if row else None


@router.post("/packages", status_code=201)
def export_package(payload: ExportPayload):
    """导出交接包：冻结所选时段的计数口径与事件证据，同序列再次导出自动升版本。"""
    snapshot_ids = list(dict.fromkeys(payload.snapshot_ids))
    periods = [build_period(snapshot_id) for snapshot_id in snapshot_ids]
    series_key = "|".join(sorted(str(period["登记编号"]) for period in periods))
    with database() as conn:
        previous = conn.execute(
            "SELECT * FROM packages WHERE series_key=? ORDER BY version DESC LIMIT 1",
            (series_key,),
        ).fetchone()
        corrections = compute_corrections(previous, periods) if previous else {}
        series_no = previous["series_no"] if previous else next_no(conn, "series", "HOS")
        version = previous["version"] + 1 if previous else 1
        package_no = next_no(conn, "package", "HO")
        package = {
            "package_no": package_no,
            "series_no": series_no,
            "version": version,
            "exported_by": payload.exported_by,
            "exported_at": time.time(),
            "periods": periods,
            "corrections": corrections,
        }
        conn.execute(
            "INSERT INTO packages(package_no, series_no, series_key, version, exported_by, exported_at, payload) VALUES (?,?,?,?,?,?,?)",
            (
                package_no,
                series_no,
                series_key,
                version,
                payload.exported_by,
                package["exported_at"],
                json.dumps(package, ensure_ascii=False),
            ),
        )
        return decorate(conn, load_package(conn, package_no))


@router.get("/packages")
def list_packages():
    with database() as conn:
        rows = conn.execute(
            "SELECT * FROM packages ORDER BY series_no, version"
        ).fetchall()
        items = []
        for row in rows:
            package = decorate(conn, row)
            items.append({
                "package_no": package["package_no"],
                "series_no": package["series_no"],
                "version": package["version"],
                "status": package["status"],
                "superseded_by": package["superseded_by"],
                "exported_by": package["exported_by"],
                "exported_at": package["exported_at"],
                "时段": [
                    {
                        "登记编号": period["登记编号"],
                        "统计时段": period["统计时段"],
                        "时段状态": period["时段状态"],
                    }
                    for period in package["periods"]
                ],
                "事件数": sum(len(period["events"]) for period in package["periods"]),
                "更正数": len(package["corrections"]),
            })
        return {"items": items, "total": len(items)}


@router.get("/packages/{package_no}")
def get_package(package_no: str):
    """回读交接包：计数口径与事件清单保持导出当时的内容，不随后续更正改变。"""
    with database() as conn:
        return decorate(conn, load_package(conn, package_no))


@router.get("/packages/{package_no}/export")
def download_package(package_no: str):
    """下载交接包 JSON 文件，供值守人存档交接。"""
    with database() as conn:
        package = decorate(conn, load_package(conn, package_no))
    return Response(
        content=json.dumps(package, ensure_ascii=False, indent=2),
        media_type="application/json",
        headers={"Content-Disposition": f'attachment; filename="{package_no}.json"'},
    )


@router.get("/packages/{package_no}/events/{event_no}")
def event_entry(package_no: str, event_no: str):
    """复查入口：返回包内事件的当时证据与原计数口径，并明确可开原案复查还是须先办对照更正申请。"""
    with database() as conn:
        row = load_package(conn, package_no)
        package = decorate(conn, row)
        period, event = locate_event(package, event_no)
        if event is None:
            raise HTTPException(
                404, f"事件 {event_no} 不在交接包 {package_no} 的事件清单内，只允许包内事件开复查"
            )
        correction = find_correction(conn, row, event_no)
        return {
            "package_no": package_no,
            "series_no": package["series_no"],
            "version": package["version"],
            "package_status": package["status"],
            "event_no": event_no,
            "统计时段": period["统计时段"],
            "时段状态": period["时段状态"],
            "计数口径": period["计数口径"],
            "证据": event["证据"],
            "correction": correction,
            "review_path": "对照更正申请" if correction else "原案复查",
            "review": fetch_review(conn, package_no, event_no),
            "correction_request": fetch_request(conn, package_no, event_no),
        }


@router.post("/packages/{package_no}/reviews", status_code=201)
def open_review(package_no: str, payload: ReviewPayload, response: Response):
    """受理下一班复查：仅限包内事件；重复提交同一事件和包号返回原复查号。"""
    with database() as conn:
        row = load_package(conn, package_no)
        package = decorate(conn, row)
        period, event = locate_event(package, payload.event_no)
        if event is None:
            raise HTTPException(
                409,
                f"事件 {payload.event_no} 不在交接包 {package_no} 的事件清单内，只允许包内事件开复查",
            )
        existing = fetch_review(conn, package_no, payload.event_no)
        if existing:
            response.status_code = 200
            return {
                "ok": True,
                "message": f"复查已存在，返回原复查号 {existing['review_no']}",
                "review": existing,
                "deduplicated": True,
            }
        correction = find_correction(conn, row, payload.event_no)
        if correction:
            raise HTTPException(
                409,
                detail={
                    "message": f"事件 {payload.event_no} 在交接包 {correction['package_no']}"
                    f"（V{correction['version']}）已有有效更正，须先办理对照更正申请",
                    "review_path": "对照更正申请",
                    "correction_package_no": correction["package_no"],
                    "计数口径": period["计数口径"],
                    "证据": event["证据"],
                },
            )
        review_no = next_no(conn, "review", "RV")
        review = {
            "review_no": review_no,
            "package_no": package_no,
            "series_no": package["series_no"],
            "version": package["version"],
            "event_no": payload.event_no,
            "受理模块": "anomaly_detect",
            "受理方式": "包内证据",
            "kind": "原案复查",
            "applicant": payload.applicant,
            "统计时段": period["统计时段"],
            "计数口径": period["计数口径"],
            "证据": event["证据"],
            "created_at": time.time(),
        }
        conn.execute(
            "INSERT INTO reviews(review_no, package_no, event_no, applicant, created_at, payload) VALUES (?,?,?,?,?,?)",
            (
                review_no,
                package_no,
                payload.event_no,
                payload.applicant,
                review["created_at"],
                json.dumps(review, ensure_ascii=False),
            ),
        )
        response.status_code = 201
        return {
            "ok": True,
            "message": f"复查 {review_no} 已受理",
            "review": review,
            "deduplicated": False,
        }


@router.get("/packages/{package_no}/reviews")
def list_reviews(package_no: str):
    with database() as conn:
        load_package(conn, package_no)
        rows = conn.execute(
            "SELECT payload FROM reviews WHERE package_no=? ORDER BY created_at, review_no",
            (package_no,),
        ).fetchall()
        items = [json.loads(row["payload"]) for row in rows]
        return {"items": items, "total": len(items)}


@router.get("/reviews/{review_no}")
def get_review(review_no: str):
    with database() as conn:
        row = conn.execute(
            "SELECT payload FROM reviews WHERE review_no=?", (review_no,)
        ).fetchone()
        if row is None:
            raise HTTPException(404, f"复查 {review_no} 不存在")
        return json.loads(row["payload"])


@router.post("/packages/{package_no}/correction-requests", status_code=201)
def file_correction_request(package_no: str, payload: ReviewPayload, response: Response):
    """对照更正申请：旧包事件存在有效更正时先办此申请，原案证据与更正证据一并留存、互不覆盖。"""
    with database() as conn:
        row = load_package(conn, package_no)
        package = decorate(conn, row)
        period, event = locate_event(package, payload.event_no)
        if event is None:
            raise HTTPException(
                409,
                f"事件 {payload.event_no} 不在交接包 {package_no} 的事件清单内，只允许包内事件开复查",
            )
        existing = fetch_request(conn, package_no, payload.event_no)
        if existing:
            response.status_code = 200
            return {
                "ok": True,
                "message": f"对照更正申请已存在，返回原申请号 {existing['request_no']}",
                "correction_request": existing,
                "deduplicated": True,
            }
        correction = find_correction(conn, row, payload.event_no)
        if correction is None:
            raise HTTPException(
                409,
                f"事件 {payload.event_no} 在更新的交接包中没有有效更正，可直接开原案复查，无需对照更正申请",
            )
        request_no = next_no(conn, "correction", "CR")
        request = {
            "request_no": request_no,
            "package_no": package_no,
            "series_no": package["series_no"],
            "version": package["version"],
            "event_no": payload.event_no,
            "applicant": payload.applicant,
            "correction_package_no": correction["package_no"],
            "correction_version": correction["version"],
            "更正类型": correction["类型"],
            "原计数口径": period["计数口径"],
            "原案证据": event["证据"],
            "更正证据": correction["更正证据"],
            "created_at": time.time(),
        }
        conn.execute(
            "INSERT INTO correction_requests(request_no, package_no, event_no, applicant, created_at, payload) VALUES (?,?,?,?,?,?)",
            (
                request_no,
                package_no,
                payload.event_no,
                payload.applicant,
                request["created_at"],
                json.dumps(request, ensure_ascii=False),
            ),
        )
        response.status_code = 201
        return {
            "ok": True,
            "message": f"对照更正申请 {request_no} 已登记",
            "correction_request": request,
            "deduplicated": False,
        }


@router.get("/packages/{package_no}/correction-requests")
def list_correction_requests(package_no: str):
    with database() as conn:
        load_package(conn, package_no)
        rows = conn.execute(
            "SELECT payload FROM correction_requests WHERE package_no=? ORDER BY created_at, request_no",
            (package_no,),
        ).fetchall()
        items = [json.loads(row["payload"]) for row in rows]
        return {"items": items, "total": len(items)}


@router.get("/correction-requests/{request_no}")
def get_correction_request(request_no: str):
    with database() as conn:
        row = conn.execute(
            "SELECT payload FROM correction_requests WHERE request_no=?", (request_no,)
        ).fetchone()
        if row is None:
            raise HTTPException(404, f"对照更正申请 {request_no} 不存在")
        return json.loads(row["payload"])
