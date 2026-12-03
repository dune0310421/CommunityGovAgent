"""按国务院节假日安排把到期时间推后若干个工作日。"""

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from chinese_calendar import is_workday as official_workday

SHANGHAI = ZoneInfo("Asia/Shanghai")


class CalendarUnavailable(Exception):
    """目标年份还没有节假日数据。调用方不得估算到期时间。"""


def add_working_days(start: float, days: int) -> float:
    """从上海时区的起始时刻向后数工作日，时分秒保持不变。起始当天不计入。

    Args:
        start: 起始时刻的 Unix 时间戳。
        days: 要经过的工作日数量，至少为 1。
    Returns:
        到期时刻的 Unix 时间戳。
    Raises:
        CalendarUnavailable: 途经的年份尚未收录节假日安排。
        ValueError: days 小于 1。
    """
    if days < 1:
        raise ValueError("工作日数量必须至少为 1")
    local = datetime.fromtimestamp(start, SHANGHAI)
    day = local.date()
    clock = (local.hour, local.minute, local.second, local.microsecond)
    seen = 0
    while seen < days:
        day += timedelta(days=1)
        if _is_workday(day):
            seen += 1
    due = datetime(day.year, day.month, day.day, *clock, tzinfo=SHANGHAI)
    return due.timestamp()


def _is_workday(day) -> bool:
    """某日是否上班。周末默认休息；法定节假日、调休休息日和调休补班以节假日库为准。"""
    try:
        return bool(official_workday(day))
    except NotImplementedError as exc:
        raise CalendarUnavailable(f"节假日数据尚未收录 {day.year} 年") from exc
