"""接口集成测试：跨月、换表、补录、幂等、快照与校验。"""

from __future__ import annotations

from datetime import UTC

import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def client(tmp_path, monkeypatch):
    db_path = str(tmp_path / "test.sqlite3")
    monkeypatch.setenv("DB_PATH", db_path)
    from app import main

    main.DB_PATH = db_path
    with TestClient(main.app) as test_client:
        yield test_client


def mk_track(client, name="曲目"):
    response = client.post("/tracks", json={"name": name})
    assert response.status_code == 201, response.text
    return response.json()["track_id"]


def put_rights(client, track_id, entries):
    response = client.put(f"/tracks/{track_id}/rights", json={"entries": entries})
    return response


def add_airing(client, airing_no, track_id, start, end):
    return client.post(
        "/airings",
        json={"airing_no": airing_no, "track_id": track_id, "start": start, "end": end},
    )


def holder_seconds(report, track_id):
    for track in report["tracks"]:
        if track["track_id"] == track_id:
            return {h["holder"]: h["billable_seconds"] for h in track["holders"]}
    raise AssertionError("track not in report")


def test_cross_month_airing_is_clipped_to_month(client):
    track_id = mk_track(client)
    put_rights(
        client,
        track_id,
        [
            {
                "holder": "甲",
                "valid_from": "2026-01-01T00:00:00Z",
                "valid_to": "2027-01-01T00:00:00Z",
                "share_bps": 10000,
            }
        ],
    )
    # 1 月 31 日 23:30 到 2 月 1 日 00:30，共 3600 秒
    assert (
        add_airing(
            client, "A-001", track_id, "2026-01-31T23:30:00Z", "2026-02-01T00:30:00Z"
        ).status_code
        == 201
    )

    january = client.get("/reports/monthly", params={"month": "2026-01"}).json()
    february = client.get("/reports/monthly", params={"month": "2026-02"}).json()
    assert holder_seconds(january, track_id) == {"甲": 1800}
    assert holder_seconds(february, track_id) == {"甲": 1800}
    # 两段在月内的可见区间都应正确
    assert january["tracks"][0]["billable_seconds"] == 1800
    assert february["tracks"][0]["billable_seconds"] == 1800


def test_rights_change_mid_airing_splits_by_share(client):
    track_id = mk_track(client)
    put_rights(
        client,
        track_id,
        [
            {
                "holder": "甲",
                "valid_from": "2026-01-01T00:00:00Z",
                "valid_to": "2026-01-01T01:00:00Z",
                "share_bps": 6000,
            },
            {
                "holder": "乙",
                "valid_from": "2026-01-01T01:00:00Z",
                "valid_to": "2026-01-02T00:00:00Z",
                "share_bps": 4000,
            },
        ],
    )
    # [00:00, 02:00) 共 7200 秒，前 3600 秒甲 60%（2160），后 3600 秒乙 40%（1440）
    assert (
        add_airing(
            client, "A-002", track_id, "2026-01-01T00:00:00Z", "2026-01-01T02:00:00Z"
        ).status_code
        == 201
    )
    report = client.get("/reports/monthly", params={"month": "2026-01"}).json()
    assert holder_seconds(report, track_id) == {"甲": 2160, "乙": 1440}


def test_under_100pct_reports_unclaimed_with_airing_and_bounds(client):
    track_id = mk_track(client)
    put_rights(
        client,
        track_id,
        [
            {
                "holder": "甲",
                "valid_from": "2026-01-01T00:00:00Z",
                "valid_to": "2026-02-01T00:00:00Z",
                "share_bps": 6000,
            }
        ],
    )
    add_airing(
        client, "A-003", track_id, "2026-01-01T00:00:00Z", "2026-01-01T00:00:10Z"
    )
    report = client.get("/reports/monthly", params={"month": "2026-01"}).json()
    track = report["tracks"][0]
    assert track["holders"] == [{"holder": "甲", "billable_seconds": 6}]
    assert track["unclaimed_seconds"] == 4
    assert track["unclaimed_segments"][0]["airing_no"] == "A-003"
    assert track["unclaimed_segments"][0]["start"] == "2026-01-01T00:00:00Z"
    assert track["unclaimed_segments"][0]["end"] == "2026-01-01T00:00:10Z"


def test_over_100pct_defers_entire_segment(client):
    track_id = mk_track(client)
    put_rights(
        client,
        track_id,
        [
            {
                "holder": "甲",
                "valid_from": "2026-01-01T00:00:00Z",
                "valid_to": "2026-02-01T00:00:00Z",
                "share_bps": 6000,
            },
            {
                "holder": "乙",
                "valid_from": "2026-01-01T00:00:00Z",
                "valid_to": "2026-02-01T00:00:00Z",
                "share_bps": 5000,
            },
        ],
    )
    add_airing(
        client, "A-004", track_id, "2026-01-05T00:00:00Z", "2026-01-05T00:01:00Z"
    )
    report = client.get("/reports/monthly", params={"month": "2026-01"}).json()
    track = report["tracks"][0]
    assert holder_seconds(report, track_id) == {"甲": 0, "乙": 0}
    assert track["deferred_seconds"] == 60
    assert track["deferred_segments"][0]["airing_no"] == "A-004"
    assert track["deferred_segments"][0]["reason"] == "over_10000_bps"


def test_airing_idempotency_and_conflict(client):
    track_id = mk_track(client)
    payload = {
        "airing_no": "A-005",
        "track_id": track_id,
        "start": "2026-01-01T00:00:00Z",
        "end": "2026-01-01T00:00:30Z",
    }
    first = client.post("/airings", json=payload)
    duplicate = client.post("/airings", json=payload)
    assert first.status_code == 201
    assert first.json()["status"] == "created"
    assert duplicate.status_code == 200
    assert duplicate.json()["status"] == "duplicate_ignored"

    conflicting = dict(payload, end="2026-01-01T00:00:31Z")
    response = client.post("/airings", json=conflicting)
    assert response.status_code == 409
    # 原记录未被覆盖
    report = client.get("/reports/monthly", params={"month": "2026-01"}).json()
    assert report["totals"]["deferred_seconds"] == 0


def test_invalid_rights_set_keeps_previous_table(client):
    track_id = mk_track(client)
    good = [
        {
            "holder": "甲",
            "valid_from": "2026-01-01T00:00:00Z",
            "valid_to": "2026-02-01T00:00:00Z",
            "share_bps": 10000,
        }
    ]
    assert put_rights(client, track_id, good).status_code == 200

    overlapping = [
        {
            "holder": "甲",
            "valid_from": "2026-01-01T00:00:00Z",
            "valid_to": "2026-02-01T00:00:00Z",
            "share_bps": 5000,
        },
        {
            "holder": "甲",
            "valid_from": "2026-01-31T00:00:00Z",
            "valid_to": "2026-03-01T00:00:00Z",
            "share_bps": 5000,
        },
    ]
    response = put_rights(client, track_id, overlapping)
    assert response.status_code == 422
    assert "沿用旧表" in response.json()["detail"]

    current = client.get(f"/tracks/{track_id}/rights").json()
    assert current["rights_version"] == 1
    assert current["entries"][0]["holder"] == "甲"

    add_airing(
        client, "A-006", track_id, "2026-01-01T00:00:00Z", "2026-01-01T00:00:10Z"
    )
    report = client.get("/reports/monthly", params={"month": "2026-01"}).json()
    assert holder_seconds(report, track_id) == {"甲": 10}


def test_backfill_entered_before_swap_is_recomputed_with_new_table(client):
    track_id = mk_track(client)
    put_rights(
        client,
        track_id,
        [
            {
                "holder": "甲",
                "valid_from": "2026-01-01T00:00:00Z",
                "valid_to": "2027-01-01T00:00:00Z",
                "share_bps": 10000,
            }
        ],
    )
    # 换表期间补录了一条旧月份播出
    add_airing(
        client, "A-007", track_id, "2026-01-10T00:00:00Z", "2026-01-10T00:01:00Z"
    )

    new_table = [
        {
            "holder": "甲",
            "valid_from": "2026-01-01T00:00:00Z",
            "valid_to": "2027-01-01T00:00:00Z",
            "share_bps": 3000,
        },
        {
            "holder": "乙",
            "valid_from": "2026-01-01T00:00:00Z",
            "valid_to": "2027-01-01T00:00:00Z",
            "share_bps": 7000,
        },
    ]
    assert put_rights(client, track_id, new_table).status_code == 200

    report = client.get("/reports/monthly", params={"month": "2026-01"}).json()
    # 已入库的补录按新表 30/70 重新核算
    assert holder_seconds(report, track_id) == {"甲": 18, "乙": 42}
    assert report["tracks"][0]["rights_version"] == 2


def test_segment_can_be_partly_unclaimed_and_partly_deferred(client):
    track_id = mk_track(client)
    put_rights(
        client,
        track_id,
        [
            {
                "holder": "甲",
                "valid_from": "2026-01-01T00:00:00Z",
                "valid_to": "2026-02-01T00:00:00Z",
                "share_bps": 6000,
            },
            {
                "holder": "乙",
                "valid_from": "2026-01-16T00:00:00Z",
                "valid_to": "2026-02-01T00:00:00Z",
                "share_bps": 5000,
            },
        ],
    )
    add_airing(
        client, "A-009", track_id, "2026-01-15T23:59:30Z", "2026-01-16T00:00:30Z"
    )
    report = client.get("/reports/monthly", params={"month": "2026-01"}).json()
    track = report["tracks"][0]
    # 前 30 秒只有甲 60%：18 秒可报、12 秒待认领；后 30 秒甲乙合计 110%：整段暂缓
    assert holder_seconds(report, track_id) == {"甲": 18, "乙": 0}
    assert track["unclaimed_seconds"] == 12
    assert track["deferred_seconds"] == 30
    assert track["unclaimed_segments"][0]["end"] == "2026-01-16T00:00:00Z"
    assert track["deferred_segments"][0]["start"] == "2026-01-16T00:00:00Z"
    assert track["deferred_segments"][0]["airing_no"] == "A-009"


def test_query_reads_single_snapshot_during_swap(client, monkeypatch):
    """换表事务提交到一半时查询，不能看到“半份新表”。"""
    import app.db as db_mod

    track_id = mk_track(client)
    put_rights(
        client,
        track_id,
        [
            {
                "holder": "甲",
                "valid_from": "2026-01-01T00:00:00Z",
                "valid_to": "2027-01-01T00:00:00Z",
                "share_bps": 10000,
            }
        ],
    )
    add_airing(
        client, "A-008", track_id, "2026-01-10T00:00:00Z", "2026-01-10T00:01:00Z"
    )

    # 手工开一个写事务并插入新表但暂不提交，此时查询应仍读旧快照。
    from app import main

    writer = db_mod.open_conn(main.DB_PATH)
    writer.execute("BEGIN IMMEDIATE")
    writer.execute(
        "UPDATE rights_sets SET is_current = 0 WHERE track_id = ? AND is_current = 1",
        (track_id,),
    )
    set_id = writer.execute(
        "INSERT INTO rights_sets (track_id, version, is_current, created_at_s) VALUES (?, 2, 1, 0)",
        (track_id,),
    ).lastrowid
    writer.execute(
        "INSERT INTO rights_entries (set_id, holder, valid_from_s, valid_to_s, share_bps) VALUES (?, '乙', 0, 2208988800, 10000)",
        (set_id,),
    )

    report = client.get("/reports/monthly", params={"month": "2026-01"}).json()
    assert report["tracks"][0]["rights_version"] == 1
    assert holder_seconds(report, track_id) == {"甲": 60}

    writer.execute("COMMIT")
    writer.close()

    report = client.get("/reports/monthly", params={"month": "2026-01"}).json()
    assert report["tracks"][0]["rights_version"] == 2
    assert holder_seconds(report, track_id) == {"乙": 60}


def test_bad_month_rejected(client):
    assert (
        client.get("/reports/monthly", params={"month": "2026-13"}).status_code == 422
    )
    assert (
        client.get("/reports/monthly", params={"month": "not-a-month"}).status_code
        == 422
    )


def test_unknown_track_filter_is_404(client):
    assert (
        client.get(
            "/reports/monthly", params={"month": "2026-01", "track_id": 999}
        ).status_code
        == 404
    )


def test_unknown_track_endpoints_are_404(client):
    assert client.get("/tracks/999/rights").status_code == 404
    assert (
        put_rights(
            client,
            999,
            [
                {
                    "holder": "甲",
                    "valid_from": "2026-01-01T00:00:00Z",
                    "valid_to": "2026-02-01T00:00:00Z",
                    "share_bps": 10000,
                }
            ],
        ).status_code
        == 404
    )
    assert (
        add_airing(
            client, "A-404", 999, "2026-01-01T00:00:00Z", "2026-01-01T00:00:10Z"
        ).status_code
        == 404
    )


def test_bad_airing_time_rejected(client):
    track_id = mk_track(client)
    bad_end = add_airing(
        client, "A-010", track_id, "2026-01-01T00:00:10Z", "2026-01-01T00:00:10Z"
    )
    fractional = add_airing(
        client, "A-011", track_id, "2026-01-01T00:00:00Z", "2026-01-01T00:00:00.5Z"
    )
    naive_accepted = add_airing(
        client, "A-012", track_id, "2026-01-01 00:00:00", "2026-01-01 00:00:10"
    )
    assert bad_end.status_code == 422
    assert fractional.status_code == 422
    assert naive_accepted.status_code == 201  # 无时区按 UTC 解释


def test_rights_field_level_validation(client):
    track_id = mk_track(client)
    cases = [
        [[], "非空"],
        [
            [
                {
                    "holder": " ",
                    "valid_from": "2026-01-01T00:00:00Z",
                    "valid_to": "2026-02-01T00:00:00Z",
                    "share_bps": 10000,
                }
            ],
            "holder",
        ],
        [
            [
                {
                    "holder": "甲",
                    "valid_from": "2026-02-01T00:00:00Z",
                    "valid_to": "2026-01-01T00:00:00Z",
                    "share_bps": 10000,
                }
            ],
            "结束",
        ],
        [
            [
                {
                    "holder": "甲",
                    "valid_from": "2026-01-01T00:00:00Z",
                    "valid_to": "2026-02-01T00:00:00Z",
                    "share_bps": -1,
                }
            ],
            "share_bps",
        ],
        [
            [
                {
                    "holder": "甲",
                    "valid_from": "2026-01-01T00:00:00Z",
                    "valid_to": "2026-02-01T00:00:00Z",
                    "share_bps": 10001,
                }
            ],
            "share_bps",
        ],
        [
            [
                {
                    "holder": "甲",
                    "valid_from": "2026-01-01T00:00:00Z",
                    "valid_to": "2026-02-01T00:00:00Z",
                    "share_bps": 10000.0,
                }
            ],
            "整数",
        ],
        [
            [
                {
                    "holder": "甲",
                    "valid_from": "2026-01-01T00:00:00Z",
                    "valid_to": "2026-02-01T00:00:00Z",
                }
            ],
            "缺少字段",
        ],
        [
            [
                {
                    "holder": "甲",
                    "valid_from": "2026-01-01T00:00:00Z",
                    "valid_to": "2026-02-01T00:00:00Z",
                    "share_bps": 5000,
                },
                {
                    "holder": "甲",
                    "valid_from": "2026-01-01T00:00:00Z",
                    "valid_to": "2026-02-01T00:00:00Z",
                    "share_bps": 5000,
                },
            ],
            "重叠",
        ],
        [
            [
                {
                    "holder": "甲",
                    "valid_from": "2026-1-01",
                    "valid_to": "2026-02-01T00:00:00Z",
                    "share_bps": 10000,
                }
            ],
            "不是合法 ISO-8601",
        ],
    ]
    for entries, expected_fragment in cases:
        response = put_rights(client, track_id, entries)
        assert response.status_code == 422, (entries, response.text)
        assert expected_fragment in response.json()["detail"], response.text
        # 每次失败后都应仍然没有当前表
        assert client.get(f"/tracks/{track_id}/rights").json()["rights_version"] is None


def _utc(year: int, month: int, day: int) -> int:
    from datetime import datetime

    return int(datetime(year, month, day, tzinfo=UTC).timestamp())


def _iso(second: int) -> str:
    from datetime import datetime

    return datetime.fromtimestamp(second, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def test_seconds_conservation_across_random_airings(client):
    """任意组合下：可报 + 待认领 + 暂缓 == 月内可见播出秒数。"""
    import random

    rng = random.Random(20261202)
    airings_by_track: dict[int, list[tuple[int, int]]] = {}
    # 4 个权利人的有效期互相错开、部分重叠，份额合计在 0..20000 之间波动，
    # 从而同时覆盖“正常分摊”“余量待认领”“整段暂缓”三类时段。
    windows = [
        ("2026-01-01T00:00:00Z", "2026-01-15T00:00:00Z"),
        ("2026-01-08T00:00:00Z", "2026-01-28T00:00:00Z"),
        ("2026-01-18T00:00:00Z", "2026-02-05T00:00:00Z"),
        ("2026-01-28T00:00:00Z", "2026-02-20T00:00:00Z"),
    ]
    seen_kinds = set()

    for index in range(6):
        track_id = mk_track(client, f"随机曲目{index}")
        entries = [
            {
                "holder": f"权利人{slot}-{track_id}",
                "valid_from": window[0],
                "valid_to": window[1],
                "share_bps": rng.choice([0, 2000, 3000, 3333, 4000, 5000, 6000, 7000]),
            }
            for slot, window in enumerate(windows)
        ]
        assert put_rights(client, track_id, entries).status_code == 200

        for n in range(8):
            start = _utc(2026, 1, 1) + rng.randrange(0, 31 * 86400)
            length = rng.randrange(1, 4 * 3600)
            if n % 2 == 0:  # 一半跨月边界
                start = _utc(2026, 2, 1) - rng.randrange(1, 4 * 3600)
            end = start + length
            response = add_airing(
                client, f"R-{track_id}-{n}", track_id, _iso(start), _iso(end)
            )
            assert response.status_code == 201
            airings_by_track.setdefault(track_id, []).append((start, end))

    # 再加一条整月恰好 100% 的曲目，确保“无需待认领/暂缓”的路径也被覆盖
    exact_track = mk_track(client, "整月满份额曲目")
    assert (
        put_rights(
            client,
            exact_track,
            [
                {
                    "holder": "整月甲",
                    "valid_from": "2026-01-01T00:00:00Z",
                    "valid_to": "2026-03-01T00:00:00Z",
                    "share_bps": 6000,
                },
                {
                    "holder": "整月乙",
                    "valid_from": "2026-01-01T00:00:00Z",
                    "valid_to": "2026-03-01T00:00:00Z",
                    "share_bps": 4000,
                },
            ],
        ).status_code
        == 200
    )
    exact_start = _utc(2026, 1, 15)
    assert (
        add_airing(
            client,
            f"R-{exact_track}-0",
            exact_track,
            _iso(exact_start),
            _iso(exact_start + 3600),
        ).status_code
        == 201
    )
    airings_by_track.setdefault(exact_track, []).append(
        (exact_start, exact_start + 3600)
    )

    reported_track_ids: set[int] = set()
    for month in ("2026-01", "2026-02"):
        report = client.get("/reports/monthly", params={"month": month}).json()
        month_start = _utc(2026, 1, 1) if month == "2026-01" else _utc(2026, 2, 1)
        month_end = _utc(2026, 2, 1) if month == "2026-01" else _utc(2026, 3, 1)
        for track in report["tracks"]:
            visible = sum(
                max(0, min(end, month_end) - max(start, month_start))
                for start, end in airings_by_track[track["track_id"]]
            )
            reported_track_ids.add(track["track_id"])
            assert (
                track["billable_seconds"]
                + track["unclaimed_seconds"]
                + track["deferred_seconds"]
                == visible
            ), (month, track, visible)
            if track["deferred_seconds"]:
                seen_kinds.add("deferred")
            if track["unclaimed_seconds"]:
                seen_kinds.add("unclaimed")
            if track["unclaimed_seconds"] == 0 and track["deferred_seconds"] == 0:
                seen_kinds.add("exact")
            for segment in track["unclaimed_segments"]:
                assert 0 < segment["unclaimed_seconds"] <= segment["seconds"], segment
            for segment in track["deferred_segments"]:
                assert segment["share_bps_total"] > 10000, segment
    # 每个曲目至少在一个月份里有播出
    assert reported_track_ids == set(airings_by_track)
    # 随机数据必须真的覆盖三类时段，否则这条守恒断言会退化成只测一种路径
    assert seen_kinds == {"deferred", "unclaimed", "exact"}, seen_kinds
