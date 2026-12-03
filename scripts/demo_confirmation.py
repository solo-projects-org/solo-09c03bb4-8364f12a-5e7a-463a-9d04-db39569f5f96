#!/usr/bin/env python3
"""核销批次 + 分次确认的端到端演示（对已启动的服务发真实 HTTP 请求并断言）。

用法：
    # 先启动服务（任选其一）：
    docker compose up --build -d                 # 或
    DB_PATH=data/demo.sqlite3 uvicorn app.main:app --port 8000
    # 再跑演示：
    python3 scripts/demo_confirmation.py
    BASE_URL=http://127.0.0.1:8011 DEMO_RUN_TAG=restart1 \
        python3 scripts/demo_confirmation.py

演示流程（全部断言，失败即非零退出）：
1. 建曲目 + 60/40 权利表 + 两条 1 月播出（10 秒、60 秒）；
2. 按 2026-01 + 曲目建批，得到 4 行带行号应报明细（甲 6/36，乙 4/24）；
3. 第一张回执只确认部分行、且把甲的 36 秒拆成 20 + 16 两次确认；
4. 回执原样重送 → 200 duplicate_ignored，只计一次；
5. 同 receipt_id 改内容 → 409；错行号 / 累计超额 → 422；整份退回且原确认量不变；
6. 核销中途补录一条播出并换 30/70 表：原批次明细与额度保持生成时快照，
   实时月结报表则按新表重算（甲 24 / 乙 56）；
7. 第二张回执补齐剩余秒数，批次 completed，按权利人的应报/已确认/待补全部对齐。

脚本末尾打印 ``DEMO_BATCH_ID=...``，可用于重启后继续核对。
"""

from __future__ import annotations

import json
import os
import sys
from datetime import UTC, datetime
from typing import Any

import httpx

BASE_URL = os.environ.get("BASE_URL", "http://127.0.0.1:8000")
TAG = os.environ.get("DEMO_RUN_TAG") or datetime.now(UTC).strftime("%Y%m%d%H%M%S")

client = httpx.Client(base_url=BASE_URL, timeout=10.0)


def show(title: str, payload: Any) -> None:
    print(f"\n=== {title} ===")
    print(json.dumps(payload, ensure_ascii=False, indent=2))


def assert_eq(actual: Any, expected: Any, label: str) -> None:
    if actual != expected:
        raise AssertionError(f"{label} 断言失败：期望 {expected!r}，实际 {actual!r}")
    print(f"  ✓ {label}: {actual!r}")


def line_no_of(batch: dict[str, Any], airing_no: str, holder: str) -> int:
    for line in batch["lines"]:
        if line["airing_no"] == airing_no and line["holder"] == holder:
            return int(line["line_no"])
    raise AssertionError(f"批次中找不到 {airing_no} / {holder} 的行")


def holder_totals(batch: dict[str, Any]) -> dict[str, dict[str, int]]:
    return {h["holder"]: h for h in batch["holders"]}


def assert_holder(batch: dict[str, Any], holder: str, due: int, confirmed: int, pending: int) -> None:
    actual = holder_totals(batch)[holder]
    assert_eq(actual["due_seconds"], due, f"{holder} 应报秒数")
    assert_eq(actual["confirmed_seconds"], confirmed, f"{holder} 已确认秒数")
    assert_eq(actual["pending_seconds"], pending, f"{holder} 待补秒数")


def main() -> None:
    health = client.get("/health")
    health.raise_for_status()
    print(f"服务健康检查通过：{health.json()}；演示标签 {TAG}；BASE_URL={BASE_URL}")

    # ------------------------------------------------------------ 1. 基础数据
    track = client.post("/tracks", json={"name": f"分次确认演示-{TAG}"})
    track.raise_for_status()
    track_id = track.json()["track_id"]
    print(f"  建曲目 track_id={track_id}")

    rights = client.put(
        f"/tracks/{track_id}/rights",
        json={
            "entries": [
                {"holder": "甲版权方", "valid_from": "2026-01-01T00:00:00Z",
                 "valid_to": "2027-01-01T00:00:00Z", "share_bps": 6000},
                {"holder": "乙版权方", "valid_from": "2026-01-01T00:00:00Z",
                 "valid_to": "2027-01-01T00:00:00Z", "share_bps": 4000},
            ]
        },
    )
    rights.raise_for_status()

    airing_01 = f"C-{TAG}-01"
    airing_02 = f"C-{TAG}-02"
    airing_03 = f"C-{TAG}-03"
    for no, start, end in [
        (airing_01, "2026-01-15T00:00:00Z", "2026-01-15T00:00:10Z"),   # 10s
        (airing_02, "2026-01-20T12:00:00Z", "2026-01-20T12:01:00Z"),   # 60s
    ]:
        response = client.post(
            "/airings", json={"airing_no": no, "track_id": track_id, "start": start, "end": end}
        )
        response.raise_for_status()

    # ------------------------------------------------------------ 2. 建批
    created = client.post("/batches", json={"month": "2026-01", "track_id": track_id})
    created.raise_for_status()
    batch = created.json()
    batch_id = batch["batch_id"]
    show("建批：按 2026-01 + 曲目冻结带行号应报明细", batch)
    assert_eq(created.status_code, 201, "建批状态码")
    assert_eq(batch["result"], "created", "建批结果")
    assert_eq(batch["line_count"], 4, "明细行数")
    assert_eq(batch["totals"]["due_seconds"], 70, "应报总秒数（10+60=70，全部分摊）")

    jia_01 = line_no_of(batch, airing_01, "甲版权方")
    yi_01 = line_no_of(batch, airing_01, "乙版权方")
    jia_02 = line_no_of(batch, airing_02, "甲版权方")
    yi_02 = line_no_of(batch, airing_02, "乙版权方")
    assert_eq(
        {(l["line_no"], l["holder"], l["due_seconds"]) for l in batch["lines"]},
        {
            (jia_01, "甲版权方", 6),   # 10s × 60%
            (yi_01, "乙版权方", 4),    # 10s × 40%
            (jia_02, "甲版权方", 36),  # 60s × 60%
            (yi_02, "乙版权方", 24),   # 60s × 40%
        },
        "四行的行号/权利人/应报秒数",
    )

    # ------------------------------------------------------------ 3. 第一次回执（分次）
    receipt_1_id = f"RCP-{TAG}-1"
    receipt_1_lines = [
        {"line_no": jia_01, "seconds": 6},    # A01 甲一次确认满
        {"line_no": yi_01, "seconds": 4},     # A01 乙一次确认满
        {"line_no": jia_02, "seconds": 20},   # A02 甲 36 秒先确认 20
    ]
    r1 = client.post(
        f"/batches/{batch_id}/receipts",
        json={"receipt_id": receipt_1_id, "lines": receipt_1_lines},
    )
    assert r1.status_code == 201, r1.text
    show("第一次回执：A01 两行结清，A02 甲先确认 20/36 秒", r1.json())

    batch_after_r1 = client.get(f"/batches/{batch_id}").json()
    assert_holder(batch_after_r1, "甲版权方", 42, 26, 16)
    assert_holder(batch_after_r1, "乙版权方", 28, 4, 24)

    # ------------------------------------------------------------ 4. 原样重送只计一次
    dup = client.post(
        f"/batches/{batch_id}/receipts",
        json={"receipt_id": receipt_1_id, "lines": receipt_1_lines},
    )
    show("回执原样重送", {"status_code": dup.status_code, "body": dup.json()})
    assert_eq(dup.status_code, 200, "重送状态码")
    assert_eq(dup.json()["status"], "duplicate_ignored", "重送状态")
    batch_dup = client.get(f"/batches/{batch_id}").json()
    assert_eq(batch_dup["totals"]["confirmed_seconds"], 30, "重送后已确认仍为 30")
    assert_eq(len(batch_dup["receipts"]), 1, "回执记录仍只有 1 张")

    # ------------------------------------------------------------ 5a. 同号内容有变 → 409
    conflict = client.post(
        f"/batches/{batch_id}/receipts",
        json={"receipt_id": receipt_1_id,
              "lines": [{"line_no": jia_01, "seconds": 6},
                        {"line_no": yi_01, "seconds": 4},
                        {"line_no": jia_02, "seconds": 21}]},  # 20 → 21
    )
    show("同 receipt_id 但内容有变", {"status_code": conflict.status_code,
                                      "detail": conflict.json().get("detail")})
    assert_eq(conflict.status_code, 409, "同号异文状态码")
    batch_conflict = client.get(f"/batches/{batch_id}").json()
    assert_eq(batch_conflict["totals"]["confirmed_seconds"], 30, "409 后确认量不变")
    assert_eq(len(batch_conflict["receipts"]), 1, "409 不新增回执")

    # ------------------------------------------------------------ 5b. 行号不属于该批 → 422 整份退回
    bad_line = client.post(
        f"/batches/{batch_id}/receipts",
        json={"receipt_id": f"RCP-{TAG}-BAD-LINE",
              "lines": [{"line_no": jia_02, "seconds": 5},
                        {"line_no": 9999, "seconds": 1}]},
    )
    show("行号不属于批次（夹带合法行）", {"status_code": bad_line.status_code,
                                      "detail": bad_line.json().get("detail")})
    assert_eq(bad_line.status_code, 422, "错行号状态码")
    assert "不属于批次" in bad_line.json()["detail"]
    batch_bad_line = client.get(f"/batches/{batch_id}").json()
    assert_eq(batch_bad_line["totals"]["confirmed_seconds"], 30, "错行号整份退回后确认量不变")

    # ------------------------------------------------------------ 5c. 累计超过本行应报 → 422
    # jia_02 已确认 20/36；本次再报 20 → 累计 40 > 36
    over_cap = client.post(
        f"/batches/{batch_id}/receipts",
        json={"receipt_id": f"RCP-{TAG}-BAD-CAP",
              "lines": [{"line_no": jia_02, "seconds": 20}]},
    )
    show("累计确认超过本行应报", {"status_code": over_cap.status_code,
                                  "detail": over_cap.json().get("detail")})
    assert_eq(over_cap.status_code, 422, "超额状态码")
    assert "超过本行应报" in over_cap.json()["detail"]
    batch_over = client.get(f"/batches/{batch_id}").json()
    jia02_line = next(l for l in batch_over["lines"] if l["line_no"] == jia_02)
    assert_eq(jia02_line["confirmed_seconds"], 20, "超额退回后该行仍为 20")

    # ------------------------------------------------------------ 6. 补录 + 换表，原批次快照不变
    backfill = client.post(
        "/airings",
        json={"airing_no": airing_03, "track_id": track_id,
              "start": "2026-01-25T00:00:00Z", "end": "2026-01-25T00:00:10Z"},
    )
    backfill.raise_for_status()
    swapped = client.put(
        f"/tracks/{track_id}/rights",
        json={
            "entries": [
                {"holder": "甲版权方", "valid_from": "2026-01-01T00:00:00Z",
                 "valid_to": "2027-01-01T00:00:00Z", "share_bps": 3000},
                {"holder": "乙版权方", "valid_from": "2026-01-01T00:00:00Z",
                 "valid_to": "2027-01-01T00:00:00Z", "share_bps": 7000},
            ]
        },
    )
    swapped.raise_for_status()

    frozen = client.get(f"/batches/{batch_id}").json()
    show("补录+换表后的原批次（仍按生成时明细核销）", frozen)
    assert_eq(frozen["rights_version_at_generation"], 1, "批次仍锁定建批时权利表版本")
    assert_eq(frozen["line_count"], 4, "批次行数不变")
    assert_eq(frozen["totals"]["due_seconds"], 70, "批次应报总额不变")
    assert_eq(frozen["totals"]["confirmed_seconds"], 30, "已确认量不受换表影响")
    assert_eq(
        {(l["line_no"], l["due_seconds"]) for l in frozen["lines"]},
        {(jia_01, 6), (yi_01, 4), (jia_02, 36), (yi_02, 24)},
        "各行应报秒数仍是生成时快照",
    )

    report = client.get(
        "/reports/monthly", params={"month": "2026-01", "track_id": track_id}
    ).json()
    report_track = next(t for t in report["tracks"] if t["track_id"] == track_id)
    live_holders = {h["holder"]: h["billable_seconds"] for h in report_track["holders"]}
    show("换表+补录后的实时月结报表（按新表 30/70 重算 80 秒）", live_holders)
    assert_eq(live_holders, {"甲版权方": 24, "乙版权方": 56}, "实时报表新口径")
    assert_eq(report_track["rights_version"], 2, "实时报表使用新权利表版本")

    # ------------------------------------------------------------ 7. 第二张回执补齐
    receipt_2_id = f"RCP-{TAG}-2"
    r2 = client.post(
        f"/batches/{batch_id}/receipts",
        json={"receipt_id": receipt_2_id,
              "lines": [{"line_no": jia_02, "seconds": 16},
                        {"line_no": yi_02, "seconds": 24}]},
    )
    assert r2.status_code == 201, r2.text
    show("第二次回执：补齐甲 16 秒与乙 24 秒", r2.json())

    final = client.get(f"/batches/{batch_id}").json()
    show("最终批次：按权利人的应报/已确认/待补", {
        "batch_id": final["batch_id"],
        "status": final["status"],
        "fully_confirmed": final["fully_confirmed"],
        "totals": final["totals"],
        "holders": final["holders"],
        "receipts": final["receipts"],
    })
    assert_eq(final["status"], "completed", "批次状态")
    assert_eq(final["fully_confirmed"], True, "全部行核销完毕")
    assert_holder(final, "甲版权方", 42, 42, 0)
    assert_holder(final, "乙版权方", 28, 28, 0)
    assert_eq([r["receipt_id"] for r in final["receipts"]],
              [receipt_1_id, receipt_2_id], "落库回执只有两张有效回执")

    print("\n全部演示断言通过：分次确认、重送幂等、三类退回、快照冻结、重启可续（见重启核对）。")
    print(f"DEMO_BATCH_ID={batch_id}")
    print(f"DEMO_TAG={TAG}")


if __name__ == "__main__":
    try:
        main()
    except (httpx.HTTPError, AssertionError) as exc:
        print(f"演示失败：{exc}", file=sys.stderr)
        sys.exit(1)
