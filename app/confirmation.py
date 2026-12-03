"""核销批次：按 UTC 月份 + 曲目生成冻结的带行号应报明细，并处理分次回执。

核心语义（与月结报表共用 ``reporting`` 的切段/分摊引擎）：

- 建批时用“当前权利表 + 当时已入库播出”跑一遍月结规则，把每个
  “分段 × 权利人”的正秒数分摊结果物化为一行（``batch_lines``），行号在批内稳定。
- 批次明细是**生成时快照**：之后补录播出、整份换权利表都不会改写行的应报秒数，
  核销（回执）永远对照建批时的行。
- 回执（receipt）携带客户端 ``receipt_id`` 与若干 ``{line_no, seconds}``，
  ``seconds`` 是“本次确认”的增量正整数秒；同一回执可分多次、对不同行提交。
- ``receipt_id`` 在批内是幂等键：原样重送只计一次（200 duplicate_ignored）；
  同号内容有变、行号不属于本批、或累计确认超过本行应报秒数时，
  整份回执在一个写事务内退回，任何已确认量都不变。
- 所有状态落在文件型 SQLite，服务重启后可继续核销。
"""

from __future__ import annotations

import sqlite3
import time
from dataclasses import dataclass, replace
from typing import Any

from .db import read_snapshot
from .reporting import (
    TrackNotFound,
    _fetch_rights,
    iter_allocated_segments,
)
from .timeutil import parse_month, utc_second_to_iso


class BatchNotFound(LookupError):
    """批次不存在。"""


class ReceiptRejected(ValueError):
    """回执整份退回；调用方映射为对应 HTTP 状态，且不得写入任何确认量。"""

    def __init__(self, detail: str, status_code: int = 422, reason: str = "receipt_rejected"):
        super().__init__(detail)
        self.detail = detail
        self.status_code = status_code
        self.reason = reason


@dataclass(frozen=True)
class LineDraft:
    line_no: int
    airing_id: int
    airing_no: str
    airing_start_s: int
    airing_end_s: int
    segment_start_s: int
    segment_end_s: int
    holder: str
    rights_entry_id: int | None
    share_bps: int
    due_seconds: int


@dataclass(frozen=True)
class BatchSnapshot:
    month: str
    month_start_s: int
    month_end_s: int
    track_id: int
    track_name: str
    rights_version: int | None
    lines: list[LineDraft]
    unclaimed_seconds: int
    deferred_seconds: int


# --------------------------------------------------------------------------- #
# 建批：生成快照
# --------------------------------------------------------------------------- #


def build_batch_snapshot(
    conn: sqlite3.Connection, month: str, track_id: int
) -> BatchSnapshot:
    """在一个读快照内跑月结规则，产出带稳定行号的明细草稿（尚未写库）。"""
    month_start_s, month_end_s, normalized_month = parse_month(month)

    with read_snapshot(conn):
        track = conn.execute(
            "SELECT id, name FROM tracks WHERE id = ?", (track_id,)
        ).fetchone()
        if track is None:
            raise TrackNotFound(f"曲目 {track_id} 不存在")
        rights_version, intervals = _fetch_rights(conn, track_id)
        airings = conn.execute(
            """
            SELECT id, airing_no, track_id, start_s, end_s
            FROM airings
            WHERE track_id = ? AND start_s < ? AND end_s > ?
            ORDER BY start_s, id
            """,
            (track_id, month_end_s, month_start_s),
        ).fetchall()

        drafts: list[LineDraft] = []
        unclaimed_total = 0
        deferred_total = 0
        for segment in iter_allocated_segments(
            airings, intervals, month_start_s, month_end_s
        ):
            if segment.deferred:
                deferred_total += segment.length
                continue
            unclaimed_total += segment.unclaimed
            # 每个分段的断点覆盖全部权利端点，故段内每个权利人至多一条生效条目；
            # allocate_segment 已把整秒按最大余数分到各权利人。
            for item in segment.active:
                seconds = segment.allocation.get(item.holder, 0)
                if seconds <= 0:
                    # 应报明细只列正秒数；0 秒行没有可确认额度，不具核销意义。
                    continue
                drafts.append(
                    LineDraft(
                        line_no=0,  # 排序后统一编号
                        airing_id=segment.airing_id,
                        airing_no=segment.airing_no,
                        airing_start_s=segment.airing_start_s,
                        airing_end_s=segment.airing_end_s,
                        segment_start_s=segment.start_s,
                        segment_end_s=segment.end_s,
                        holder=item.holder,
                        rights_entry_id=item.entry_id,
                        share_bps=item.share_bps,
                        due_seconds=seconds,
                    )
                )

    # 行号顺序确定可复现：播出时刻 → 播出 id → 分段起点 → 权利人 → 权利条目 id。
    drafts.sort(
        key=lambda line: (
            line.airing_start_s,
            line.airing_id,
            line.segment_start_s,
            line.holder,
            line.rights_entry_id if line.rights_entry_id is not None else 0,
        )
    )
    numbered = [replace(line, line_no=index + 1) for index, line in enumerate(drafts)]

    return BatchSnapshot(
        month=normalized_month,
        month_start_s=month_start_s,
        month_end_s=month_end_s,
        track_id=int(track["id"]),
        track_name=str(track["name"]),
        rights_version=rights_version,
        lines=numbered,
        unclaimed_seconds=unclaimed_total,
        deferred_seconds=deferred_total,
    )


def persist_batch(
    conn: sqlite3.Connection, snapshot: BatchSnapshot
) -> tuple[dict[str, Any], bool]:
    """在调用方的写事务内插入批次与行；同 (曲目, 月份) 已存在则返回旧批次。

    返回 (批次详情, 是否本次新建)。调用方负责事务提交/回滚。
    """
    existing = conn.execute(
        "SELECT id FROM confirmation_batches WHERE track_id = ? AND month = ?",
        (snapshot.track_id, snapshot.month),
    ).fetchone()
    if existing is not None:
        return fetch_batch_detail(conn, int(existing["id"])), False

    now = int(time.time())
    batch_no = f"B{snapshot.month.replace('-', '')}-T{snapshot.track_id}"
    due_total = sum(line.due_seconds for line in snapshot.lines)
    cursor = conn.execute(
        """
        INSERT INTO confirmation_batches (
            batch_no, track_id, month, month_start_s, month_end_s, rights_version,
            status, line_count, due_total_s, confirmed_total_s,
            unclaimed_total_s, deferred_total_s, created_at_s, generated_at_s
        ) VALUES (?, ?, ?, ?, ?, ?, 'open', ?, ?, 0, ?, ?, ?, ?)
        """,
        (
            batch_no,
            snapshot.track_id,
            snapshot.month,
            snapshot.month_start_s,
            snapshot.month_end_s,
            snapshot.rights_version,
            len(snapshot.lines),
            due_total,
            snapshot.unclaimed_seconds,
            snapshot.deferred_seconds,
            now,
            now,
        ),
    )
    batch_id = int(cursor.lastrowid)
    conn.executemany(
        """
        INSERT INTO batch_lines (
            batch_id, line_no, airing_id, airing_no,
            airing_start_s, airing_end_s, segment_start_s, segment_end_s,
            holder, rights_entry_id, share_bps, due_seconds, confirmed_seconds
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)
        """,
        [
            (
                batch_id,
                line.line_no,
                line.airing_id,
                line.airing_no,
                line.airing_start_s,
                line.airing_end_s,
                line.segment_start_s,
                line.segment_end_s,
                line.holder,
                line.rights_entry_id,
                line.share_bps,
                line.due_seconds,
            )
            for line in snapshot.lines
        ],
    )
    return fetch_batch_detail(conn, batch_id), True


# --------------------------------------------------------------------------- #
# 查询
# --------------------------------------------------------------------------- #


def _fetch_receipts(conn: sqlite3.Connection, batch_id: int) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT id, receipt_id, status, item_count, total_seconds, created_at_s
        FROM confirmation_receipts
        WHERE batch_id = ?
        ORDER BY id
        """,
        (batch_id,),
    ).fetchall()
    receipts: list[dict[str, Any]] = []
    for row in rows:
        items = conn.execute(
            """
            SELECT line_no, seconds
            FROM confirmation_receipt_items
            WHERE receipt_pk = ?
            ORDER BY line_no
            """,
            (row["id"],),
        ).fetchall()
        receipts.append(
            {
                "receipt_id": row["receipt_id"],
                "status": row["status"],
                "item_count": int(row["item_count"]),
                "total_seconds": int(row["total_seconds"]),
                "created_at_utc": utc_second_to_iso(int(row["created_at_s"])),
                "lines": [
                    {"line_no": int(item["line_no"]), "seconds": int(item["seconds"])}
                    for item in items
                ],
            }
        )
    return receipts


def _serialize_batch(conn: sqlite3.Connection, batch: sqlite3.Row) -> dict[str, Any]:
    line_rows = conn.execute(
        "SELECT * FROM batch_lines WHERE batch_id = ? ORDER BY line_no",
        (batch["id"],),
    ).fetchall()

    lines: list[dict[str, Any]] = []
    holder_agg: dict[str, dict[str, int]] = {}
    for row in line_rows:
        due = int(row["due_seconds"])
        confirmed = int(row["confirmed_seconds"])
        pending = due - confirmed
        segment_start_iso = utc_second_to_iso(int(row["segment_start_s"]))
        segment_end_iso = utc_second_to_iso(int(row["segment_end_s"]))
        lines.append(
            {
                "line_no": int(row["line_no"]),
                "airing_no": row["airing_no"],
                "airing_start": utc_second_to_iso(int(row["airing_start_s"])),
                "airing_end": utc_second_to_iso(int(row["airing_end_s"])),
                # 分段起止沿用月结报表字段名 start/end；另给 segment_* 别名便于对账。
                "start": segment_start_iso,
                "end": segment_end_iso,
                "segment_start": segment_start_iso,
                "segment_end": segment_end_iso,
                "holder": row["holder"],
                "share_bps": int(row["share_bps"]),
                "due_seconds": due,
                # billable_seconds 与月结报表的“应报秒数”命名保持一致。
                "billable_seconds": due,
                "confirmed_seconds": confirmed,
                "pending_seconds": pending,
                "remaining_seconds": pending,
            }
        )
        agg = holder_agg.setdefault(
            row["holder"],
            {"due_seconds": 0, "confirmed_seconds": 0, "pending_seconds": 0},
        )
        agg["due_seconds"] += due
        agg["confirmed_seconds"] += confirmed
        agg["pending_seconds"] += pending

    due_total = sum(line["due_seconds"] for line in lines)
    confirmed_total = sum(line["confirmed_seconds"] for line in lines)
    pending_total = due_total - confirmed_total
    holders_payload = [
        {
            "holder": holder,
            "due_seconds": holder_agg[holder]["due_seconds"],
            "billable_seconds": holder_agg[holder]["due_seconds"],
            "confirmed_seconds": holder_agg[holder]["confirmed_seconds"],
            "pending_seconds": holder_agg[holder]["pending_seconds"],
            "remaining_seconds": holder_agg[holder]["pending_seconds"],
        }
        for holder in sorted(holder_agg)
    ]
    return {
        "id": int(batch["id"]),
        "batch_id": int(batch["id"]),
        "batch_no": batch["batch_no"],
        "track_id": int(batch["track_id"]),
        "month": batch["month"],
        "month_start_utc": utc_second_to_iso(int(batch["month_start_s"])),
        "month_end_utc": utc_second_to_iso(int(batch["month_end_s"])),
        "rights_version_at_generation": batch["rights_version"],
        "status": batch["status"],
        "fully_confirmed": due_total == confirmed_total,
        "created_at_utc": utc_second_to_iso(int(batch["created_at_s"])),
        "generated_at_utc": utc_second_to_iso(int(batch["generated_at_s"])),
        "line_count": len(lines),
        "totals": {
            "due_seconds": due_total,
            "billable_seconds": due_total,
            "confirmed_seconds": confirmed_total,
            "pending_seconds": pending_total,
            "remaining_seconds": pending_total,
            "unclaimed_seconds": int(batch["unclaimed_total_s"]),
            "deferred_seconds": int(batch["deferred_total_s"]),
        },
        "holders": holders_payload,
        "lines": lines,
        "receipts": _fetch_receipts(conn, int(batch["id"])),
    }


def fetch_batch_detail(conn: sqlite3.Connection, batch_id: int) -> dict[str, Any]:
    batch = conn.execute(
        "SELECT * FROM confirmation_batches WHERE id = ?", (batch_id,)
    ).fetchone()
    if batch is None:
        raise BatchNotFound(f"批次 {batch_id} 不存在")
    return _serialize_batch(conn, batch)


def list_batches(
    conn: sqlite3.Connection,
    month: str | None = None,
    track_id: int | None = None,
) -> list[dict[str, Any]]:
    """批次列表（不含行明细）；month 若给出必须是合法 YYYY-MM。"""
    sql = """
        SELECT b.*, t.name AS track_name
        FROM confirmation_batches b
        JOIN tracks t ON t.id = b.track_id
        WHERE 1 = 1
    """
    params: list[Any] = []
    if month is not None:
        _, _, normalized_month = parse_month(month)
        sql += " AND b.month = ?"
        params.append(normalized_month)
    if track_id is not None:
        sql += " AND b.track_id = ?"
        params.append(track_id)
    sql += " ORDER BY b.id"

    with read_snapshot(conn):
        rows = conn.execute(sql, params).fetchall()
        result: list[dict[str, Any]] = []
        for row in rows:
            agg = conn.execute(
                """
                SELECT COUNT(*) AS line_count,
                       COALESCE(SUM(due_seconds), 0) AS due_total,
                       COALESCE(SUM(confirmed_seconds), 0) AS confirmed_total
                FROM batch_lines WHERE batch_id = ?
                """,
                (row["id"],),
            ).fetchone()
            due_total = int(agg["due_total"])
            confirmed_total = int(agg["confirmed_total"])
            result.append(
                {
                    "id": int(row["id"]),
                    "batch_id": int(row["id"]),
                    "batch_no": row["batch_no"],
                    "track_id": int(row["track_id"]),
                    "track_name": row["track_name"],
                    "month": row["month"],
                    "month_start_utc": utc_second_to_iso(int(row["month_start_s"])),
                    "month_end_utc": utc_second_to_iso(int(row["month_end_s"])),
                    "rights_version_at_generation": row["rights_version"],
                    "status": row["status"],
                    "fully_confirmed": due_total == confirmed_total,
                    "line_count": int(agg["line_count"]),
                    "totals": {
                        "due_seconds": due_total,
                        "billable_seconds": due_total,
                        "confirmed_seconds": confirmed_total,
                        "pending_seconds": due_total - confirmed_total,
                        "remaining_seconds": due_total - confirmed_total,
                    },
                    "created_at_utc": utc_second_to_iso(int(row["created_at_s"])),
                    "generated_at_utc": utc_second_to_iso(
                        int(row["generated_at_s"])
                    ),
                }
            )
    return result


def get_receipts(conn: sqlite3.Connection, batch_id: int) -> dict[str, Any]:
    with read_snapshot(conn):
        batch = conn.execute(
            "SELECT id FROM confirmation_batches WHERE id = ?", (batch_id,)
        ).fetchone()
        if batch is None:
            raise BatchNotFound(f"批次 {batch_id} 不存在")
        return {"batch_id": batch_id, "receipts": _fetch_receipts(conn, batch_id)}


# --------------------------------------------------------------------------- #
# 回执：校验 + 原子核销
# --------------------------------------------------------------------------- #


def validate_receipt_lines(raw_lines: Any) -> list[tuple[int, int]]:
    """严格校验回执行：line_no/seconds 必须是 JSON 整数（拒绝 bool/浮点/字符串），
    seconds 为正整数，同一回执内行号不重复。返回按行号排序的 (line_no, seconds)。
    """
    if not isinstance(raw_lines, list) or not raw_lines:
        raise ReceiptRejected("回执 lines 必须是非空数组")

    items: list[tuple[int, int]] = []
    seen: set[int] = set()
    for index, raw_line in enumerate(raw_lines):
        if not isinstance(raw_line, dict):
            raise ReceiptRejected(f"lines[{index}] 必须是对象")
        if "line_no" not in raw_line or "seconds" not in raw_line:
            raise ReceiptRejected(f"lines[{index}] 缺少字段 line_no 或 seconds")

        line_no = raw_line["line_no"]
        seconds = raw_line["seconds"]
        if isinstance(line_no, bool) or not isinstance(line_no, int):
            raise ReceiptRejected(f"lines[{index}].line_no 必须是正整数")
        if isinstance(seconds, bool) or not isinstance(seconds, int):
            raise ReceiptRejected(f"lines[{index}].seconds 必须是正整数")
        if line_no < 1:
            raise ReceiptRejected(f"lines[{index}].line_no 必须 >= 1")
        if seconds < 1:
            raise ReceiptRejected(f"lines[{index}].seconds 必须是正整数（>= 1）")
        if line_no in seen:
            raise ReceiptRejected(
                f"同一回执内行号 {line_no} 重复；一张回执中每行只能出现一次"
            )
        seen.add(line_no)
        items.append((line_no, seconds))

    return sorted(items)


def _receipt_response_body(
    detail: dict[str, Any],
    receipt_id: str,
    status: str,
    items: list[tuple[int, int]],
    created_at_s: int,
) -> dict[str, Any]:
    lines_by_no = {line["line_no"]: line for line in detail["lines"]}
    line_totals: list[dict[str, Any]] = []
    for line_no, seconds in items:
        line = lines_by_no[line_no]
        line_totals.append(
            {
                "line_no": line_no,
                "holder": line["holder"],
                "seconds": seconds,
                "due_seconds": line["due_seconds"],
                "billable_seconds": line["due_seconds"],
                "confirmed_seconds": line["confirmed_seconds"],
                "pending_seconds": line["pending_seconds"],
                "remaining_seconds": line["pending_seconds"],
            }
        )
    return {
        "batch_id": detail["batch_id"],
        "batch_no": detail["batch_no"],
        "receipt_id": receipt_id,
        "status": status,
        "receipt_created_at_utc": utc_second_to_iso(created_at_s),
        "receipt_lines": [
            {"line_no": line_no, "seconds": seconds} for line_no, seconds in items
        ],
        "line_totals": line_totals,
        "holders": detail["holders"],
        "batch_totals": detail["totals"],
    }


def receive_receipt(
    conn: sqlite3.Connection,
    batch_id: int,
    receipt_id: str,
    raw_lines: Any,
) -> tuple[dict[str, Any], int]:
    """在调用方的写事务内处理一张回执。

    成功返回 (响应体, HTTP 状态码)；任何业务校验失败抛 ``ReceiptRejected``，
    由写事务上下文整体回滚，保证“整份退回、原确认量不变”。
    """
    items = validate_receipt_lines(raw_lines)

    batch = conn.execute(
        "SELECT id FROM confirmation_batches WHERE id = ?", (batch_id,)
    ).fetchone()
    if batch is None:
        raise BatchNotFound(f"批次 {batch_id} 不存在")

    existing = conn.execute(
        "SELECT id, created_at_s FROM confirmation_receipts "
        "WHERE batch_id = ? AND receipt_id = ?",
        (batch_id, receipt_id),
    ).fetchone()
    if existing is not None:
        stored_rows = conn.execute(
            "SELECT line_no, seconds FROM confirmation_receipt_items "
            "WHERE receipt_pk = ? ORDER BY line_no",
            (existing["id"],),
        ).fetchall()
        stored_items = [
            (int(row["line_no"]), int(row["seconds"])) for row in stored_rows
        ]
        if stored_items == items:
            # 原样重送（行序/内容归一后一致）：只计一次，返回当前核销状态。
            detail = fetch_batch_detail(conn, batch_id)
            body = _receipt_response_body(
                detail,
                receipt_id,
                "duplicate_ignored",
                items,
                int(existing["created_at_s"]),
            )
            return body, 200
        raise ReceiptRejected(
            f"回执号 {receipt_id!r} 在批次 {batch_id} 中已存在但内容不同；"
            "同号回执只接受原样重送。本次整份退回，该批次原有确认量保持不变",
            status_code=409,
            reason="receipt_id_conflict",
        )

    line_rows = conn.execute(
        "SELECT line_no, holder, due_seconds, confirmed_seconds "
        "FROM batch_lines WHERE batch_id = ?",
        (batch_id,),
    ).fetchall()
    lines_by_no = {int(row["line_no"]): row for row in line_rows}

    violations: list[str] = []
    for line_no, seconds in items:
        line = lines_by_no.get(line_no)
        if line is None:
            violations.append(f"行号 {line_no} 不属于批次 {batch_id}")
            continue
        cumulative = int(line["confirmed_seconds"]) + seconds
        if cumulative > int(line["due_seconds"]):
            violations.append(
                f"行号 {line_no}（权利人 {line['holder']}）累计确认 {cumulative} 秒 "
                f"超过本行应报 {int(line['due_seconds'])} 秒"
                f"（已有 {int(line['confirmed_seconds'])} + 本次 {seconds}）"
            )
    if violations:
        raise ReceiptRejected(
            "回执整份退回，未写入任何确认量：" + "；".join(violations)
        )

    now = int(time.time())
    total_seconds = sum(seconds for _, seconds in items)
    receipt_cursor = conn.execute(
        """
        INSERT INTO confirmation_receipts
            (batch_id, receipt_id, status, item_count, total_seconds, created_at_s)
        VALUES (?, ?, 'accepted', ?, ?, ?)
        """,
        (batch_id, receipt_id, len(items), total_seconds, now),
    )
    receipt_pk = int(receipt_cursor.lastrowid)
    conn.executemany(
        "INSERT INTO confirmation_receipt_items (receipt_pk, line_no, seconds) "
        "VALUES (?, ?, ?)",
        [(receipt_pk, line_no, seconds) for line_no, seconds in items],
    )
    for line_no, seconds in items:
        conn.execute(
            "UPDATE batch_lines SET confirmed_seconds = confirmed_seconds + ? "
            "WHERE batch_id = ? AND line_no = ?",
            (seconds, batch_id, line_no),
        )

    agg = conn.execute(
        """
        SELECT COUNT(*) AS line_count,
               COALESCE(SUM(due_seconds), 0) AS due_total,
               COALESCE(SUM(confirmed_seconds), 0) AS confirmed_total,
               SUM(CASE WHEN confirmed_seconds < due_seconds THEN 1 ELSE 0 END) AS open_lines
        FROM batch_lines WHERE batch_id = ?
        """,
        (batch_id,),
    ).fetchone()
    line_count = int(agg["line_count"])
    open_lines = int(agg["open_lines"] or 0)
    new_status = "completed" if line_count > 0 and open_lines == 0 else "open"
    conn.execute(
        """
        UPDATE confirmation_batches
        SET line_count = ?, due_total_s = ?, confirmed_total_s = ?, status = ?
        WHERE id = ?
        """,
        (line_count, int(agg["due_total"]), int(agg["confirmed_total"]),
         new_status, batch_id),
    )

    detail = fetch_batch_detail(conn, batch_id)
    body = _receipt_response_body(
        detail, receipt_id, "accepted", items, now
    )
    return body, 201
