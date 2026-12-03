#!/usr/bin/env python3
"""对一个已启动的月结服务做端到端演示。

用法：
    python3 scripts/demo.py                      # 默认 http://127.0.0.1:8000
    BASE_URL=http://127.0.0.1:8000 python3 scripts/demo.py
    docker compose down -v                       # 清空演示数据（删除 SQLite 卷）

演示内容：
1. 跨月播出按 UTC 月界切分；
2. 播出号幂等与同号异文退回；
3. 换表期间补录，换表后按新份额重算；
4. 校验失败沿用旧表；
5. 份额不足 100% 的余量待认领、超过 100% 的整段暂缓，均列出播出号与起止。
"""

from __future__ import annotations

import json
import os
import sys
from datetime import UTC, datetime
from typing import Any

import httpx

BASE_URL = os.environ.get("BASE_URL", "http://127.0.0.1:8000")
RUN_TAG = os.environ.get("DEMO_RUN_TAG") or datetime.now(UTC).strftime("%Y%m%d%H%M%S")

client = httpx.Client(base_url=BASE_URL, timeout=10.0)


def show(title: str, payload: Any) -> None:
    print(f"\n=== {title} ===")
    print(json.dumps(payload, ensure_ascii=False, indent=2))


def create_track(name: str) -> int:
    response = client.post("/tracks", json={"name": name})
    response.raise_for_status()
    return response.json()["track_id"]


def put_rights(track_id: int, entries: list[dict]) -> httpx.Response:
    return client.put(f"/tracks/{track_id}/rights", json={"entries": entries})


def post_airing(airing_no: str, track_id: int, start: str, end: str) -> httpx.Response:
    return client.post(
        "/airings",
        json={"airing_no": airing_no, "track_id": track_id, "start": start, "end": end},
    )


def month_report(month: str) -> dict:
    response = client.get("/reports/monthly", params={"month": month})
    response.raise_for_status()
    return response.json()


def summary(report: dict, track_id: int) -> dict[str, Any]:
    for track in report["tracks"]:
        if track["track_id"] == track_id:
            return {
                "rights_version": track["rights_version"],
                "holders": {
                    h["holder"]: h["billable_seconds"] for h in track["holders"]
                },
                "billable_seconds": track["billable_seconds"],
                "unclaimed_seconds": track["unclaimed_seconds"],
                "deferred_seconds": track["deferred_seconds"],
                "unclaimed_segments": track["unclaimed_segments"],
                "deferred_segments": track["deferred_segments"],
            }
    raise SystemExit(f"曲目 {track_id} 不在月份报表中")


def main() -> None:
    health = client.get("/health")
    health.raise_for_status()
    print(f"服务健康检查通过：{health.json()}；演示批次 {RUN_TAG}")

    # ---------------------------------------------------------------- 场景 1/2
    cross = create_track(f"跨月曲目-{RUN_TAG}")
    put_rights(
        cross,
        [
            {
                "holder": "甲版权方",
                "valid_from": "2026-01-01T00:00:00Z",
                "valid_to": "2027-01-01T00:00:00Z",
                "share_bps": 6000,
            },
            {
                "holder": "乙版权方",
                "valid_from": "2026-01-01T00:00:00Z",
                "valid_to": "2027-01-01T00:00:00Z",
                "share_bps": 4000,
            },
        ],
    )
    airing_no = f"X-{RUN_TAG}-001"
    first = post_airing(
        airing_no, cross, "2026-01-31T23:30:00Z", "2026-02-01T00:30:00Z"
    )
    repeated = post_airing(
        airing_no, cross, "2026-01-31T23:30:00Z", "2026-02-01T00:30:00Z"
    )
    conflicting = post_airing(
        airing_no, cross, "2026-01-31T23:30:01Z", "2026-02-01T00:30:00Z"
    )
    show(
        "场景 1/2：跨月播出入库；同号同文只计一次；同号异文 409 退回",
        {
            "created": first.json(),
            "duplicate": repeated.json(),
            "conflict_status": conflicting.status_code,
            "conflict_detail": conflicting.json().get("detail"),
        },
    )
    jan = summary(month_report("2026-01"), cross)
    feb = summary(month_report("2026-02"), cross)
    assert jan["holders"] == {"甲版权方": 1080, "乙版权方": 720}, jan
    assert feb["holders"] == {"甲版权方": 1080, "乙版权方": 720}, feb
    assert jan["billable_seconds"] == feb["billable_seconds"] == 1800
    show(
        "场景 1/2：1 月与 2 月各按 1800 秒 × 60/40 分摊",
        {"2026-01": jan, "2026-02": feb},
    )

    # ---------------------------------------------------------------- 场景 3
    swap = create_track(f"换表补录曲目-{RUN_TAG}")
    put_rights(
        swap,
        [
            {
                "holder": "甲版权方",
                "valid_from": "2026-01-01T00:00:00Z",
                "valid_to": "2027-01-01T00:00:00Z",
                "share_bps": 10000,
            },
        ],
    )
    # 旧表期间先补录 1 月的一条播出
    backfill = post_airing(
        f"X-{RUN_TAG}-002", swap, "2026-01-10T00:00:00Z", "2026-01-10T00:01:00Z"
    )
    # 换表期间仍可查账
    before_swap = client.get("/reports/monthly", params={"month": "2026-01"}).json()
    # 新表把份额改成 30/70
    swapped = put_rights(
        swap,
        [
            {
                "holder": "甲版权方",
                "valid_from": "2026-01-01T00:00:00Z",
                "valid_to": "2027-01-01T00:00:00Z",
                "share_bps": 3000,
            },
            {
                "holder": "乙版权方",
                "valid_from": "2026-01-01T00:00:00Z",
                "valid_to": "2027-01-01T00:00:00Z",
                "share_bps": 7000,
            },
        ],
    )
    # 换表后继续补录同一月份的另一条播出
    post_airing(
        f"X-{RUN_TAG}-003", swap, "2026-01-20T00:00:00Z", "2026-01-20T00:00:30Z"
    )
    during = summary(before_swap, swap)
    after = summary(month_report("2026-01"), swap)
    assert during["holders"] == {"甲版权方": 60}, during  # 旧表只有甲
    assert after["holders"] == {"甲版权方": 27, "乙版权方": 63}, after
    assert after["rights_version"] == 2
    show(
        "场景 3：换表前已入库的补录，在新表生效后按 30/70 重算；换表后补录同样按新表",
        {
            "backfill_inserted": backfill.json(),
            "query_during_old_table": during,
            "swap_result": swapped.json(),
            "after_swap": after,
            "expected": {"甲版权方": 27, "乙版权方": 63},
        },
    )

    # ---------------------------------------------------------------- 场景 4
    invalid = put_rights(
        swap,
        [
            {
                "holder": "甲版权方",
                "valid_from": "2026-01-01T00:00:00Z",
                "valid_to": "2026-06-01T00:00:00Z",
                "share_bps": 3000,
            },
            {
                "holder": "甲版权方",
                "valid_from": "2026-05-01T00:00:00Z",
                "valid_to": "2027-01-01T00:00:00Z",
                "share_bps": 3000,
            },
        ],
    )
    current_rights = client.get(f"/tracks/{swap}/rights").json()
    assert invalid.status_code == 422
    assert current_rights["rights_version"] == 2
    assert summary(month_report("2026-01"), swap)["holders"] == {
        "甲版权方": 27,
        "乙版权方": 63,
    }
    show(
        "场景 4：同一权利人有效期重叠 → 422，旧表（v2，30/70）继续有效",
        {
            "status": invalid.status_code,
            "detail": invalid.json().get("detail"),
            "current_rights": current_rights,
        },
    )

    # ---------------------------------------------------------------- 场景 5
    under = create_track(f"余量待认领曲目-{RUN_TAG}")
    put_rights(
        under,
        [
            {
                "holder": "甲版权方",
                "valid_from": "2026-01-01T00:00:00Z",
                "valid_to": "2026-02-01T00:00:00Z",
                "share_bps": 6000,
            }
        ],
    )
    post_airing(
        f"X-{RUN_TAG}-004", under, "2026-01-15T00:00:00Z", "2026-01-15T00:00:10Z"
    )

    over = create_track(f"整段暂缓曲目-{RUN_TAG}")
    put_rights(
        over,
        [
            {
                "holder": "甲版权方",
                "valid_from": "2026-01-01T00:00:00Z",
                "valid_to": "2026-02-01T00:00:00Z",
                "share_bps": 6000,
            },
            {
                "holder": "乙版权方",
                "valid_from": "2026-01-01T00:00:00Z",
                "valid_to": "2026-02-01T00:00:00Z",
                "share_bps": 5000,
            },
        ],
    )
    post_airing(
        f"X-{RUN_TAG}-005", over, "2026-01-16T00:00:00Z", "2026-01-16T00:01:00Z"
    )
    under_report = summary(month_report("2026-01"), under)
    over_report = summary(month_report("2026-01"), over)
    assert under_report["holders"] == {"甲版权方": 6}
    assert under_report["unclaimed_seconds"] == 4
    assert over_report["holders"] == {"甲版权方": 0, "乙版权方": 0}
    assert over_report["deferred_seconds"] == 60
    show(
        "场景 5：份额合计 60% → 余量待认领；合计 110% → 整段暂缓（均带播出号和起止）",
        {"under_100pct": under_report, "over_100pct": over_report},
    )

    print("\n全部场景断言通过。")


if __name__ == "__main__":
    try:
        main()
    except httpx.HTTPError as exc:
        print(f"请求失败：{exc}", file=sys.stderr)
        sys.exit(1)
