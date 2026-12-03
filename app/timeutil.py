"""UTC 秒、ISO-8601、月份边界的解析与格式化。"""

from __future__ import annotations

import re
from datetime import UTC, datetime

MONTH_RE = re.compile(r"^(\d{4})-(0[1-9]|1[0-2])$")


class TimeParseError(ValueError):
    pass


def parse_utc_second(value: str, field: str = "time") -> int:
    """解析 ISO-8601 时刻为 UTC epoch 秒。

    要求：带时区（Z 或 ±HH:MM）；无时区时按 UTC 处理；必须精确到整秒。
    纯日期（YYYY-MM-DD）按当日 00:00:00Z 处理。
    """
    if not isinstance(value, str) or not value.strip():
        raise TimeParseError(f"{field} 必须是非空 ISO-8601 时刻字符串")
    raw = value.strip()
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))  # noqa: FURB162 —— 兼容 Python 3.10 的 fromisoformat
    except ValueError as exc:
        raise TimeParseError(f"{field} 不是合法 ISO-8601 时刻: {value!r}") from exc
    if dt.tzinfo is None:
        # 无时区的时间按 UTC 解释（纯日期则落在当日 00:00:00Z）。
        dt = dt.replace(tzinfo=UTC)
    if dt.microsecond != 0:
        raise TimeParseError(f"{field} 必须精确到秒，不得包含小数秒: {value!r}")
    return int(dt.astimezone(UTC).timestamp())


def utc_second_to_iso(second: int) -> str:
    return datetime.fromtimestamp(second, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_month(month: str) -> tuple[int, int, str]:
    """返回 [month_start, month_end) 的 UTC 秒与规范化月份字符串。"""
    match = MONTH_RE.match(month or "")
    if not match:
        raise TimeParseError("month 格式必须是 UTC 月份 YYYY-MM")
    year, mm = int(match.group(1)), int(match.group(2))
    start = datetime(year, mm, 1, tzinfo=UTC)
    if mm == 12:
        end = datetime(year + 1, 1, 1, tzinfo=UTC)
    else:
        end = datetime(year, mm + 1, 1, tzinfo=UTC)
    return int(start.timestamp()), int(end.timestamp()), f"{year:04d}-{mm:02d}"
