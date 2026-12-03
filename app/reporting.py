"""月结核算：纯整数分摊 + 单快照读。

约定：
- 时刻区间一律 [start, end)，单位为 UTC epoch 秒。
- 份额单位为万分比（basis point，10000 = 100%）。
- 一段内权利人份额合计 <= 10000 时按份额向下取整分摊，
  未能分出的整秒计入“待认领”；份额合计 > 10000 时整段“暂缓申报”。
"""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from itertools import pairwise
from typing import Any

from .db import read_snapshot
from .timeutil import parse_month, utc_second_to_iso

BPS_DENOMINATOR = 10_000


class TrackNotFound(LookupError):
    pass


@dataclass(frozen=True)
class RightsInterval:
    entry_id: int
    holder: str
    valid_from_s: int
    valid_to_s: int
    share_bps: int


@dataclass
class TrackAccumulator:
    track_id: int
    track_name: str
    rights_version: int | None
    holder_names: list[str]
    holder_seconds: dict[str, int] = field(default_factory=dict)
    unclaimed_seconds: int = 0
    deferred_seconds: int = 0
    unclaimed_segments: list[dict[str, Any]] = field(default_factory=list)
    deferred_segments: list[dict[str, Any]] = field(default_factory=list)

    def billable_seconds(self) -> int:
        return sum(self.holder_seconds.values())


def allocate_segment(
    length: int, active: list[RightsInterval]
) -> tuple[dict[str, int], int]:
    """在一段内按份额分摊整秒。

    返回 (每个权利人的秒数, 未能分出的整秒)。调用方保证该段份额合计 <= 10000。
    算法：先各自向下取整，再把剩余整秒按“最大余数”分配；
    余数并列时按权利人名称、再按条目 id 排序，保证结果确定。
    """
    share_total = sum(item.share_bps for item in active)
    target_total = (length * share_total) // BPS_DENOMINATOR

    allocation: dict[str, int] = {}
    remainders: list[tuple[int, str, int, RightsInterval]] = []
    for item in active:
        product = length * item.share_bps
        base, remainder = divmod(product, BPS_DENOMINATOR)
        allocation[item.holder] = allocation.get(item.holder, 0) + base
        remainders.append((remainder, item.holder, item.entry_id, item))

    extra = target_total - sum(allocation.values())
    # 最大余数优先；同余数按名称、条目 id 稳定排序。
    remainders.sort(key=lambda row: (-row[0], row[1], row[2]))
    for _, holder, _, _ in remainders[:extra]:
        allocation[holder] += 1

    unclaimed = length - target_total
    return allocation, unclaimed


def _segments_for_airing(
    airing_start_s: int,
    airing_end_s: int,
    month_start_s: int,
    month_end_s: int,
    intervals: list[RightsInterval],
) -> list[tuple[int, int, list[RightsInterval]]]:
    """把播出在月内可见的部分按“月界 + 份额有效期边界”切段。

    播出自身的起止和所有有效期端点（无论是否在月内）都作为断点，
    每一小段要么完整落在某条权利的有效期内，要么完整落在其外。
    """
    clip_start = max(airing_start_s, month_start_s)
    clip_end = min(airing_end_s, month_end_s)
    if clip_start >= clip_end:
        return []

    def _point_in_range(point: int) -> bool:
        return clip_start <= point <= clip_end

    boundaries = sorted(
        point
        for point in (
            [clip_start, clip_end, airing_start_s, airing_end_s]
            + [item.valid_from_s for item in intervals]
            + [item.valid_to_s for item in intervals]
        )
        if _point_in_range(point)
    )

    result: list[tuple[int, int, list[RightsInterval]]] = []
    for left, right in pairwise(boundaries):
        if right <= left:
            continue
        # 断点覆盖全部端点，故每个条目在此段内要么全生效、要么全不生效。
        active = [
            item
            for item in intervals
            if item.valid_from_s <= left and item.valid_to_s >= right
        ]
        result.append((left, right, active))
    return result


@dataclass(frozen=True)
class AllocatedSegment:
    """一个月内可见分段及其分摊结果；deferred=True 时 allocation 为空、整段暂缓。"""

    airing_id: int
    airing_no: str
    airing_start_s: int
    airing_end_s: int
    start_s: int
    end_s: int
    length: int
    share_total: int
    active: list[RightsInterval]
    allocation: dict[str, int]
    unclaimed: int
    deferred: bool


def iter_allocated_segments(
    airings: list[sqlite3.Row],
    intervals: list[RightsInterval],
    month_start_s: int,
    month_end_s: int,
) -> Iterator[AllocatedSegment]:
    """按“月界 + 权利有效期端点”切段并逐段完成精确分摊。

    月结报表与核销批次共用本生成器，保证批次明细与月结规则完全一致。
    """
    for airing in airings:
        airing_start_s = int(airing["start_s"])
        airing_end_s = int(airing["end_s"])
        for left, right, active in _segments_for_airing(
            airing_start_s,
            airing_end_s,
            month_start_s,
            month_end_s,
            intervals,
        ):
            length = right - left
            share_total = sum(item.share_bps for item in active)
            if share_total > BPS_DENOMINATOR:
                # 超份额时段整段暂缓，不做任何分摊。
                yield AllocatedSegment(
                    airing_id=int(airing["id"]),
                    airing_no=airing["airing_no"],
                    airing_start_s=airing_start_s,
                    airing_end_s=airing_end_s,
                    start_s=left,
                    end_s=right,
                    length=length,
                    share_total=share_total,
                    active=active,
                    allocation={},
                    unclaimed=0,
                    deferred=True,
                )
                continue

            allocation, unclaimed = allocate_segment(length, active)
            yield AllocatedSegment(
                airing_id=int(airing["id"]),
                airing_no=airing["airing_no"],
                airing_start_s=airing_start_s,
                airing_end_s=airing_end_s,
                start_s=left,
                end_s=right,
                length=length,
                share_total=share_total,
                active=active,
                allocation=allocation,
                unclaimed=unclaimed,
                deferred=False,
            )


def compute_track_report(
    track_id: int,
    track_name: str,
    rights_version: int | None,
    intervals: list[RightsInterval],
    airings: list[sqlite3.Row],
    month_start_s: int,
    month_end_s: int,
) -> TrackAccumulator:
    holder_names = sorted({item.holder for item in intervals})
    accumulator = TrackAccumulator(
        track_id=track_id,
        track_name=track_name,
        rights_version=rights_version,
        holder_names=holder_names,
        # 先把当前表里所有权利人登记为 0，报表字段稳定，便于对账。
        holder_seconds={name: 0 for name in holder_names},
    )

    for segment in iter_allocated_segments(
        airings, intervals, month_start_s, month_end_s
    ):
        base_segment = {
            "airing_no": segment.airing_no,
            "airing_start": utc_second_to_iso(segment.airing_start_s),
            "airing_end": utc_second_to_iso(segment.airing_end_s),
            "start": utc_second_to_iso(segment.start_s),
            "end": utc_second_to_iso(segment.end_s),
            "seconds": segment.length,
            "share_bps_total": segment.share_total,
        }

        if segment.deferred:
            # 超份额时段整段暂缓，不做任何分摊。
            accumulator.deferred_seconds += segment.length
            accumulator.deferred_segments.append(
                {**base_segment, "reason": "over_10000_bps"}
            )
            continue

        for holder, seconds in segment.allocation.items():
            accumulator.holder_seconds[holder] = (
                accumulator.holder_seconds.get(holder, 0) + seconds
            )
        if segment.unclaimed > 0:
            accumulator.unclaimed_seconds += segment.unclaimed
            accumulator.unclaimed_segments.append(
                {
                    **base_segment,
                    "unclaimed_seconds": segment.unclaimed,
                    "reason": "no_effective_rights"
                    if segment.share_total == 0
                    else "under_10000_bps",
                }
            )

    return accumulator


def _fetch_rights(
    conn: sqlite3.Connection, track_id: int
) -> tuple[int | None, list[RightsInterval]]:
    row = conn.execute(
        "SELECT id, version FROM rights_sets WHERE track_id = ? AND is_current = 1",
        (track_id,),
    ).fetchone()
    if row is None:
        return None, []
    entries = conn.execute(
        """
        SELECT id, holder, valid_from_s, valid_to_s, share_bps
        FROM rights_entries
        WHERE set_id = ?
        ORDER BY holder, valid_from_s, id
        """,
        (row["id"],),
    ).fetchall()
    intervals = [
        RightsInterval(
            entry_id=int(entry["id"]),
            holder=entry["holder"],
            valid_from_s=int(entry["valid_from_s"]),
            valid_to_s=int(entry["valid_to_s"]),
            share_bps=int(entry["share_bps"]),
        )
        for entry in entries
    ]
    return int(row["version"]), intervals


def build_month_report(
    conn: sqlite3.Connection,
    month: str,
    track_id: int | None = None,
) -> dict[str, Any]:
    """在一个只读事务内完成整份月结查询。

    所有 SELECT 共用同一已提交快照；换表或补录若在查询中途提交，
    本次查询要么全看到、要么全看不到，不会看到半份新表。
    """
    month_start_s, month_end_s, normalized_month = parse_month(month)
    with read_snapshot(conn):
        if track_id is not None:
            track_rows = conn.execute(
                "SELECT id, name FROM tracks WHERE id = ?", (track_id,)
            ).fetchall()
            if not track_rows:
                raise TrackNotFound(f"曲目 {track_id} 不存在")
        else:
            track_rows = conn.execute(
                """
                SELECT DISTINCT t.id, t.name
                FROM tracks t
                JOIN airings a ON a.track_id = t.id
                WHERE a.start_s < ? AND a.end_s > ?
                ORDER BY t.id
                """,
                (month_end_s, month_start_s),
            ).fetchall()

        accumulators: list[TrackAccumulator] = []
        for track in track_rows:
            rights_version, intervals = _fetch_rights(conn, int(track["id"]))
            airings = conn.execute(
                """
                SELECT id, airing_no, track_id, start_s, end_s
                FROM airings
                WHERE track_id = ? AND start_s < ? AND end_s > ?
                ORDER BY start_s, id
                """,
                (int(track["id"]), month_end_s, month_start_s),
            ).fetchall()
            accumulators.append(
                compute_track_report(
                    track_id=int(track["id"]),
                    track_name=track["name"],
                    rights_version=rights_version,
                    intervals=intervals,
                    airings=airings,
                    month_start_s=month_start_s,
                    month_end_s=month_end_s,
                )
            )

    tracks_payload = []
    totals = {"billable_seconds": 0, "unclaimed_seconds": 0, "deferred_seconds": 0}
    all_unclaimed_segments: list[dict[str, Any]] = []
    all_deferred_segments: list[dict[str, Any]] = []
    for acc in accumulators:
        billable = acc.billable_seconds()
        totals["billable_seconds"] += billable
        totals["unclaimed_seconds"] += acc.unclaimed_seconds
        totals["deferred_seconds"] += acc.deferred_seconds
        for segment in acc.unclaimed_segments:
            all_unclaimed_segments.append(
                {"track_id": acc.track_id, "track_name": acc.track_name, **segment}
            )
        for segment in acc.deferred_segments:
            all_deferred_segments.append(
                {"track_id": acc.track_id, "track_name": acc.track_name, **segment}
            )
        tracks_payload.append(
            {
                "track_id": acc.track_id,
                "track_name": acc.track_name,
                "rights_version": acc.rights_version,
                "holders": [
                    {"holder": name, "billable_seconds": seconds}
                    for name, seconds in sorted(acc.holder_seconds.items())
                ],
                "billable_seconds": billable,
                "unclaimed_seconds": acc.unclaimed_seconds,
                "deferred_seconds": acc.deferred_seconds,
                "unclaimed_segments": acc.unclaimed_segments,
                "deferred_segments": acc.deferred_segments,
            }
        )

    return {
        "month": normalized_month,
        "month_start_utc": utc_second_to_iso(month_start_s),
        "month_end_utc": utc_second_to_iso(month_end_s),
        "generated_at_utc": utc_second_to_iso(int(time.time())),
        "tracks": tracks_payload,
        "totals": totals,
        # 两类异常汇总：份额不足 100% 的待认领段、份额超过 100% 的整段暂缓；
        # 每条都带播出号与起止时刻。
        "unclaimed_segments": all_unclaimed_segments,
        "deferred_segments": all_deferred_segments,
    }
