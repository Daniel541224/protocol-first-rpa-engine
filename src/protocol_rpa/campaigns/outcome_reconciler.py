"""Campaign outcome reconciliation and structured note/payload builder."""

from __future__ import annotations

import csv
import os
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from protocol_rpa.dispatch.field_sync_client import ConfirmationRecord

DISPOSITION_MAP: dict[str, str] = {
    "1": "CONFIRMED",
    "2": "NO_ANSWER",
    "3": "EXPEDITED",
    "4": "RESCHEDULED",
    "5": "CANCELLED",
    "6": "INVALID_NUMBER",
    "CONFIRMED": "CONFIRMED",
    "NO_ANSWER": "NO_ANSWER",
    "EXPEDITED": "EXPEDITED",
    "RESCHEDULED": "RESCHEDULED",
    "CANCELLED": "CANCELLED",
    "INVALID_NUMBER": "INVALID_NUMBER",
}


@dataclass(frozen=True)
class ReconciledOutcome:
    """Reconciled contact outcome pairing dialer disposition with dispatch instructions."""

    order_id: str
    disposition: str
    contact_name: str
    agent_id: str
    structured_note: str
    confirmation_record: ConfirmationRecord


def map_disposition_code(raw_code: object) -> str:
    """Maps numeric or symbolic dialer disposition codes to canonical status labels."""
    if raw_code is None:
        return "NO_ANSWER"
    token = str(raw_code).strip().upper()
    if token.endswith(".0"):
        token = token[:-2]
    return DISPOSITION_MAP.get(token, "NO_ANSWER")


def reconcile_campaign_report(
    report_csv_path: Path,
    *,
    output_csv_path: Path | None = None,
    default_agent_id: str = "agent_auto",
) -> tuple[list[ReconciledOutcome], dict[str, int]]:
    """Reads a downloaded WebForms campaign report and emits reconciled dispatch payloads."""
    outcomes: list[ReconciledOutcome] = []
    counts: Counter[str] = Counter()

    with open(report_csv_path, encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle)
        for row in reader:
            order_id = str(row.get("order_id") or row.get("ORDER_REF") or "").strip()
            if not order_id:
                continue
            disposition = map_disposition_code(
                row.get("disposition_code") or row.get("disposition")
            )
            contact_name = str(row.get("contact_name") or row.get("CUSTOMER_NAME") or "").strip()
            agent_id = str(row.get("agent_id") or default_agent_id).strip()
            call_ts = str(row.get("call_timestamp") or "").strip()
            dialed_phone = str(row.get("dialed_phone") or "").strip()
            structured_note = (
                f"[{disposition}] phone={dialed_phone or 'N/A'} "
                f"ts={call_ts or 'N/A'} agent={agent_id}"
            )
            record = ConfirmationRecord(
                order_id=order_id,
                status_label=disposition,
                contact_name=contact_name,
                agent_id=agent_id,
                notes=structured_note,
            )
            outcomes.append(
                ReconciledOutcome(
                    order_id=order_id,
                    disposition=disposition,
                    contact_name=contact_name,
                    agent_id=agent_id,
                    structured_note=structured_note,
                    confirmation_record=record,
                )
            )
            counts[disposition] += 1

    if output_csv_path is not None:
        _write_reconciled_csv(output_csv_path, outcomes)

    return outcomes, dict(counts)


def _write_reconciled_csv(
    output_csv_path: Path,
    outcomes: list[ReconciledOutcome],
) -> None:
    output_csv_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = output_csv_path.with_name(f"{output_csv_path.name}.tmp")
    fieldnames = [
        "order_id",
        "confirmation_status",
        "contact_name",
        "agent_id",
        "notes",
    ]
    with open(tmp_path, mode="w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        for item in outcomes:
            writer.writerow(
                {
                    "order_id": item.order_id,
                    "confirmation_status": item.disposition,
                    "contact_name": item.contact_name,
                    "agent_id": item.agent_id,
                    "notes": item.structured_note,
                }
            )
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp_path, output_csv_path)
