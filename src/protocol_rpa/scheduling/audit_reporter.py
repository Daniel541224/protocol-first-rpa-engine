"""CSV/XLSX audit reporting and atomic retry repacking for unscheduled orders."""

from __future__ import annotations

import csv
import os
from collections import Counter
from pathlib import Path

import openpyxl

from protocol_rpa.scheduling.models import (
    ExecutionPath,
    OrderResult,
    is_valid_service_partner,
    normalize_network_type,
)

AUDIT_HEADERS = (
    "order_id",
    "order_label",
    "execution_path",
    "slot_detail",
    "reason",
    "cache_hit",
    "http_requests_made",
    "account_id",
    "network_type",
    "city",
    "partner",
    "work_class",
    "processed_at",
)

RETRY_HEADERS = (
    "order_id",
    "order_type",
    "account_id",
    "network_type",
    "city",
    "partner",
    "work_class",
    "missing_profile_data",
)

_INVALID_FIELD_TOKENS = frozenset({"", "NODATA", "NO DATA", "NAN", "NONE", "NULL"})


def _atomic_write_csv(path: Path, headers: tuple[str, ...], rows: list[dict[str, str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f"{path.name}.tmp")
    with open(tmp_path, mode="w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(headers))
        writer.writeheader()
        writer.writerows(rows)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp_path, path)


def write_audit_reports(
    results: list[OrderResult],
    *,
    csv_path: Path,
    xlsx_path: Path | None = None,
) -> dict[str, int]:
    """Writes scheduling execution results to CSV and optional multi-sheet XLSX.

    Returns:
        Summary count mapping by ``ExecutionPath`` value.
    """
    rows: list[dict[str, str]] = []
    summary: Counter[str] = Counter()

    for res in results:
        summary[res.execution_path.value] += 1
        meta = res.metadata or {}
        rows.append(
            {
                "order_id": res.order_id,
                "order_label": res.order_label,
                "execution_path": res.execution_path.value,
                "slot_detail": res.slot_detail,
                "reason": res.reason,
                "cache_hit": "true" if res.cache_hit else "false",
                "http_requests_made": str(res.http_requests_made),
                "account_id": str(meta.get("account_id", "")),
                "network_type": normalize_network_type(meta.get("network_type", "")),
                "city": str(meta.get("city", "")),
                "partner": str(meta.get("partner", "")),
                "work_class": str(meta.get("work_class", "")),
                "processed_at": res.processed_at,
            }
        )

    _atomic_write_csv(csv_path, AUDIT_HEADERS, rows)

    if xlsx_path is not None:
        xlsx_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_xlsx = xlsx_path.with_name(f"{xlsx_path.name}.tmp.xlsx")
        wb = openpyxl.Workbook()
        ws_results = wb.active
        assert ws_results is not None
        ws_results.title = "Results"
        ws_results.append(list(AUDIT_HEADERS))
        for row in rows:
            ws_results.append([row[col] for col in AUDIT_HEADERS])

        ws_summary = wb.create_sheet(title="Summary")
        ws_summary.append(["execution_path", "count"])
        for path_name, count in sorted(summary.items()):
            ws_summary.append([path_name, count])

        wb.save(tmp_xlsx)
        wb.close()
        os.replace(tmp_xlsx, xlsx_path)

    return dict(summary)


def repack_no_capacity_orders(
    audit_xlsx_path: Path,
    retry_csv_path: Path,
) -> tuple[int, dict[str, int]]:
    """Extracts ``NO_CAPACITY`` rows from an audit workbook into an atomic retry CSV.

    Returns:
        Tuple ``(total_repacked, counts_by_order_label)``.
    """
    if not audit_xlsx_path.exists():
        return 0, {}

    wb = openpyxl.load_workbook(audit_xlsx_path, read_only=True, data_only=True)
    try:
        ws = wb["Results"] if "Results" in wb.sheetnames else wb.active
        if ws is None:
            return 0, {}
        row_iter = ws.iter_rows(values_only=True)
        headers = [str(h or "").strip() for h in next(row_iter, ())]
        if not headers:
            return 0, {}
        idx = {name: i for i, name in enumerate(headers)}
        required = {"order_id", "order_label", "execution_path"}
        if not required.issubset(idx.keys()):
            return 0, {}

        pending: list[dict[str, str]] = []
        seen_ids: set[str] = set()
        by_type: Counter[str] = Counter()

        for raw_row in row_iter:
            if not raw_row:
                continue

            def cell(col: str, row_tuple: tuple[object, ...] = raw_row) -> str:
                pos = idx.get(col)
                if pos is None or pos >= len(row_tuple) or row_tuple[pos] is None:
                    return ""
                return str(row_tuple[pos]).strip()

            if cell("execution_path") != ExecutionPath.NO_CAPACITY.value:
                continue
            order_id = cell("order_id")
            order_label = cell("order_label")
            if not order_id or not order_label or order_id in seen_ids:
                continue
            seen_ids.add(order_id)

            network = normalize_network_type(cell("network_type"))
            city = cell("city")
            partner = cell("partner")
            work_class = cell("work_class")
            missing_flag = (
                network.upper() in _INVALID_FIELD_TOKENS
                or city.upper() in _INVALID_FIELD_TOKENS
                or not is_valid_service_partner(partner)
                or work_class.upper() in _INVALID_FIELD_TOKENS
            )
            pending.append(
                {
                    "order_id": order_id,
                    "order_type": order_label,
                    "account_id": cell("account_id"),
                    "network_type": network,
                    "city": city,
                    "partner": partner,
                    "work_class": work_class,
                    "missing_profile_data": "YES" if missing_flag else "NO",
                }
            )
            by_type[order_label] += 1
    finally:
        wb.close()

    if not pending:
        return 0, {}

    _atomic_write_csv(retry_csv_path, RETRY_HEADERS, pending)
    return len(pending), dict(by_type)
