"""Phone sanitization, contact deduplication, and N-by-M cadence matrix builder."""

from __future__ import annotations

import csv
import os
import re
from dataclasses import dataclass
from pathlib import Path

_NON_DIGITS_RE = re.compile(r"\D+")

EXCLUDED_CADENCE_REASONS = frozenset({"FUTURE_BOOKED", "TODAY_BOOKED", "VISIT_CONFIRMED", "UNSCHEDULED"})


@dataclass(frozen=True)
class ContactCadencePolicy:
    """Configurable N-by-M contact attempt cadence matrix (N channels x M attempts)."""

    channel_slots: int = 3
    attempts_per_channel: int = 3
    max_phone_columns: int = 8
    country_prefix_to_strip: str = "1"
    dial_prefix: str = "0"
    excluded_reasons: frozenset[str] = EXCLUDED_CADENCE_REASONS

    @property
    def total_cadence_slots(self) -> int:
        """Total outreach slots defined by the N x M matrix."""
        return self.channel_slots * self.attempts_per_channel


@dataclass(frozen=True)
class PreparedContactRow:
    """Sanitized contact record ready for WebForms dialer batch upload."""

    account_id: str
    order_id: str
    customer_name: str
    address: str
    phone_numbers: tuple[str, ...]
    cadence_matrix: tuple[str, ...]
    segment: str
    zone: str
    reason_code: str

    def to_dialer_row(self, *, max_phones: int = 8) -> dict[str, str]:
        """Serializes the prepared contact into the dialer batch CSV schema."""
        payload: dict[str, str] = {}
        for idx in range(1, max_phones + 1):
            val = self.phone_numbers[idx - 1] if idx - 1 < len(self.phone_numbers) else ""
            payload[f"PHONE_{idx}"] = val
        payload["ACCOUNT_REF"] = self.account_id
        payload["ORDER_REF"] = self.order_id
        payload["CUSTOMER_NAME"] = self.customer_name
        payload["ADDRESS"] = self.address
        payload["SEGMENT"] = self.segment
        payload["ZONE"] = self.zone
        payload["REASON_CODE"] = self.reason_code
        payload["CADENCE_PLAN"] = "|".join(self.cadence_matrix)
        return payload


def sanitize_phone_number(
    raw_phone: str | None,
    *,
    country_prefix_to_strip: str = "1",
    dial_prefix: str = "0",
    min_digits: int = 7,
    max_digits: int = 11,
) -> str:
    """Normalizes a raw phone string into a dialable PBX token, or empty string if invalid."""
    if not raw_phone:
        return ""
    text = str(raw_phone).strip().split(".")[0]
    digits = _NON_DIGITS_RE.sub("", text)
    if not digits:
        return ""
    if (
        country_prefix_to_strip
        and len(digits) > 10
        and digits.startswith(country_prefix_to_strip)
    ):
        digits = digits[len(country_prefix_to_strip) :]
    if len(digits) < min_digits or len(digits) > max_digits:
        return ""
    if len(set(digits)) == 1:
        return ""
    if dial_prefix and not digits.startswith(dial_prefix):
        return f"{dial_prefix}{digits}"
    return digits


def build_cadence_matrix(
    phones: list[str],
    *,
    reason_code: str = "",
    policy: ContactCadencePolicy = ContactCadencePolicy(),
) -> tuple[str, ...]:
    """Builds a balanced N x M outreach sequence across available phone channels."""
    if reason_code.strip().upper() in policy.excluded_reasons or not phones:
        return ()
    active_phones = phones[: policy.channel_slots]
    schedule: list[str] = []
    for _attempt in range(policy.attempts_per_channel):
        for phone in active_phones:
            schedule.append(phone)
    return tuple(schedule)


def prepare_contact_batch(
    raw_rows: list[dict[str, str]],
    *,
    output_csv_path: Path | None = None,
    policy: ContactCadencePolicy = ContactCadencePolicy(),
) -> list[PreparedContactRow]:
    """Sanitizes phones, deduplicates by ``(order_id, phone_tuple)``, and writes batch CSV."""
    prepared: list[PreparedContactRow] = []
    seen_orders: set[str] = set()

    for row in raw_rows:
        order_id = str(row.get("order_id") or "").strip()
        if not order_id or order_id in seen_orders:
            continue

        raw_candidates = [
            row.get("primary_phone", ""),
            row.get("secondary_phone", ""),
            row.get("tertiary_phone", ""),
        ]
        deduped_phones: list[str] = []
        seen_phones: set[str] = set()
        for candidate in raw_candidates:
            clean = sanitize_phone_number(
                candidate,
                country_prefix_to_strip=policy.country_prefix_to_strip,
                dial_prefix=policy.dial_prefix,
            )
            if clean and clean not in seen_phones:
                seen_phones.add(clean)
                deduped_phones.append(clean)

        if not deduped_phones:
            continue

        seen_orders.add(order_id)
        reason_code = str(row.get("reason_code") or "").strip()
        cadence = build_cadence_matrix(
            deduped_phones,
            reason_code=reason_code,
            policy=policy,
        )
        prepared.append(
            PreparedContactRow(
                account_id=str(row.get("account_id") or "").strip(),
                order_id=order_id,
                customer_name=str(row.get("customer_name") or "").strip(),
                address=str(row.get("address") or "").strip(),
                phone_numbers=tuple(deduped_phones[: policy.max_phone_columns]),
                cadence_matrix=cadence,
                segment=str(row.get("segment") or "").strip(),
                zone=str(row.get("zone") or "").strip(),
                reason_code=reason_code,
            )
        )

    if output_csv_path is not None:
        write_prepared_batch_csv(
            prepared,
            output_csv_path=output_csv_path,
            max_phones=policy.max_phone_columns,
        )

    return prepared


def write_prepared_batch_csv(
    rows: list[PreparedContactRow],
    *,
    output_csv_path: Path,
    max_phones: int = 8,
) -> Path:
    """Writes prepared contact rows to a dialer-compatible CSV file atomically."""
    output_csv_path.parent.mkdir(parents=True, exist_ok=True)
    fieldnames = [f"PHONE_{i}" for i in range(1, max_phones + 1)] + [
        "ACCOUNT_REF",
        "ORDER_REF",
        "CUSTOMER_NAME",
        "ADDRESS",
        "SEGMENT",
        "ZONE",
        "REASON_CODE",
        "CADENCE_PLAN",
    ]
    tmp_path = output_csv_path.with_name(f"{output_csv_path.name}.tmp")
    with open(tmp_path, mode="w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        for item in rows:
            writer.writerow(item.to_dialer_row(max_phones=max_phones))
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp_path, output_csv_path)
    return output_csv_path
