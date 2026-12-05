"""证照按期筛查共享规则：证照管理列表与合规检查结案共用同一份取数口径。

旧证届满日与续发件起效日不一致时，一律按检查时点定位证照效力，
不用当前状态倒推过去，也不允许今天续发的证照把过去的空窗自动填满。
"""
from __future__ import annotations

import re
from datetime import date, datetime
from typing import Any, Iterable

DATE_RE = re.compile(r"(\d{4})-(\d{1,2})-(\d{1,2})")

EFFECTIVE = "有效"
NOT_YET = "未生效"
EXPIRED = "已届满"
NO_PERIOD = "有效期缺失"

POSTED = "已入账"
POSTING = "正在入账"

DATA_SOURCE = "证照管理·按期筛查"


def parse_date(text: Any) -> date | None:
    """从文本里解析第一个 YYYY-MM-DD 日期。"""
    match = DATE_RE.search(str(text or ""))
    if not match:
        return None
    year, month, day = (int(part) for part in match.groups())
    try:
        return date(year, month, day)
    except ValueError:
        return None


def parse_validity(text: Any) -> tuple[date | None, date | None]:
    """把「2025-01-01至2030-12-31」解析为（生效日期，届满日期）。

    届满日含当日：证照在届满日午夜（次日零时）失效。
    """
    dates: list[date] = []
    for year, month, day in DATE_RE.findall(str(text or "")):
        try:
            dates.append(date(int(year), int(month), int(day)))
        except ValueError:
            continue
    if not dates:
        return None, None
    start = dates[0]
    end = dates[1] if len(dates) > 1 else None
    return start, end


def validity_at(row: dict[str, Any], as_of: date) -> str:
    """证照在检查时点的效力：有效 / 未生效 / 已届满 / 有效期缺失。"""
    start, end = parse_validity(row.get("有效期"))
    if start is None:
        return NO_PERIOD
    if as_of < start:
        return NOT_YET
    if end is not None and as_of > end:
        return EXPIRED
    return EFFECTIVE


def is_posted(row: dict[str, Any]) -> bool:
    """已确认视为已入账；草稿、待确认均为正在入账，不能用于结案。"""
    return row.get("status") == "已确认"


def make_credential(row: dict[str, Any], as_of: date) -> dict[str, Any]:
    """按期查证凭据：记录检查时点、时点效力与取数来源，供合规检查消费。"""
    return {
        "凭据编号": f"VC-{row.get('证照编号') or row.get('id')}-{as_of.isoformat()}",
        "证照id": row.get("id"),
        "证照编号": row.get("证照编号", ""),
        "证照名称": row.get("证照名称", ""),
        "持有人": row.get("持有人", ""),
        "有效期": row.get("有效期", ""),
        "检查时点": as_of.isoformat(),
        "时点效力": validity_at(row, as_of),
        "入账状态": POSTED if is_posted(row) else POSTING,
        "取数来源": DATA_SOURCE,
        "出具时间": datetime.now().isoformat(timespec="seconds"),
    }


def screen(
    rows: Iterable[dict[str, Any]],
    as_of: date,
    *,
    holder: str | None = None,
    posted_only: bool = False,
) -> list[dict[str, Any]]:
    """按检查时点筛查：只定位该时点有效的证照。

    过期与续发之间的空窗不自动填满；同名但持有人不同的证照彼此分开。
    """
    result = []
    for row in rows:
        if row.get("status") == "已撤回":
            continue
        if holder and str(row.get("持有人", "")) != str(holder):
            continue
        if validity_at(row, as_of) != EFFECTIVE:
            continue
        if posted_only and not is_posted(row):
            continue
        result.append(row)
    return result
