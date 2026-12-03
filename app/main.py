"""FastAPI 应用：曲目、权利表、播出/补录、月结查询。"""

from __future__ import annotations

import os
import sqlite3
import time
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, HTTPException, Path, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from . import db
from .reporting import TrackNotFound, build_month_report
from .rights import RightsValidationError, validate_set
from .timeutil import TimeParseError, parse_utc_second, utc_second_to_iso

DB_PATH = os.environ.get("DB_PATH", "data/monthly.sqlite3")


@asynccontextmanager
async def lifespan(_app: FastAPI):
    db.init_db(DB_PATH)
    yield


app = FastAPI(
    title="电台版权月结 API",
    version="1.0.0",
    description=(
        "按 UTC 月份核算每首曲目中各权利人的实播秒数。"
        "播出号幂等补报，同号异文退回；权利表整份更换，校验失败沿用旧表。"
    ),
    lifespan=lifespan,
)


class TrackCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=200)


class RightsSetPut(BaseModel):
    model_config = ConfigDict(extra="forbid")
    entries: list[dict[str, Any]]


class AiringCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    airing_no: str = Field(min_length=1, max_length=120)
    track_id: int
    start: str
    end: str


def _get_conn() -> sqlite3.Connection:
    return db.open_conn(DB_PATH)


# 说明：以下端点均为同步函数，FastAPI 会自动放进线程池执行；
# 每个请求使用独立 SQLite 连接，因此不会阻塞事件循环，也不会跨线程共享连接。


def _parse_times(start: str, end: str) -> tuple[int, int]:
    try:
        start_s = parse_utc_second(start, "start")
        end_s = parse_utc_second(end, "end")
    except TimeParseError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if end_s <= start_s:
        raise HTTPException(
            status_code=422, detail="end 必须晚于 start，且区间为半开 [start, end)"
        )
    return start_s, end_s


def _track_exists(conn: sqlite3.Connection, track_id: int) -> sqlite3.Row:
    row = conn.execute(
        "SELECT id, name FROM tracks WHERE id = ?", (track_id,)
    ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail=f"曲目 {track_id} 不存在")
    return row


@app.get("/health")
def health() -> dict[str, str]:
    conn = _get_conn()
    try:
        conn.execute("SELECT 1")
    finally:
        conn.close()
    return {"status": "ok"}


@app.post("/tracks", status_code=201)
def create_track(payload: TrackCreate) -> dict[str, Any]:
    name = payload.name.strip()
    if not name:
        raise HTTPException(status_code=422, detail="name 不能为空白")
    conn = _get_conn()
    try:
        with db.write_txn(conn):
            track_id = int(
                conn.execute(
                    "INSERT INTO tracks (name, created_at_s) VALUES (?, ?)",
                    (name, int(time.time())),
                ).lastrowid
            )
        return {"track_id": track_id, "name": name}
    finally:
        conn.close()


@app.get("/tracks")
def list_tracks() -> list[dict[str, Any]]:
    conn = _get_conn()
    try:
        with db.read_snapshot(conn):
            rows = conn.execute("SELECT id, name FROM tracks ORDER BY id").fetchall()
        return [{"track_id": row["id"], "name": row["name"]} for row in rows]
    finally:
        conn.close()


@app.put("/tracks/{track_id}/rights")
def put_rights(
    payload: RightsSetPut,
    track_id: int = Path(ge=1),
) -> dict[str, Any]:
    """整份更换权利表；校验失败返回 422，旧表保持为当前表。"""
    try:
        entries = validate_set(payload.entries)
    except RightsValidationError as exc:
        raise HTTPException(
            status_code=422, detail=f"权利表校验失败，沿用旧表: {exc}"
        ) from exc

    conn = _get_conn()
    try:
        with db.write_txn(conn):
            _track_exists(conn, track_id)
            current = conn.execute(
                "SELECT id, version FROM rights_sets WHERE track_id = ? AND is_current = 1",
                (track_id,),
            ).fetchone()
            next_version = int(
                conn.execute(
                    "SELECT COALESCE(MAX(version), 0) + 1 FROM rights_sets WHERE track_id = ?",
                    (track_id,),
                ).fetchone()[0]
            )
            if current is not None:
                conn.execute(
                    "UPDATE rights_sets SET is_current = 0 WHERE id = ?",
                    (current["id"],),
                )
            set_id = int(
                conn.execute(
                    """
                    INSERT INTO rights_sets (track_id, version, is_current, created_at_s)
                    VALUES (?, ?, 1, ?)
                    """,
                    (track_id, next_version, int(time.time())),
                ).lastrowid
            )
            conn.executemany(
                """
                INSERT INTO rights_entries
                    (set_id, holder, valid_from_s, valid_to_s, share_bps)
                VALUES (?, ?, ?, ?, ?)
                """,
                [
                    (
                        set_id,
                        entry.holder,
                        entry.valid_from_s,
                        entry.valid_to_s,
                        entry.share_bps,
                    )
                    for entry in entries
                ],
            )
        return {
            "track_id": track_id,
            "rights_version": next_version,
            "replaced_version": None if current is None else int(current["version"]),
            "entries": len(entries),
        }
    finally:
        conn.close()


@app.get("/tracks/{track_id}/rights")
def get_rights(track_id: int = Path(ge=1)) -> dict[str, Any]:
    conn = _get_conn()
    try:
        with db.read_snapshot(conn):
            _track_exists(conn, track_id)
            current = conn.execute(
                "SELECT id, version FROM rights_sets WHERE track_id = ? AND is_current = 1",
                (track_id,),
            ).fetchone()
            if current is None:
                return {"track_id": track_id, "rights_version": None, "entries": []}
            rows = conn.execute(
                """
                SELECT holder, valid_from_s, valid_to_s, share_bps
                FROM rights_entries WHERE set_id = ? ORDER BY holder, valid_from_s, id
                """,
                (current["id"],),
            ).fetchall()
        return {
            "track_id": track_id,
            "rights_version": int(current["version"]),
            "entries": [
                {
                    "holder": row["holder"],
                    "valid_from": utc_second_to_iso(row["valid_from_s"]),
                    "valid_to": utc_second_to_iso(row["valid_to_s"]),
                    "share_bps": row["share_bps"],
                }
                for row in rows
            ],
        }
    finally:
        conn.close()


@app.post("/airings", status_code=201)
def create_airing(payload: AiringCreate) -> dict[str, Any]:
    """登记播出/补录。播出号幂等：内容相同只计一次，内容不同 409 退回。"""
    airing_no = payload.airing_no.strip()
    if not airing_no:
        raise HTTPException(status_code=422, detail="airing_no 不能为空白")
    start_s, end_s = _parse_times(payload.start, payload.end)

    conn = _get_conn()
    try:
        with db.write_txn(conn):
            _track_exists(conn, payload.track_id)
            existing = conn.execute(
                "SELECT airing_no, track_id, start_s, end_s FROM airings WHERE airing_no = ?",
                (airing_no,),
            ).fetchone()
            if existing is not None:
                same = (
                    int(existing["track_id"]) == payload.track_id
                    and int(existing["start_s"]) == start_s
                    and int(existing["end_s"]) == end_s
                )
                if same:
                    return JSONResponse(
                        status_code=200,
                        content={
                            "airing_no": airing_no,
                            "track_id": payload.track_id,
                            "start": utc_second_to_iso(start_s),
                            "end": utc_second_to_iso(end_s),
                            "status": "duplicate_ignored",
                        },
                    )
                raise HTTPException(
                    status_code=409,
                    detail=(
                        f"播出号 {airing_no!r} 已存在且内容不同，退回本次补报；"
                        "原记录保持不变"
                    ),
                )
            conn.execute(
                """
                INSERT INTO airings (airing_no, track_id, start_s, end_s, created_at_s)
                VALUES (?, ?, ?, ?, ?)
                """,
                (airing_no, payload.track_id, start_s, end_s, int(time.time())),
            )
        return {
            "airing_no": airing_no,
            "track_id": payload.track_id,
            "start": utc_second_to_iso(start_s),
            "end": utc_second_to_iso(end_s),
            "status": "created",
        }
    finally:
        conn.close()


@app.get("/reports/monthly")
def monthly_report(
    month: str = Query(..., description="UTC 月份，格式 YYYY-MM"),
    track_id: int | None = Query(None, ge=1),
) -> dict[str, Any]:
    conn = _get_conn()
    try:
        try:
            return build_month_report(conn, month, track_id)
        except TimeParseError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except TrackNotFound as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
    finally:
        conn.close()
