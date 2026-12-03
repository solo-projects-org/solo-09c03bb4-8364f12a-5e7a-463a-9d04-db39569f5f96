"""权利表校验：结构、有效期、同一权利人有效期不重叠、份额范围。"""

from __future__ import annotations

from dataclasses import dataclass
from itertools import pairwise

from .timeutil import TimeParseError, parse_utc_second, utc_second_to_iso

MAX_BPS = 10_000


class RightsValidationError(ValueError):
    """整份权利表校验失败；调用方必须保持旧表不变。"""


@dataclass(frozen=True)
class ValidatedEntry:
    holder: str
    valid_from_s: int
    valid_to_s: int
    share_bps: int


def _normalize_holder(value: str, index: int) -> str:
    if not isinstance(value, str):
        raise RightsValidationError(f"entries[{index}].holder 必须是字符串")
    holder = value.strip()
    if not holder:
        raise RightsValidationError(f"entries[{index}].holder 不能为空")
    if len(holder) > 200:
        raise RightsValidationError(f"entries[{index}].holder 超过 200 字符")
    return holder


def validate_set(payload_entries: object) -> list[ValidatedEntry]:
    if not isinstance(payload_entries, list) or not payload_entries:
        raise RightsValidationError("rights 必须是非空条目数组")

    entries: list[ValidatedEntry] = []
    for index, raw in enumerate(payload_entries):
        if not isinstance(raw, dict):
            raise RightsValidationError(f"entries[{index}] 必须是对象")
        missing = {"holder", "valid_from", "valid_to", "share_bps"} - set(raw)
        if missing:
            raise RightsValidationError(
                f"entries[{index}] 缺少字段: {', '.join(sorted(missing))}"
            )

        holder = _normalize_holder(raw["holder"], index)
        try:
            valid_from_s = parse_utc_second(
                raw["valid_from"], f"entries[{index}].valid_from"
            )
            valid_to_s = parse_utc_second(raw["valid_to"], f"entries[{index}].valid_to")
        except TimeParseError as exc:
            raise RightsValidationError(str(exc)) from exc
        if valid_to_s <= valid_from_s:
            raise RightsValidationError(f"entries[{index}] 有效期结束必须晚于开始")

        share_bps = raw["share_bps"]
        if isinstance(share_bps, bool) or not isinstance(share_bps, int):
            raise RightsValidationError(
                f"entries[{index}].share_bps 必须是整数（万分比，10000 = 100%）"
            )
        if not 0 <= share_bps <= MAX_BPS:
            raise RightsValidationError(
                f"entries[{index}].share_bps 必须在 0..10000 之间"
            )

        entries.append(
            ValidatedEntry(
                holder=holder,
                valid_from_s=valid_from_s,
                valid_to_s=valid_to_s,
                share_bps=share_bps,
            )
        )

    # 同一权利人同一曲的有效期不能重叠：按半开区间 [from, to) 判相交。
    by_holder: dict[str, list[ValidatedEntry]] = {}
    for entry in entries:
        by_holder.setdefault(entry.holder, []).append(entry)
    for holder, holder_entries in by_holder.items():
        ordered = sorted(holder_entries, key=lambda e: (e.valid_from_s, e.valid_to_s))
        for previous, current in pairwise(ordered):
            if current.valid_from_s < previous.valid_to_s:
                raise RightsValidationError(
                    f"权利人 {holder!r} 的有效期重叠: "
                    f"[{utc_second_to_iso(previous.valid_from_s)}, {utc_second_to_iso(previous.valid_to_s)}) 与 "
                    f"[{utc_second_to_iso(current.valid_from_s)}, {utc_second_to_iso(current.valid_to_s)})"
                )

    return entries
