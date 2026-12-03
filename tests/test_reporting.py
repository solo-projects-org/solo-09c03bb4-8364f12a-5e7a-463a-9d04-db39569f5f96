"""纯函数单元测试：分段与精确分摊。"""

from __future__ import annotations

from app.reporting import RightsInterval, _segments_for_airing, allocate_segment


def interval(
    entry_id: int, holder: str, start: int, end: int, share: int
) -> RightsInterval:
    return RightsInterval(entry_id, holder, start, end, share)


def test_allocate_remainder_goes_to_largest_remainder():
    # 段长 100 秒，三人 1/3 份额（3333 bps 各）；100*3333/10000 = 33.33
    active = [
        interval(1, "A", 0, 10_000, 3333),
        interval(2, "B", 0, 10_000, 3333),
        interval(3, "C", 0, 10_000, 3333),
    ]
    # 3333 * 3 = 9999 bps（不足 100%），段内可分配总数 = floor(100 * 9999 / 10000) = 99
    allocation, unclaimed = allocate_segment(100, active)
    assert sum(allocation.values()) == 99
    assert unclaimed == 1
    assert sorted(allocation.values()) == [33, 33, 33]


def test_allocate_under_100pct_leaves_unclaimed():
    active = [interval(1, "A", 0, 10_000, 6000)]
    allocation, unclaimed = allocate_segment(7, active)
    assert allocation["A"] == 4
    assert unclaimed == 3


def test_allocate_exactly_100pct_no_remainder_left():
    active = [
        interval(1, "A", 0, 10_000, 5000),
        interval(2, "B", 0, 10_000, 5000),
    ]
    allocation, unclaimed = allocate_segment(9, active)
    assert allocation == {"A": 5, "B": 4}
    assert unclaimed == 0


def test_allocate_is_deterministic_on_remainder_ties():
    active = [
        interval(2, "B", 0, 10_000, 3333),
        interval(1, "A", 0, 10_000, 3333),
        interval(3, "C", 0, 10_000, 3333),
    ]
    first, _ = allocate_segment(100, active)
    second, _ = allocate_segment(100, list(reversed(active)))
    assert first == second


def test_segments_split_at_month_and_rights_boundaries():
    active = [
        interval(1, "A", 1_000, 2_000, 5000),
        interval(2, "B", 2_000, 3_000, 5000),
    ]
    segments = _segments_for_airing(0, 3_000, 0, 4_000, active)
    assert [(left, right) for left, right, _ in segments] == [
        (0, 1_000),
        (1_000, 2_000),
        (2_000, 3_000),
    ]
    assert [(s.share_bps, s.holder) for s in segments[0][2]] == []
    assert [(s.share_bps, s.holder) for s in segments[1][2]] == [(5000, "A")]
    assert [(s.share_bps, s.holder) for s in segments[2][2]] == [(5000, "B")]


def test_airing_starting_before_all_validity_is_not_covered():
    # 播出从 0 起，权利有效期 1000..2000：只有 [1000,2000) 生效，其余段应无份额
    active = [interval(1, "A", 1_000, 2_000, 10000)]
    segments = _segments_for_airing(0, 3_000, 0, 4000, active)
    assert [(left, right) for left, right, _ in segments] == [
        (0, 1_000),
        (1_000, 2_000),
        (2_000, 3_000),
    ]
    assert segments[0][2] == []
    assert [s.holder for s in segments[1][2]] == ["A"]
    assert segments[2][2] == []


def test_airing_extending_beyond_validity_end_is_not_covered():
    active = [interval(1, "A", 1_000, 2_000, 10000)]
    segments = _segments_for_airing(1_000, 3_000, 0, 4000, active)
    assert [(left, right, len(active)) for left, right, active in segments] == [
        (1_000, 2_000, 1),
        (2_000, 3_000, 0),
    ]


def test_validity_fully_inside_month_clips_correctly():
    active = [interval(1, "A", 5_000, 6_000, 10000)]
    segments = _segments_for_airing(4_000, 7_000, 0, 10_000, active)
    assert [(left, right, len(active)) for left, right, active in segments] == [
        (4_000, 5_000, 0),
        (5_000, 6_000, 1),
        (6_000, 7_000, 0),
    ]
