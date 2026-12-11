"""End-to-end offline demo and reproducible throughput benchmark against local mock portals."""

from __future__ import annotations

import csv
import json
import socket
import sys
import tempfile
import threading
import time
from collections import Counter
from pathlib import Path

import uvicorn

ROOT_DIR = Path(__file__).resolve().parents[1]
SRC_DIR = ROOT_DIR / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from scripts.generate_mock_data import generate_raw_contacts, generate_service_orders  # noqa: E402

from protocol_rpa.campaigns.contact_prep import prepare_contact_batch  # noqa: E402
from protocol_rpa.campaigns.outcome_reconciler import reconcile_campaign_report  # noqa: E402
from protocol_rpa.campaigns.state_checkpoint import CampaignCheckpointStore  # noqa: E402
from protocol_rpa.campaigns.webforms_client import WebFormsDialerClient  # noqa: E402
from protocol_rpa.config import (  # noqa: E402
    AuthSettings,
    EngineConfig,
    HttpSettings,
    PortalSettings,
    SchedulingSettings,
)
from protocol_rpa.dispatch.field_sync_client import FieldSyncClient  # noqa: E402
from protocol_rpa.mock_portals.app import MockPortalState, create_mock_app  # noqa: E402
from protocol_rpa.scheduling.audit_reporter import repack_no_capacity_orders, write_audit_reports  # noqa: E402
from protocol_rpa.scheduling.history_store import HistoryStore  # noqa: E402
from protocol_rpa.scheduling.models import OrderInput  # noqa: E402
from protocol_rpa.scheduling.slot_scheduler import SlotScheduler  # noqa: E402


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _load_orders(csv_path: Path) -> list[OrderInput]:
    orders: list[OrderInput] = []
    with open(csv_path, encoding="utf-8", newline="") as handle:
        for row in csv.DictReader(handle):
            orders.append(
                OrderInput(
                    order_id=row["order_id"],
                    order_type_raw=row["order_type"],
                    missing_profile_data=row["missing_profile_data"] == "YES",
                    metadata={
                        "account_id": row["account_id"],
                        "network_type": row["network_type"],
                        "city": row["city"],
                        "partner": row["partner"],
                        "work_class": row["work_class"],
                    },
                )
            )
    return orders


def run_demo() -> dict[str, object]:
    """Starts local FastAPI mock portals, runs all 3 engines E2E, and prints benchmarks."""
    port = _find_free_port()
    state = MockPortalState(latency_seconds=0.008)
    state.seed_defaults()
    # Expand capacity for benchmark orders
    for offset in range(1, 15):
        day_str = (state.reference_date.fromordinal(state.reference_date.toordinal() + offset)).isoformat()
        state.zone_capacities[("ZONE-ALPHA", day_str, "08-12")] = 200
        state.zone_capacities[("ZONE-BETA", day_str, "08-12")] = 200
        state.zone_capacities[("METRO-MULTIPARTNER", day_str, "08-12")] = 200

    app = create_mock_app(state)
    uvi_config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(uvi_config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    # Wait briefly for Uvicorn socket readiness
    deadline = time.monotonic() + 5.0
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.02)

    try:
        with tempfile.TemporaryDirectory() as tmp_str:
            work_dir = Path(tmp_str)
            orders_csv = generate_service_orders(work_dir / "orders.csv", count=120)
            contacts_csv = generate_raw_contacts(work_dir / "contacts.csv", count=24)
            orders = _load_orders(orders_csv)
            for ord_item in orders:
                city = ord_item.metadata.get("city", "")
                if city:
                    state.order_zone_overrides[ord_item.order_id] = city

            base_url = f"http://127.0.0.1:{port}"
            config = EngineConfig(
                http=HttpSettings(timeout_seconds=10.0, max_retries=1),
                auth=AuthSettings(
                    otp_endpoint=f"{base_url}/scheduling/api/otp/latest",
                ),
                portals=PortalSettings(
                    scheduling_base_url=f"{base_url}/scheduling",
                    dispatch_base_url=f"{base_url}/dispatch",
                    campaigns_base_url=f"{base_url}/dialer",
                ),
                scheduling=SchedulingSettings(same_day_mode="off", history_retention_days=30),
                state_dir=work_dir / "state",
                output_dir=work_dir / "output",
            )

            # 1A. Benchmark Scheduling WITHOUT negative-capacity cache
            state_no_cache = SlotScheduler(
                config,
                history_store=HistoryStore(work_dir / "state" / "hist_nocache.json"),
                enable_negative_cache=False,
            )
            t0 = time.perf_counter()
            res_no_cache = state_no_cache.process_batch(orders)
            elapsed_no_cache = time.perf_counter() - t0
            reqs_no_cache = sum(r.http_requests_made for r in res_no_cache)

            # Reset zone capacity before cached run so both see identical inventory
            for offset in range(1, 15):
                day_str = (state.reference_date.fromordinal(state.reference_date.toordinal() + offset)).isoformat()
                state.zone_capacities[("ZONE-ALPHA", day_str, "08-12")] = 200
                state.zone_capacities[("ZONE-BETA", day_str, "08-12")] = 200
                state.zone_capacities[("METRO-MULTIPARTNER", day_str, "08-12")] = 200

            # 1B. Benchmark Scheduling WITH negative-capacity memoization
            history = HistoryStore(work_dir / "state" / "hist_cached.json")
            scheduler_cached = SlotScheduler(
                config,
                history_store=history,
                enable_negative_cache=True,
            )
            t1 = time.perf_counter()
            res_cached = scheduler_cached.process_batch(orders)
            elapsed_cached = time.perf_counter() - t1
            reqs_cached = sum(r.http_requests_made for r in res_cached)
            cache_hits = sum(1 for r in res_cached if r.cache_hit)

            audit_summary = write_audit_reports(
                res_cached,
                csv_path=config.output_dir / "scheduling_audit.csv",
                xlsx_path=config.output_dir / "scheduling_audit.xlsx",
            )
            repacked_count, repacked_by_type = repack_no_capacity_orders(
                config.output_dir / "scheduling_audit.xlsx",
                config.output_dir / "retry_queue.csv",
            )

            # 2. Field Dispatch Portal: Bootstrap -> Stream Export -> Atomic Confirmation
            dispatch_client = FieldSyncClient(config)
            dispatch_client.bootstrap_session()
            export_path = dispatch_client.stream_dispatch_export(
                zone_code="ALL",
                output_path=config.output_dir / "dispatch_export.csv",
            )

            # 3. Outbound Campaign 3-Stage Pipeline (Prepare -> WebForms Dialer -> Reconcile)
            checkpoint = CampaignCheckpointStore(config.state_dir / "campaign_checkpoint.json")
            with open(contacts_csv, encoding="utf-8", newline="") as handle:
                raw_contacts = list(csv.DictReader(handle))
            prepared_csv = config.output_dir / "dialer_batch.csv"
            prepared = prepare_contact_batch(raw_contacts, output_csv_path=prepared_csv)
            checkpoint.mark_stage_complete("prepare", artifacts={"rows": len(prepared)})

            dialer = WebFormsDialerClient(config)
            dialer.login()
            campaigns = dialer.list_campaigns_all_pages()
            dialer.select_campaign_row("CMP-RETENTION-01")
            batch_info = dialer.upload_contact_batch(
                batch_name="DEMO-WAVE-01",
                csv_path=prepared_csv,
                campaign_code="CMP-RETENTION-01",
            )
            report_csv = dialer.download_campaign_report(
                campaign_code="CMP-RETENTION-01",
                output_path=config.output_dir / "campaign_report.csv",
            )
            checkpoint.mark_stage_complete("dialer_sync", artifacts=batch_info)

            reconciled_csv = config.output_dir / "reconciled_dispatch.csv"
            outcomes, outcome_counts = reconcile_campaign_report(
                report_csv,
                output_csv_path=reconciled_csv,
            )
            checkpoint.mark_stage_complete(
                "reconcile", artifacts={"total": len(outcomes), "counts": outcome_counts}
            )

            confirm_results = dispatch_client.confirm_batch_csv(
                reconciled_csv,
                config.output_dir / "dispatch_confirmations.csv",
            )
            confirm_summary = dict(Counter(r.outcome for r in confirm_results))

            metrics = {
                "scheduling_orders": len(orders),
                "no_cache_seconds": round(elapsed_no_cache, 4),
                "no_cache_throughput_orders_per_min": round((len(orders) / elapsed_no_cache) * 60, 1),
                "no_cache_http_requests": reqs_no_cache,
                "cached_seconds": round(elapsed_cached, 4),
                "cached_throughput_orders_per_min": round((len(orders) / elapsed_cached) * 60, 1),
                "cached_http_requests": reqs_cached,
                "negative_cache_hits": cache_hits,
                "http_request_reduction_pct": round(
                    ((reqs_no_cache - reqs_cached) / max(1, reqs_no_cache)) * 100, 1
                ),
                "scheduling_audit_summary": audit_summary,
                "repacked_no_capacity_orders": repacked_count,
                "repacked_by_type": repacked_by_type,
                "dispatch_export_bytes": export_path.stat().st_size,
                "webforms_campaigns_discovered": len(campaigns),
                "campaign_prepared_contacts": len(prepared),
                "campaign_reconciled_counts": outcome_counts,
                "dispatch_confirmations": confirm_summary,
            }
            print(json.dumps(metrics, indent=2))
            return metrics
    finally:
        server.should_exit = True
        thread.join(timeout=3.0)


if __name__ == "__main__":
    run_demo()
