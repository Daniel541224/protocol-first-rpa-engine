"""Tests for the idempotent JSON booking ledger and TTL pruning."""

from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from protocol_rpa.scheduling.history_store import HistoryStore
from protocol_rpa.scheduling.models import ExecutionPath, OrderResult, SlotInfo


def _sample_result(order_id: str, slot_date: date) -> OrderResult:
    slot = SlotInfo(
        slot_date=slot_date,
        time_window="08-12",
        available_units=5,
        zone_bucket="ZONE-ALPHA",
        location_code="LOC-ALPHA",
        slot_token=f"BK-{order_id}",
    )
    return OrderResult(
        order_id=order_id,
        order_label="INSTALL",
        execution_path=ExecutionPath.SCHEDULED,
        booked_slot=slot,
        metadata={
            "account_id": "ACC-100",
            "network_type": "FIBER",
            "city": "ZONE-ALPHA",
            "partner": "NorthGrid Services",
            "work_class": "RESIDENTIAL_INSTALL",
        },
    )


def test_history_store_idempotency_and_atomic_persistence(tmp_path: Path) -> None:
    ledger_path = tmp_path / "ledger.json"
    store = HistoryStore(ledger_path, retention_days=30)

    now = datetime.now(UTC)
    res = _sample_result("ORD-101", now.date() + timedelta(days=1))
    assert store.record_booking(res, booked_at=now) is True
    # Duplicate booking for same order_id & slot_id must be ignored
    assert store.record_booking(res, booked_at=now) is False
    assert store.total_booked == 1
    assert store.is_order_booked("ORD-101") is True

    store.save(reference_date=now.date())
    reloaded = HistoryStore(ledger_path, retention_days=30)
    assert reloaded.is_order_booked("ORD-101") is True
    assert reloaded.total_booked == 1


def test_history_store_prunes_expired_entries_beyond_ttl(tmp_path: Path) -> None:
    ledger_path = tmp_path / "ledger_ttl.json"
    store = HistoryStore(ledger_path, retention_days=10)

    old_moment = datetime.now(UTC) - timedelta(days=25)
    recent_moment = datetime.now(UTC) - timedelta(days=2)

    store.record_booking(_sample_result("ORD-OLD", old_moment.date()), booked_at=old_moment)
    store.record_booking(_sample_result("ORD-NEW", recent_moment.date()), booked_at=recent_moment)
    store.save()

    reloaded = HistoryStore(ledger_path, retention_days=10)
    assert reloaded.is_order_booked("ORD-OLD") is False
    assert reloaded.is_order_booked("ORD-NEW") is True
    # Historical counter preserves total bookings even after TTL entry pruning
    assert reloaded.total_booked == 2
