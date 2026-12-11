"""Algorithmic holiday computation and Monday-shift slot eligibility policy."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, timedelta
from functools import lru_cache

from protocol_rpa.config import normalize_same_day_mode

_START_HOUR_RE = re.compile(r"^\s*(\d{1,2})\b")


def compute_easter_sunday(year: int) -> date:
    """Computes Easter Sunday for ``year`` via the Meeus/Jones/Butcher Gregorian algorithm."""
    a = year % 19
    b = year // 100
    c = year % 100
    d = b // 4
    e = b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i = c // 4
    k = c % 4
    ell = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * ell) // 451
    month = (h + ell - 7 * m + 114) // 31
    day = ((h + ell - 7 * m + 114) % 31) + 1
    return date(year, month, day)


def shift_to_monday(base_date: date) -> date:
    """Shifts a holiday forward to the following Monday if it does not fall on Monday."""
    if base_date.weekday() == 0:
        return base_date
    return base_date + timedelta(days=(7 - base_date.weekday()))


@dataclass(frozen=True)
class MondayShiftCalendarPolicy:
    """Configurable algorithmic holiday calendar supporting fixed and Monday-shifted holidays."""

    fixed_month_days: tuple[tuple[int, int], ...] = (
        (1, 1),
        (5, 1),
        (12, 25),
    )
    movable_month_days: tuple[tuple[int, int], ...] = (
        (1, 6),
        (5, 25),
        (10, 12),
        (11, 1),
    )
    easter_fixed_offsets: tuple[int, ...] = (-3, -2)
    easter_movable_offsets: tuple[int, ...] = (39, 60)
    extra_holidays: frozenset[date] = field(default_factory=frozenset)

    def holidays_for_year(self, year: int) -> frozenset[date]:
        """Computes all statutory holidays for ``year`` under this policy."""
        return _cached_policy_holidays(
            year,
            self.fixed_month_days,
            self.movable_month_days,
            self.easter_fixed_offsets,
            self.easter_movable_offsets,
            self.extra_holidays,
        )

    def is_holiday(self, target_date: date) -> bool:
        """Returns True if ``target_date`` is a configured holiday."""
        return target_date in self.holidays_for_year(target_date.year)

    def is_sunday_or_monday_holiday(self, target_date: date) -> bool:
        """Returns True if ``target_date`` is Sunday or a Monday holiday."""
        return target_date.weekday() == 6 or (
            target_date.weekday() == 0 and self.is_holiday(target_date)
        )


@lru_cache(maxsize=64)
def _cached_policy_holidays(
    year: int,
    fixed_month_days: tuple[tuple[int, int], ...],
    movable_month_days: tuple[tuple[int, int], ...],
    easter_fixed_offsets: tuple[int, ...],
    easter_movable_offsets: tuple[int, ...],
    extra_holidays: frozenset[date],
) -> frozenset[date]:
    easter = compute_easter_sunday(year)
    holidays: set[date] = set()
    for month, day in fixed_month_days:
        holidays.add(date(year, month, day))
    for offset in easter_fixed_offsets:
        holidays.add(easter + timedelta(days=offset))
    for month, day in movable_month_days:
        holidays.add(shift_to_monday(date(year, month, day)))
    for offset in easter_movable_offsets:
        holidays.add(shift_to_monday(easter + timedelta(days=offset)))
    holidays.update(d for d in extra_holidays if d.year == year)
    return frozenset(holidays)


DEFAULT_CALENDAR_POLICY = MondayShiftCalendarPolicy()


def is_afternoon_window(time_window: str) -> bool:
    """Determines whether a slot window token (e.g., ``'13-18'``, ``'PM'``) starts at/after noon."""
    token = (time_window or "").strip().upper()
    if not token:
        return False
    if "PM" in token or "AFTERNOON" in token:
        return True
    if "AM" in token or "MORNING" in token:
        return False
    match = _START_HOUR_RE.match(token)
    if match:
        return int(match.group(1)) >= 12
    return False


def evaluate_slot_policy(
    slot_date: date,
    time_window: str,
    *,
    today: date,
    is_enterprise_account: bool,
    is_satellite: bool,
    missing_profile_data: bool = False,
    allow_same_day: bool = False,
    same_day_mode: str | None = None,
    calendar_policy: MondayShiftCalendarPolicy = DEFAULT_CALENDAR_POLICY,
) -> tuple[bool, str]:
    """Evaluates deterministic calendar eligibility for a candidate appointment slot.

    Args:
        slot_date: Candidate appointment date.
        time_window: Portal time-window label (e.g., ``"08-12"``, ``"13-18"``).
        today: Reference execution date.
        is_enterprise_account: Whether the customer belongs to a commercial/enterprise tier.
        is_satellite: Whether the order requires satellite field dispatch rules.
        missing_profile_data: Whether order metadata was flagged incomplete.
        allow_same_day: Legacy boolean override for same-day booking.
        same_day_mode: Explicit mode (``"off"``, ``"standard"``, or ``"all"``).
        calendar_policy: Holiday calculation policy instance.

    Returns:
        Tuple ``(is_allowed, rejection_reason)``.
    """
    if slot_date < today:
        return False, "past date"

    resolved_mode = normalize_same_day_mode(same_day_mode, allow_same_day)
    if slot_date == today:
        if resolved_mode == "off":
            return False, "same-day booking disabled"
        if is_satellite or missing_profile_data:
            return False, "same-day booking disabled for satellite or incomplete profiles"
        if resolved_mode == "standard" and is_enterprise_account:
            return False, "same-day booking disabled for enterprise accounts in standard mode"

    sun_or_mon_holiday = calendar_policy.is_sunday_or_monday_holiday(slot_date)
    slot_weekday = slot_date.weekday()
    is_pm = is_afternoon_window(time_window)

    if is_satellite and sun_or_mon_holiday:
        return False, "satellite orders cannot book Sunday or Monday holidays"

    if is_enterprise_account:
        if sun_or_mon_holiday:
            return False, "enterprise accounts cannot book Sunday or Monday holidays"
        if slot_weekday < 5 and calendar_policy.is_holiday(slot_date):
            return False, "enterprise accounts cannot book weekday holidays"
        if slot_weekday == 5 and is_pm:
            return False, "enterprise accounts only allow Saturday AM windows"
        return True, ""

    executed_fri_or_sat = today.weekday() in {4, 5}
    if not executed_fri_or_sat and sun_or_mon_holiday:
        return False, "Sun-Thu runs cannot book Sunday or Monday holidays"

    return True, ""
