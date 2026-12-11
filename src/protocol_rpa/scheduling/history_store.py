"""Idempotent JSON booking ledger with TTL expiration and atomic persistence."""

from __future__ import annotations

import json
import logging
import os
import re
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from protocol_rpa.scheduling.models import ExecutionPath, OrderResult, normalize_network_type

logger = logging.getLogger(__name__)

DEFAULT_RETENTION_DAYS = 30

_DETAIL_PATTERNS: dict[str, re.Pattern[str]] = {
    "appointment_date": re.compile(r"(?:^|\|)\s*date\s*=\s*([^|]*)", re.IGNORECASE),
    "time_window": re.compile(r"(?:^|\|)\s*window\s*=\s*([^|]*)", re.IGNORECASE),
    "zone_bucket": re.compile(r"(?:^|\|)\s*bucket\s*=\s*([^|]*)", re.IGNORECASE),
    "location_code": re.compile(r"(?:^|\|)\s*location\s*=\s*([^|]*)", re.IGNORECASE),
    "slot_id": re.compile(r"(?:^|\|)\s*slot_id\s*=\s*([^|]*)", re.IGNORECASE),
}


def _parse_detail_summary(summary: str) -> dict[str, str]:
    parsed = {key: "" for key in _DETAIL_PATTERNS}
    text = str(summary or "").strip()
    if not text:
        return parsed
    for field_name, pattern in _DETAIL_PATTERNS.items():
        match = pattern.search(text)
        if match:
            parsed[field_name] = match.group(1).strip()
    return parsed


def _parse_entry_date(raw_value: object) -> date | None:
    text = str(raw_value or "").strip()
    if not text:
        return None
    for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(text).date()
    except ValueError:
        return None


def _entry_dedup_key(entry: dict[str, str]) -> tuple[str, ...]:
    order_id = str(entry.get("order_id") or "").strip()
    slot_id = str(entry.get("slot_id") or "").strip()
    if slot_id:
        return ("id", order_id, slot_id)
    return (
        "slot",
        order_id,
        str(entry.get("appointment_date") or "").strip(),
        str(entry.get("time_window") or "").strip(),
    )


class HistoryStore:
    """Atomic, idempotent JSON ledger tracking booked orders with TTL pruning."""

    def __init__(
        self,
        storage_path: Path,
        *,
        retention_days: int = DEFAULT_RETENTION_DAYS,
    ) -> None:
        self.path = Path(storage_path)
        self.retention_days = max(0, int(retention_days))
        self.total_booked: int = 0
        self.daily_counts: dict[str, int] = {}
        self.entries: list[dict[str, str]] = []
        self._seen_keys: set[tuple[str, ...]] = set()
        self._booked_order_ids: set[str] = set()
        self.load()

    def load(self) -> None:
        """Loads persisted ledger from disk and prunes entries older than ``retention_days``."""
        self.total_booked = 0
        self.daily_counts = {}
        self.entries = []
        self._seen_keys = set()
        self._booked_order_ids = set()

        if not self.path.exists():
            return
        try:
            raw_text = self.path.read_text(encoding="utf-8")
            if not raw_text.strip():
                return
            payload = json.loads(raw_text)
        except Exception as exc:
            logger.warning("Failed to read history ledger %s (%s); resetting", self.path, exc)
            return

        if not isinstance(payload, dict):
            return

        raw_entries = payload.get("entries")
        if isinstance(raw_entries, list):
            for item in raw_entries:
                if isinstance(item, dict):
                    cleaned = {str(k): str(v or "").strip() for k, v in item.items()}
                    self.entries.append(cleaned)

        self.prune_expired()

        raw_daily = payload.get("daily_counts")
        if isinstance(raw_daily, dict):
            for day_key, count_val in raw_daily.items():
                day_str = str(day_key or "").strip()
                if day_str:
                    try:
                        self.daily_counts[day_str] = max(0, int(count_val))
                    except (TypeError, ValueError):
                        continue

        try:
            self.total_booked = max(0, int(payload.get("total_booked", len(self.entries))))
        except (TypeError, ValueError):
            self.total_booked = len(self.entries)

    def prune_expired(self, *, reference_date: date | None = None) -> int:
        """Removes entries whose age exceeds ``retention_days`` while preserving counters."""
        ref_date = reference_date or datetime.now(UTC).date()
        kept: list[dict[str, str]] = []
        for entry in self.entries:
            ref = _parse_entry_date(entry.get("booked_at")) or _parse_entry_date(
                entry.get("appointment_date")
            )
            if ref is not None and (ref_date - ref).days > self.retention_days:
                continue
            kept.append(entry)

        removed = len(self.entries) - len(kept)
        self.entries = kept
        self._rebuild_indexes()
        return removed

    def _rebuild_indexes(self) -> None:
        self._seen_keys = {_entry_dedup_key(entry) for entry in self.entries}
        self._booked_order_ids = {
            str(entry.get("order_id") or "").strip()
            for entry in self.entries
            if str(entry.get("order_id") or "").strip()
        }

    def is_order_booked(self, order_id: str) -> bool:
        """Returns True if ``order_id`` is already present in the active TTL ledger."""
        return str(order_id).strip() in self._booked_order_ids

    def record_booking(
        self,
        result: OrderResult,
        *,
        booked_at: datetime | None = None,
    ) -> bool:
        """Records a ``SCHEDULED`` result idempotently.

        Returns:
            True if a new entry was appended, False if skipped as duplicate or non-scheduled.
        """
        if result.execution_path is not ExecutionPath.SCHEDULED:
            return False

        moment = booked_at or datetime.now(UTC)
        parsed = _parse_detail_summary(result.slot_detail)
        meta = result.metadata or {}

        entry: dict[str, str] = {
            "order_id": str(result.order_id).strip(),
            "order_label": str(result.order_label).strip(),
            "account_id": str(meta.get("account_id", "")).strip(),
            "network_type": normalize_network_type(meta.get("network_type", "")),
            "city": str(meta.get("city", "")).strip(),
            "partner": str(meta.get("partner", "")).strip(),
            "work_class": str(meta.get("work_class", "")).strip(),
            "appointment_date": parsed["appointment_date"],
            "time_window": parsed["time_window"],
            "zone_bucket": parsed["zone_bucket"],
            "location_code": parsed["location_code"],
            "slot_id": parsed["slot_id"],
            "booked_at": moment.strftime("%Y-%m-%dT%H:%M:%S"),
        }

        dedup_key = _entry_dedup_key(entry)
        if dedup_key in self._seen_keys:
            return False

        self.entries.append(entry)
        self._seen_keys.add(dedup_key)
        self._booked_order_ids.add(entry["order_id"])
        self.total_booked += 1
        day_key = moment.strftime("%Y-%m-%d")
        self.daily_counts[day_key] = self.daily_counts.get(day_key, 0) + 1
        return True

    def save(self, *, reference_date: date | None = None) -> None:
        """Prunes expired entries and writes the ledger atomically via temp-file replace."""
        self.prune_expired(reference_date=reference_date)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self.path.with_name(f"{self.path.name}.tmp")
        payload: dict[str, Any] = {
            "total_booked": self.total_booked,
            "daily_counts": self.daily_counts,
            "entries": self.entries,
        }
        with open(tmp_path, mode="w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, ensure_ascii=False)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, self.path)
