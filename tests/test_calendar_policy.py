"""Unit tests for algorithmic holiday calculation and Monday-shift slot eligibility."""

from datetime import date

from protocol_rpa.scheduling.calendar_policy import (
    DEFAULT_CALENDAR_POLICY,
    MondayShiftCalendarPolicy,
    compute_easter_sunday,
    evaluate_slot_policy,
    is_afternoon_window,
    shift_to_monday,
)


def test_easter_sunday_algorithm_matches_known_dates() -> None:
    assert compute_easter_sunday(2024) == date(2024, 3, 31)
    assert compute_easter_sunday(2025) == date(2025, 4, 20)
    assert compute_easter_sunday(2026) == date(2026, 4, 5)


def test_shift_to_monday_rules() -> None:
    # Already a Monday -> unchanged
    monday = date(2026, 1, 5)
    assert shift_to_monday(monday) == monday
    # Tuesday -> next Monday
    tuesday = date(2026, 1, 6)
    assert shift_to_monday(tuesday) == date(2026, 1, 12)


def test_policy_includes_fixed_and_movable_holidays() -> None:
    holidays_2026 = DEFAULT_CALENDAR_POLICY.holidays_for_year(2026)
    # Fixed New Year & Labor Day
    assert date(2026, 1, 1) in holidays_2026
    assert date(2026, 5, 1) in holidays_2026
    # Good Friday (Easter 2026-04-05 minus 2 days)
    assert date(2026, 4, 3) in holidays_2026
    # Jan 6, 2026 (Tuesday) shifted to Monday Jan 12, 2026
    assert date(2026, 1, 12) in holidays_2026


def test_enterprise_account_blocks_holidays_and_saturday_pm() -> None:
    thursday = date(2026, 1, 8)
    saturday = date(2026, 1, 10)
    monday_holiday = date(2026, 1, 12)

    ok_sat_am, _ = evaluate_slot_policy(
        saturday, "08-12", today=thursday, is_enterprise_account=True, is_satellite=False
    )
    ok_sat_pm, reason_pm = evaluate_slot_policy(
        saturday, "13-18", today=thursday, is_enterprise_account=True, is_satellite=False
    )
    ok_hol, reason_hol = evaluate_slot_policy(
        monday_holiday, "08-12", today=thursday, is_enterprise_account=True, is_satellite=False
    )

    assert ok_sat_am is True
    assert ok_sat_pm is False
    assert "Saturday AM" in reason_pm
    assert ok_hol is False
    assert "holiday" in reason_hol.lower()


def test_standard_account_weekend_and_satellite_rules() -> None:
    friday = date(2026, 1, 9)
    sunday = date(2026, 1, 11)
    monday_holiday = date(2026, 1, 12)

    # Friday execution allows Sunday/Monday holiday for non-satellite standard accounts
    ok_std_fri, _ = evaluate_slot_policy(
        monday_holiday, "08-12", today=friday, is_enterprise_account=False, is_satellite=False
    )
    # Satellite orders always forbid Sunday/Monday holidays
    ok_sat, reason_sat = evaluate_slot_policy(
        sunday, "08-12", today=friday, is_enterprise_account=False, is_satellite=True
    )
    assert ok_std_fri is True
    assert ok_sat is False
    assert "satellite" in reason_sat.lower()


def test_same_day_modes_and_custom_extra_holidays() -> None:
    custom = MondayShiftCalendarPolicy(extra_holidays=frozenset({date(2026, 6, 15)}))
    assert custom.is_holiday(date(2026, 6, 15)) is True

    today = date(2026, 1, 7)
    off_ok, _ = evaluate_slot_policy(
        today, "13-18", today=today, is_enterprise_account=True, is_satellite=False, same_day_mode="off"
    )
    std_ent, _ = evaluate_slot_policy(
        today, "13-18", today=today, is_enterprise_account=True, is_satellite=False, same_day_mode="standard"
    )
    all_ent, _ = evaluate_slot_policy(
        today, "13-18", today=today, is_enterprise_account=True, is_satellite=False, same_day_mode="all"
    )
    assert off_ok is False
    assert std_ent is False
    assert all_ent is True
    assert is_afternoon_window("13-18") is True
    assert is_afternoon_window("08-12") is False
