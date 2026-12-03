#!/usr/bin/env python3
"""并发与幂等压测：多线程补录 + 并发查询，最终数据必须自洽。"""

from __future__ import annotations

import concurrent.futures
import os

import httpx

BASE = os.environ.get("BASE_URL", "http://127.0.0.1:8001")


def main() -> None:
    with httpx.Client(base_url=BASE, timeout=30) as client:
        track_id = client.post("/tracks", json={"name": "并发曲目"}).json()["track_id"]
        client.put(
            f"/tracks/{track_id}/rights",
            json={
                "entries": [
                    {
                        "holder": "甲",
                        "valid_from": "2026-01-01T00:00:00Z",
                        "valid_to": "2027-01-01T00:00:00Z",
                        "share_bps": 5000,
                    },
                    {
                        "holder": "乙",
                        "valid_from": "2026-01-01T00:00:00Z",
                        "valid_to": "2027-01-01T00:00:00Z",
                        "share_bps": 5000,
                    },
                ]
            },
        )

        def write_airing(index: int) -> int:
            with httpx.Client(base_url=BASE, timeout=30) as c:
                return c.post(
                    "/airings",
                    json={
                        "airing_no": f"P-{index}",
                        "track_id": track_id,
                        "start": "2026-01-01T00:00:00Z",
                        "end": "2026-01-01T00:01:00Z",
                    },
                ).status_code

        # 同一个播出号被 20 个线程同时提交：只应入库 1 条
        with concurrent.futures.ThreadPoolExecutor(max_workers=20) as pool:
            codes = list(pool.map(lambda _: write_airing(1), range(20)))
        created = codes.count(201)
        duplicate = codes.count(200)
        assert created + duplicate == 20, codes
        assert created == 1, codes

        # 100 条不同播出并发入库，同时并发查询；查询不报错且秒数守恒
        def read_report(_: int) -> dict:
            with httpx.Client(base_url=BASE, timeout=30) as c:
                return c.get("/reports/monthly", params={"month": "2026-01"}).json()

        with concurrent.futures.ThreadPoolExecutor(max_workers=20) as pool:
            writes = list(pool.map(write_airing, range(2, 102)))
            reads = list(pool.map(read_report, range(20)))
            assert reads, "并发查询应有结果"
        assert all(code == 201 for code in writes), set(writes)

        final = client.get("/reports/monthly", params={"month": "2026-01"}).json()
        track = next(t for t in final["tracks"] if t["track_id"] == track_id)
        assert track["billable_seconds"] == 101 * 60, track
        holdings = {h["holder"]: h["billable_seconds"] for h in track["holders"]}
        assert holdings == {"甲": 3030, "乙": 3030}, holdings
        print(
            f"并发补录 101 条（含 1 条重复），20 次并发查询无冲突；"
            f"合计 {track['billable_seconds']} 秒，甲/乙各 {holdings['甲']} 秒"
        )


if __name__ == "__main__":
    main()
