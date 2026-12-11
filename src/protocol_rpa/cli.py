"""Unified command-line interface for the protocol-first RPA automation engine."""

from __future__ import annotations

import argparse
import csv
import json
import logging
from pathlib import Path

import uvicorn

from protocol_rpa.campaigns.contact_prep import prepare_contact_batch
from protocol_rpa.campaigns.outcome_reconciler import reconcile_campaign_report
from protocol_rpa.campaigns.state_checkpoint import CampaignCheckpointStore
from protocol_rpa.campaigns.webforms_client import WebFormsDialerClient
from protocol_rpa.config import EngineConfig, configure_structured_logging
from protocol_rpa.dispatch.field_sync_client import FieldSyncClient
from protocol_rpa.mock_portals.app import create_mock_app
from protocol_rpa.scheduling.audit_reporter import write_audit_reports
from protocol_rpa.scheduling.history_store import HistoryStore
from protocol_rpa.scheduling.models import OrderInput
from protocol_rpa.scheduling.slot_scheduler import SlotScheduler

logger = logging.getLogger(__name__)


def _load_orders_csv(csv_path: Path) -> list[OrderInput]:
    orders: list[OrderInput] = []
    with open(csv_path, encoding="utf-8", newline="") as handle:
        for row in csv.DictReader(handle):
            orders.append(
                OrderInput(
                    order_id=str(row.get("order_id") or "").strip(),
                    order_type_raw=str(row.get("order_type") or "INSTALL").strip(),
                    missing_profile_data=str(row.get("missing_profile_data") or "").upper()
                    in {"YES", "TRUE", "1"},
                    metadata={
                        "account_id": str(row.get("account_id") or "").strip(),
                        "network_type": str(row.get("network_type") or "").strip(),
                        "city": str(row.get("city") or "").strip(),
                        "partner": str(row.get("partner") or "").strip(),
                        "work_class": str(row.get("work_class") or "").strip(),
                    },
                )
            )
    return orders


def _cmd_schedule(args: argparse.Namespace, config: EngineConfig) -> int:
    orders = _load_orders_csv(Path(args.input_csv))
    history = HistoryStore(
        config.state_dir / "booking_history.json",
        retention_days=config.scheduling.history_retention_days,
    )
    scheduler = SlotScheduler(
        config,
        history_store=history,
        enable_negative_cache=not args.no_cache,
    )
    results = scheduler.process_batch(orders)
    summary = write_audit_reports(
        results,
        csv_path=config.output_dir / "scheduling_audit.csv",
        xlsx_path=config.output_dir / "scheduling_audit.xlsx",
    )
    print(json.dumps({"scheduled_summary": summary, "total_orders": len(results)}, indent=2))
    return 0


def _cmd_confirm(args: argparse.Namespace, config: EngineConfig) -> int:
    client = FieldSyncClient(config)
    audit_path = config.output_dir / "dispatch_confirmations.csv"
    results = client.confirm_batch_csv(
        Path(args.input_csv),
        audit_path,
        dry_run=args.dry_run,
    )
    print(json.dumps({"confirmed_rows": len(results), "audit_csv": str(audit_path)}, indent=2))
    return 0


def _cmd_campaign(args: argparse.Namespace, config: EngineConfig) -> int:
    checkpoint = CampaignCheckpointStore(config.state_dir / "campaign_checkpoint.json")
    if args.reset:
        checkpoint.reset()

    prepared_csv = config.output_dir / "dialer_batch.csv"
    report_csv = config.output_dir / "campaign_report.csv"
    reconciled_csv = config.output_dir / "reconciled_dispatch.csv"

    if not checkpoint.is_stage_complete("prepare"):
        with open(args.input_csv, encoding="utf-8", newline="") as handle:
            raw_rows = list(csv.DictReader(handle))
        prepared = prepare_contact_batch(raw_rows, output_csv_path=prepared_csv)
        checkpoint.mark_stage_complete("prepare", artifacts={"rows": len(prepared)})

    if not checkpoint.is_stage_complete("dialer_sync"):
        dialer = WebFormsDialerClient(config)
        dialer.login()
        dialer.select_campaign_row(args.campaign_code)
        upload_info = dialer.upload_contact_batch(
            batch_name=args.batch_name,
            csv_path=prepared_csv,
            campaign_code=args.campaign_code,
        )
        dialer.download_campaign_report(campaign_code=args.campaign_code, output_path=report_csv)
        checkpoint.mark_stage_complete("dialer_sync", artifacts=upload_info)

    if not checkpoint.is_stage_complete("reconcile"):
        outcomes, counts = reconcile_campaign_report(report_csv, output_csv_path=reconciled_csv)
        checkpoint.mark_stage_complete(
            "reconcile", artifacts={"total": len(outcomes), "counts": counts}
        )

    print(json.dumps(checkpoint.state, indent=2))
    return 0


def _cmd_serve_mocks(args: argparse.Namespace) -> int:
    app = create_mock_app()
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")
    return 0


def build_parser() -> argparse.ArgumentParser:
    """Builds the CLI argument parser."""
    parser = argparse.ArgumentParser(
        prog="protocol-rpa",
        description="Protocol-First RPA Automation Engine CLI",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_sched = sub.add_parser("schedule", help="Run pure-HTTP slot scheduling batch")
    p_sched.add_argument("--input-csv", required=True, help="Path to synthetic orders CSV")
    p_sched.add_argument("--no-cache", action="store_true", help="Disable negative-capacity cache")

    p_conf = sub.add_parser("confirm", help="Run field dispatch confirmation batch")
    p_conf.add_argument("--input-csv", required=True, help="Path to confirmation batch CSV")
    p_conf.add_argument("--dry-run", action="store_true", help="Validate without committing")

    p_camp = sub.add_parser("campaign", help="Run 3-stage resumable campaign orchestration")
    p_camp.add_argument("--input-csv", required=True, help="Path to raw contacts CSV")
    p_camp.add_argument("--campaign-code", default="CMP-RETENTION-01")
    p_camp.add_argument("--batch-name", default="WAVE-001")
    p_camp.add_argument("--reset", action="store_true", help="Reset prior checkpoint state")

    p_serve = sub.add_parser("serve-mocks", help="Start local FastAPI mock portals")
    p_serve.add_argument("--host", default="127.0.0.1")
    p_serve.add_argument("--port", type=int, default=8765)

    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint."""
    parser = build_parser()
    args = parser.parse_args(argv)
    config = EngineConfig.from_env()
    configure_structured_logging(config.log_level)

    if args.command == "schedule":
        return _cmd_schedule(args, config)
    if args.command == "confirm":
        return _cmd_confirm(args, config)
    if args.command == "campaign":
        return _cmd_campaign(args, config)
    if args.command == "serve-mocks":
        return _cmd_serve_mocks(args)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
