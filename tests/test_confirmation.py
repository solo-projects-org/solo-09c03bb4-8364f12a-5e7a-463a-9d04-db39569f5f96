"""核销批次与分次确认的接口测试。

覆盖任务要求的全部规则：
- 按月+曲目建批，沿用月结规则生成带行号的应报明细（播出号/分段起止/权利人/秒数）；
- 分次确认累计、按权利人汇总应报/已确认/待补；
- receipt_id 原样重送只计一次；同号异文 409；
- 行号不属于该批、累计超应报 → 整份退回且保留原确认量（all-or-nothing）；
- 补录/换表后原批次快照不变；
- 重启（新连接/新 TestClient 指向同一文件库）后可继续核销；
- 并发回执串行化，不会突破行额度。
"""

from __future__ import annotations

import concurrent.futures

import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def client(tmp_path, monkeypatch):
    db_path = str(tmp_path / "test-confirmation.sqlite3")
    monkeypatch.setenv("DB_PATH", db_path)
    from app import main

    main.DB_PATH = db_path
    with TestClient(main.app) as test_client:
        yield test_client


def mk_track(client, name="核销曲目"):
    response = client.post("/tracks", json={"name": name})
    assert response.status_code == 201, response.text
    return response.json()["track_id"]


def put_rights(client, track_id, entries):
    response = client.put(f"/tracks/{track_id}/rights", json={"entries": entries})
    assert response.status_code == 200, response.text
    return response


def add_airing(client, airing_no, track_id, start, end):
    return client.post(
        "/airings",
        json={"airing_no": airing_no, "track_id": track_id, "start": start, "end": end},
    )


def create_batch(client, track_id, month="2026-01", path="/batches"):
    return client.post(path, json={"month": month, "track_id": track_id})


def post_receipt(client, batch_id, receipt_id, lines, path=None):
    if path is None:
        return client.post(
            f"/batches/{batch_id}/receipts",
            json={"receipt_id": receipt_id, "lines": lines},
        )
    return client.post(path, json={"batch_id": batch_id, "receipt_id": receipt_id, "lines": lines})


def line_map(batch):
    return {
        (line["airing_no"], line["holder"]): line
        for line in batch["lines"]
    }


def holder_map(batch):
    return {h["holder"]: h for h in batch["holders"]}


def test_batch_lines_follow_monthly_rules_with_numbered_rows(client):
    track_id = mk_track(client, "跨月核销曲目")
    put_rights(
        client,
        track_id,
        [
            {"holder": "甲版权方", "valid_from": "2026-01-01T00:00:00Z",
             "valid_to": "2027-01-01T00:00:00Z", "share_bps": 6000},
            {"holder": "乙版权方", "valid_from": "2026-01-01T00:00:00Z",
             "valid_to": "2027-01-01T00:00:00Z", "share_bps": 4000},
        ],
    )
    assert (
        add_airing(
            client, "CROSS-1", track_id,
            "2026-01-31T23:30:00Z", "2026-02-01T00:30:00Z",
        ).status_code
        == 201
    )

    response = create_batch(client, track_id)
    assert response.status_code == 201, response.text
    batch = response.json()
    assert batch["result"] == "created"
    assert batch["month"] == "2026-01"
    assert batch["track_id"] == track_id
    assert batch["batch_no"] == f"B202601-T{track_id}"
    assert batch["rights_version_at_generation"] == 1
    assert batch["line_count"] == 2
    assert [line["line_no"] for line in batch["lines"]] == [1, 2]
    assert batch["totals"]["due_seconds"] == 1800
    assert batch["totals"]["confirmed_seconds"] == 0
    assert batch["totals"]["pending_seconds"] == 1800

    by_key = line_map(batch)
    jia = by_key[("CROSS-1", "甲版权方")]
    yi = by_key[("CROSS-1", "乙版权方")]
    # 1 月可见段 [01-31 23:30, 02-01 00:00) 共 1800 秒，60/40 → 1080 / 720
    assert jia["due_seconds"] == 1080
    assert yi["due_seconds"] == 720
    for line in (jia, yi):
        assert line["airing_no"] == "CROSS-1"
        assert line["airing_start"] == "2026-01-31T23:30:00Z"
        assert line["airing_end"] == "2026-02-01T00:30:00Z"
        assert line["start"] == "2026-01-31T23:30:00Z"
        assert line["end"] == "2026-02-01T00:00:00Z"
        assert line["segment_start"] == line["start"]
        assert line["segment_end"] == line["end"]
        assert line["confirmed_seconds"] == 0
        assert line["pending_seconds"] == line["due_seconds"]
        assert line["share_bps"] in (6000, 4000)

    holders = holder_map(batch)
    assert holders["甲版权方"]["due_seconds"] == 1080
    assert holders["甲版权方"]["confirmed_seconds"] == 0
    assert holders["甲版权方"]["pending_seconds"] == 1080
    # 别名与规范字段同义，便于不同调用方对账
    assert holders["甲版权方"]["billable_seconds"] == 1080
    assert holders["甲版权方"]["remaining_seconds"] == 1080
    assert holders["乙版权方"]["due_seconds"] == 720
    assert batch["id"] == batch["batch_id"]
    assert batch["receipts"] == []


def test_batch_includes_unclaimed_context_seconds(client):
    track_id = mk_track(client, "余量曲目")
    put_rights(
        client, track_id,
        [{"holder": "甲", "valid_from": "2026-01-01T00:00:00Z",
          "valid_to": "2026-02-01T00:00:00Z", "share_bps": 6000}],
    )
    add_airing(client, "U-1", track_id, "2026-01-15T00:00:00Z", "2026-01-15T00:00:10Z")
    batch = create_batch(client, track_id).json()
    # 10 秒 × 60% = 6 秒应报，4 秒待认领（不产生权利人行）
    assert batch["line_count"] == 1
    assert batch["lines"][0]["due_seconds"] == 6
    assert batch["totals"]["unclaimed_seconds"] == 4
    assert batch["totals"]["deferred_seconds"] == 0


def test_split_confirmations_accumulate_and_complete_batch(client):
    track_id = mk_track(client)
    put_rights(
        client, track_id,
        [{"holder": "甲", "valid_from": "2026-01-01T00:00:00Z",
          "valid_to": "2027-01-01T00:00:00Z", "share_bps": 10000}],
    )
    add_airing(client, "S-1", track_id, "2026-01-10T00:00:00Z", "2026-01-10T00:01:00Z")
    batch_id = create_batch(client, track_id).json()["batch_id"]
    line_no = 1

    first = post_receipt(client, batch_id, "RCP-1", [{"line_no": line_no, "seconds": 20}])
    assert first.status_code == 201, first.text
    body = first.json()
    assert body["status"] == "accepted"
    assert body["receipt_lines"] == [{"line_no": 1, "seconds": 20}]
    assert body["line_totals"][0]["confirmed_seconds"] == 20
    assert body["line_totals"][0]["pending_seconds"] == 40
    assert body["holders"][0]["confirmed_seconds"] == 20
    assert body["batch_totals"]["due_seconds"] == 60
    assert body["batch_totals"]["confirmed_seconds"] == 20
    assert body["batch_totals"]["pending_seconds"] == 40
    assert body["batch_totals"]["billable_seconds"] == 60
    assert body["batch_totals"]["remaining_seconds"] == 40
    assert body["batch_totals"]["unclaimed_seconds"] == 0
    assert body["batch_totals"]["deferred_seconds"] == 0

    detail = client.get(f"/batches/{batch_id}").json()
    assert detail["status"] == "open"
    assert detail["fully_confirmed"] is False
    assert detail["lines"][0]["confirmed_seconds"] == 20
    assert len(detail["receipts"]) == 1
    assert detail["receipts"][0]["receipt_id"] == "RCP-1"

    second = post_receipt(client, batch_id, "RCP-2", [{"line_no": line_no, "seconds": 40}])
    assert second.status_code == 201, second.text
    assert second.json()["status"] == "accepted"

    final = client.get(f"/batches/{batch_id}").json()
    assert final["lines"][0]["confirmed_seconds"] == 60
    assert final["lines"][0]["pending_seconds"] == 0
    assert holder_map(final)["甲"]["pending_seconds"] == 0
    assert final["totals"]["confirmed_seconds"] == 60
    assert final["status"] == "completed"
    assert final["fully_confirmed"] is True
    assert [r["receipt_id"] for r in final["receipts"]] == ["RCP-1", "RCP-2"]

    receipts = client.get(f"/batches/{batch_id}/receipts")
    assert receipts.status_code == 200
    assert len(receipts.json()["receipts"]) == 2


def test_identical_receipt_resend_counts_once(client):
    track_id = mk_track(client)
    put_rights(
        client, track_id,
        [{"holder": "甲", "valid_from": "2026-01-01T00:00:00Z",
          "valid_to": "2027-01-01T00:00:00Z", "share_bps": 10000}],
    )
    add_airing(client, "D-1", track_id, "2026-01-10T00:00:00Z", "2026-01-10T00:01:00Z")
    batch_id = create_batch(client, track_id).json()["batch_id"]
    payload = [{"line_no": 1, "seconds": 30}]

    assert post_receipt(client, batch_id, "DUP-1", payload).status_code == 201
    repeat = post_receipt(client, batch_id, "DUP-1", payload)
    assert repeat.status_code == 200, repeat.text
    repeat_json = repeat.json()
    assert repeat_json["status"] == "duplicate_ignored"
    assert repeat_json["batch_totals"]["confirmed_seconds"] == 30

    detail = client.get(f"/batches/{batch_id}").json()
    assert detail["lines"][0]["confirmed_seconds"] == 30  # 没有重复累加
    assert len(detail["receipts"]) == 1  # 重送不新增回执记录


def test_same_receipt_id_changed_content_is_409_and_keeps_totals(client):
    track_id = mk_track(client)
    put_rights(
        client, track_id,
        [{"holder": "甲", "valid_from": "2026-01-01T00:00:00Z",
          "valid_to": "2027-01-01T00:00:00Z", "share_bps": 10000}],
    )
    add_airing(client, "C-1", track_id, "2026-01-10T00:00:00Z", "2026-01-10T00:01:00Z")
    batch_id = create_batch(client, track_id).json()["batch_id"]

    assert post_receipt(client, batch_id, "SAME-1", [{"line_no": 1, "seconds": 30}]).status_code == 201
    conflict = post_receipt(client, batch_id, "SAME-1", [{"line_no": 1, "seconds": 31}])
    assert conflict.status_code == 409, conflict.text
    assert "内容不同" in conflict.json()["detail"]

    detail = client.get(f"/batches/{batch_id}").json()
    assert detail["lines"][0]["confirmed_seconds"] == 30
    assert len(detail["receipts"]) == 1


def test_unknown_line_no_rejects_whole_receipt(client):
    track_id = mk_track(client)
    put_rights(
        client, track_id,
        [{"holder": "甲", "valid_from": "2026-01-01T00:00:00Z",
          "valid_to": "2027-01-01T00:00:00Z", "share_bps": 10000}],
    )
    add_airing(client, "N-1", track_id, "2026-01-10T00:00:00Z", "2026-01-10T00:00:10Z")
    add_airing(client, "N-2", track_id, "2026-01-11T00:00:00Z", "2026-01-11T00:00:10Z")
    batch = create_batch(client, track_id).json()
    batch_id = batch["batch_id"]
    assert batch["line_count"] == 2

    bad = post_receipt(
        client, batch_id, "BAD-LINE",
        [{"line_no": 1, "seconds": 5}, {"line_no": 999, "seconds": 5}],
    )
    assert bad.status_code == 422, bad.text
    assert "行号 999 不属于批次" in bad.json()["detail"]

    detail = client.get(f"/batches/{batch_id}").json()
    # 同一回执里合法的第 1 行也必须随整份退回而不生效
    assert all(line["confirmed_seconds"] == 0 for line in detail["lines"])
    assert detail["receipts"] == []


def test_over_cap_rejects_whole_receipt_and_preserves_prior_confirms(client):
    track_id = mk_track(client)
    put_rights(
        client, track_id,
        [{"holder": "甲", "valid_from": "2026-01-01T00:00:00Z",
          "valid_to": "2027-01-01T00:00:00Z", "share_bps": 10000}],
    )
    add_airing(client, "O-1", track_id, "2026-01-10T00:00:00Z", "2026-01-10T00:00:10Z")
    add_airing(client, "O-2", track_id, "2026-01-11T00:00:00Z", "2026-01-11T00:00:10Z")
    batch = create_batch(client, track_id).json()
    batch_id = batch["batch_id"]
    line1 = batch["lines"][0]["line_no"]
    line2 = batch["lines"][1]["line_no"]
    assert (line1, line2) == (1, 2)

    assert post_receipt(client, batch_id, "OK-1", [{"line_no": line1, "seconds": 6}]).status_code == 201

    # 已有 6 + 本次 5 = 11 > 应报 10 → 整份退回
    over = post_receipt(client, batch_id, "OVER-1", [{"line_no": line1, "seconds": 5}])
    assert over.status_code == 422, over.text
    assert "超过本行应报" in over.json()["detail"]

    # 一张回执跨两行，其中一行超额：两行都不得入账
    mixed = post_receipt(
        client, batch_id, "OVER-2",
        [{"line_no": line1, "seconds": 4}, {"line_no": line2, "seconds": 11}],
    )
    assert mixed.status_code == 422, mixed.text
    assert "行号 2" in mixed.json()["detail"]

    # 从零直接超额同样退回
    direct = post_receipt(client, batch_id, "OVER-3", [{"line_no": line2, "seconds": 11}])
    assert direct.status_code == 422

    detail = client.get(f"/batches/{batch_id}").json()
    by_no = {line["line_no"]: line for line in detail["lines"]}
    assert by_no[line1]["confirmed_seconds"] == 6
    assert by_no[line2]["confirmed_seconds"] == 0
    assert [r["receipt_id"] for r in detail["receipts"]] == ["OK-1"]


def test_receipt_field_level_validation(client):
    track_id = mk_track(client)
    put_rights(
        client, track_id,
        [{"holder": "甲", "valid_from": "2026-01-01T00:00:00Z",
          "valid_to": "2027-01-01T00:00:00Z", "share_bps": 10000}],
    )
    add_airing(client, "V-1", track_id, "2026-01-10T00:00:00Z", "2026-01-10T00:01:00Z")
    batch_id = create_batch(client, track_id).json()["batch_id"]

    bad_bodies = [
        {"receipt_id": "B1", "lines": []},
        {"receipt_id": "B2", "lines": [{"line_no": 1, "seconds": 0}]},
        {"receipt_id": "B3", "lines": [{"line_no": 1, "seconds": -3}]},
        {"receipt_id": "B4", "lines": [{"line_no": 1, "seconds": 1.5}]},
        {"receipt_id": "B5", "lines": [{"line_no": 1, "seconds": "10"}]},
        {"receipt_id": "B6", "lines": [{"line_no": 1, "seconds": True}]},
        {"receipt_id": "B7", "lines": [{"line_no": 0, "seconds": 5}]},
        {"receipt_id": "B8", "lines": [{"line_no": "1", "seconds": 5}]},
        {"receipt_id": "B9", "lines": [{"line_no": 1, "seconds": 5},
                                        {"line_no": 1, "seconds": 2}]},
        {"receipt_id": "   ", "lines": [{"line_no": 1, "seconds": 5}]},
        {"lines": [{"line_no": 1, "seconds": 5}]},  # 缺 receipt_id
        {"receipt_id": "B11", "lines": [{"line_no": 1, "seconds": 5}], "extra": 1},
    ]
    for body in bad_bodies:
        response = client.post(f"/batches/{batch_id}/receipts", json=body)
        assert response.status_code == 422, (body, response.status_code, response.text)

    # 类型错误的行元素
    response = client.post(
        f"/batches/{batch_id}/receipts",
        json={"receipt_id": "B12", "lines": ["not-an-object"]},
    )
    assert response.status_code == 422

    detail = client.get(f"/batches/{batch_id}").json()
    assert detail["lines"][0]["confirmed_seconds"] == 0
    assert detail["receipts"] == []


def test_batch_snapshot_remains_frozen_after_backfill_and_rights_swap(client):
    track_id = mk_track(client, "快照曲目")
    put_rights(
        client, track_id,
        [{"holder": "甲", "valid_from": "2026-01-01T00:00:00Z",
          "valid_to": "2027-01-01T00:00:00Z", "share_bps": 10000}],
    )
    add_airing(client, "OLD-1", track_id, "2026-01-10T00:00:00Z", "2026-01-10T00:01:00Z")

    batch = create_batch(client, track_id).json()
    batch_id = batch["batch_id"]
    assert batch["rights_version_at_generation"] == 1
    assert batch["lines"][0]["due_seconds"] == 60

    # 建批之后补录一条新播出，并把权利表换成 30/70
    assert add_airing(
        client, "NEW-1", track_id, "2026-01-20T00:00:00Z", "2026-01-20T00:00:30Z"
    ).status_code == 201
    swapped = put_rights(
        client, track_id,
        [
            {"holder": "甲", "valid_from": "2026-01-01T00:00:00Z",
             "valid_to": "2027-01-01T00:00:00Z", "share_bps": 3000},
            {"holder": "乙", "valid_from": "2026-01-01T00:00:00Z",
             "valid_to": "2027-01-01T00:00:00Z", "share_bps": 7000},
        ],
    )
    assert swapped.status_code == 200

    # 原批次仍是生成时的 v1 快照：一行、甲、应报 60
    frozen = client.get(f"/batches/{batch_id}").json()
    assert frozen["rights_version_at_generation"] == 1
    assert frozen["line_count"] == 1
    assert frozen["lines"][0]["holder"] == "甲"
    assert frozen["lines"][0]["due_seconds"] == 60
    assert frozen["totals"]["due_seconds"] == 60

    # 实时月结报表已按新表 + 补录重算：90 秒 → 甲 27 / 乙 63
    report = client.get("/reports/monthly", params={"month": "2026-01", "track_id": track_id}).json()
    track_report = report["tracks"][0]
    assert {h["holder"]: h["billable_seconds"] for h in track_report["holders"]} == {
        "甲": 27, "乙": 63,
    }
    assert track_report["rights_version"] == 2

    # 仍按旧批次的 60 秒额度完成核销（新表口径与此无关）
    receipt = post_receipt(client, batch_id, "FREEZE-1", [{"line_no": 1, "seconds": 60}])
    assert receipt.status_code == 201, receipt.text
    final = client.get(f"/batches/{batch_id}").json()
    assert final["status"] == "completed"
    assert final["lines"][0]["confirmed_seconds"] == 60

    # 同一 (曲目, 月份) 再建批返回原批次，不产生第二份快照
    again = create_batch(client, track_id)
    assert again.status_code == 200
    assert again.json()["result"] == "existing"
    assert again.json()["batch_id"] == batch_id


def test_batch_and_receipt_404_and_bad_month(client):
    assert client.get("/batches/999").status_code == 404
    assert client.get("/confirmation-batches/999").status_code == 404
    assert client.get("/batches/999/receipts").status_code == 404
    assert post_receipt(client, 999, "X", [{"line_no": 1, "seconds": 1}]).status_code == 404
    assert create_batch(client, 999).status_code == 404
    assert create_batch(client, 1, month="2026-13").status_code == 422
    assert client.get("/batches", params={"month": "nope"}).status_code == 422


def test_alias_routes_and_list_filters(client):
    track_id = mk_track(client, "别名曲目")
    put_rights(
        client, track_id,
        [{"holder": "甲", "valid_from": "2026-01-01T00:00:00Z",
          "valid_to": "2027-01-01T00:00:00Z", "share_bps": 10000}],
    )
    add_airing(client, "A-1", track_id, "2026-01-01T00:00:00Z", "2026-01-01T00:00:10Z")

    created = create_batch(client, track_id, path="/confirmation-batches")
    assert created.status_code == 201, created.text
    batch_id = created.json()["batch_id"]

    assert client.get(f"/confirmation-batches/{batch_id}").status_code == 200
    assert client.get("/confirmation-batches").status_code == 200

    listed = client.get("/batches", params={"month": "2026-01", "track_id": track_id}).json()
    assert [b["batch_id"] for b in listed] == [batch_id]
    by_month = client.get("/batches", params={"month": "2026-01"}).json()
    assert any(b["batch_id"] == batch_id for b in by_month)
    by_track = client.get("/batches", params={"track_id": track_id}).json()
    assert [b["batch_id"] for b in by_track] == [batch_id]

    # 顶层 /receipts 入口与嵌套路径等价
    top = post_receipt(
        client, batch_id, "TOP-1", [{"line_no": 1, "seconds": 4}], path="/receipts"
    )
    assert top.status_code == 201, top.text
    detail = client.get(f"/batches/{batch_id}").json()
    assert detail["lines"][0]["confirmed_seconds"] == 4


def test_state_survives_new_client_like_restart(client):
    """用同一文件库新建 TestClient，等价于服务重启后重新打开数据库。"""
    from app import main

    track_id = mk_track(client, "重启曲目")
    put_rights(
        client, track_id,
        [{"holder": "甲", "valid_from": "2026-01-01T00:00:00Z",
          "valid_to": "2027-01-01T00:00:00Z", "share_bps": 10000}],
    )
    add_airing(client, "R-1", track_id, "2026-01-10T00:00:00Z", "2026-01-10T00:01:00Z")
    batch_id = create_batch(client, track_id).json()["batch_id"]
    assert post_receipt(client, batch_id, "BEFORE-RESTART", [{"line_no": 1, "seconds": 25}]).status_code == 201

    # 模拟进程重启：丢弃旧客户端（连接随请求关闭），用同一 DB_PATH 启动新应用客户端
    with TestClient(main.app) as restarted:
        detail = restarted.get(f"/batches/{batch_id}")
        assert detail.status_code == 200
        body = detail.json()
        assert body["lines"][0]["confirmed_seconds"] == 25
        assert body["receipts"][0]["receipt_id"] == "BEFORE-RESTART"

        # 重启后接着分次核销剩余 35 秒
        resume = restarted.post(
            f"/batches/{batch_id}/receipts",
            json={"receipt_id": "AFTER-RESTART", "lines": [{"line_no": 1, "seconds": 35}]},
        )
        assert resume.status_code == 201, resume.text
        final = restarted.get(f"/batches/{batch_id}").json()
        assert final["lines"][0]["confirmed_seconds"] == 60
        assert final["status"] == "completed"

    # 原客户端再查也能看到新客户端提交的结果（同一持久化文件）
    final = client.get(f"/batches/{batch_id}").json()
    assert final["lines"][0]["confirmed_seconds"] == 60


def test_concurrent_receipts_are_serialized_without_over_cap(client):
    track_id = mk_track(client, "并发核销曲目")
    put_rights(
        client, track_id,
        [{"holder": "甲", "valid_from": "2026-01-01T00:00:00Z",
          "valid_to": "2027-01-01T00:00:00Z", "share_bps": 10000}],
    )
    add_airing(client, "P-1", track_id, "2026-01-01T00:00:00Z", "2026-01-01T00:01:40Z")
    batch_id = create_batch(client, track_id).json()["batch_id"]
    assert client.get(f"/batches/{batch_id}").json()["lines"][0]["due_seconds"] == 100

    def submit(index: int) -> int:
        response = client.post(
            f"/batches/{batch_id}/receipts",
            json={"receipt_id": f"CONC-{index}", "lines": [{"line_no": 1, "seconds": 10}]},
        )
        return response.status_code

    with concurrent.futures.ThreadPoolExecutor(max_workers=12) as pool:
        codes = list(pool.map(submit, range(12)))

    assert codes.count(201) == 10, codes
    assert codes.count(422) == 2, codes
    detail = client.get(f"/batches/{batch_id}").json()
    assert detail["lines"][0]["confirmed_seconds"] == 100
    assert len(detail["receipts"]) == 10
