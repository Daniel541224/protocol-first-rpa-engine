"""End-to-end tests for SlotScheduler against the in-process FastAPI mock portal."""

from pathlib import Path

from protocol_rpa.config import EngineConfig
from protocol_rpa.http_client import PooledHttpSession
from protocol_rpa.mock_portals.app import MockPortalState
from protocol_rpa.scheduling.audit_reporter import repack_no_capacity_orders, write_audit_reports
from protocol_rpa.scheduling.history_store import HistoryStore
from protocol_rpa.scheduling.models import ExecutionPath, OrderInput
from protocol_rpa.scheduling.slot_scheduler import SlotScheduler


def test_scheduler_e2e_paths_negative_cache_and_repack(
    engine_config: EngineConfig,
    portal_state: MockPortalState,
    asgi_session: PooledHttpSession,
    tmp_path: Path,
) -> None:
    portal_state.enterprise_orders.add("ORD-ENT-002")
    portal_state.order_zone_overrides["ORD-NOCAP-1"] = "ZONE-GAMMA"
    portal_state.order_zone_overrides["ORD-NOCAP-2"] = "ZONE-GAMMA"
    portal_state.order_zone_overrides["ORD-MULTI-1"] = "METRO-MULTIPARTNER"
    portal_state.order_zone_overrides["ORD-MULTI-2"] = "METRO-MULTIPARTNER"
    # Exhaust METRO-MULTIPARTNER so we verify city exclusion from negative cache
    for k in list(portal_state.zone_capacities.keys()):
        if k[0] == "METRO-MULTIPARTNER":
            portal_state.zone_capacities[k] = 0

    orders = [
        OrderInput(
            order_id="ORD-CLOSED-001",
            order_type_raw="INSTALL",
            metadata={
                "account_id": "ACC-1",
                "network_type": "FIBER",
                "city": "ZONE-ALPHA",
                "partner": "NorthGrid Services",
                "work_class": "RESIDENTIAL_INSTALL",
            },
        ),
        OrderInput(
            order_id="ORD-ENT-002",
            order_type_raw="INSTALL",
            metadata={
                "account_id": "ACC-2",
                "network_type": "FIBER",
                "city": "ZONE-ALPHA",
                "partner": "NorthGrid Services",
                "work_class": "ENTERPRISE_INSTALL",
            },
        ),
        OrderInput(
            order_id="ORD-NOCAP-1",
            order_type_raw="REPAIR",
            metadata={
                "account_id": "ACC-3",
                "network_type": "COAX",
                "city": "ZONE-GAMMA",
                "partner": "Gamma Field Ops",
                "work_class": "STANDARD_REPAIR",
            },
        ),
        OrderInput(
            order_id="ORD-NOCAP-2",
            order_type_raw="REPAIR",
            metadata={
                "account_id": "ACC-4",
                "network_type": "COAX",
                "city": "ZONE-GAMMA",
                "partner": "Gamma Field Ops",
                "work_class": "STANDARD_REPAIR",
            },
        ),
        OrderInput(
            order_id="ORD-MULTI-1",
            order_type_raw="INSTALL",
            metadata={
                "account_id": "ACC-5",
                "network_type": "FIBER",
                "city": "METRO-MULTIPARTNER",
                "partner": "Metro Alliance",
                "work_class": "RESIDENTIAL_INSTALL",
            },
        ),
        OrderInput(
            order_id="ORD-MULTI-2",
            order_type_raw="INSTALL",
            metadata={
                "account_id": "ACC-6",
                "network_type": "FIBER",
                "city": "METRO-MULTIPARTNER",
                "partner": "Metro Alliance",
                "work_class": "RESIDENTIAL_INSTALL",
            },
        ),
    ]

    history = HistoryStore(tmp_path / "history.json")
    scheduler = SlotScheduler(
        engine_config,
        session=asgi_session,
        history_store=history,
        enable_negative_cache=True,
        today_override=portal_state.reference_date,
    )
    results = scheduler.process_batch(orders)

    by_id = {r.order_id: r for r in results}
    assert by_id["ORD-CLOSED-001"].execution_path is ExecutionPath.NON_SCHEDULABLE
    assert by_id["ORD-ENT-002"].execution_path is ExecutionPath.SCHEDULED
    assert by_id["ORD-NOCAP-1"].execution_path is ExecutionPath.NO_CAPACITY
    assert by_id["ORD-NOCAP-1"].cache_hit is False
    assert by_id["ORD-NOCAP-2"].execution_path is ExecutionPath.NO_CAPACITY
    assert by_id["ORD-NOCAP-2"].cache_hit is True
    assert by_id["ORD-NOCAP-2"].http_requests_made == 0
    # Excluded multi-partner hub must always query live capacity rather than hitting cache
    assert by_id["ORD-MULTI-2"].cache_hit is False
    assert by_id["ORD-MULTI-2"].http_requests_made > 0

    # Re-running the same batch must skip ORD-ENT-002 idempotently via HistoryStore
    second_pass = scheduler.process_batch([orders[1]])
    assert second_pass[0].execution_path is ExecutionPath.ALREADY_BOOKED

    csv_path = tmp_path / "audit.csv"
    xlsx_path = tmp_path / "audit.xlsx"
    retry_csv = tmp_path / "retry.csv"
    summary = write_audit_reports(results, csv_path=csv_path, xlsx_path=xlsx_path)
    assert summary[ExecutionPath.NO_CAPACITY.value] == 4

    repacked, counts = repack_no_capacity_orders(xlsx_path, retry_csv)
    assert repacked == 4
    assert counts["REPAIR"] == 2
    assert counts["INSTALL"] == 2
    assert retry_csv.exists()


def test_scheduler_recovers_from_session_expiry(
    engine_config: EngineConfig,
    portal_state: MockPortalState,
    asgi_session: PooledHttpSession,
    tmp_path: Path,
) -> None:
    scheduler = SlotScheduler(
        engine_config,
        session=asgi_session,
        history_store=HistoryStore(tmp_path / "hist_reauth.json"),
        today_override=portal_state.reference_date,
    )
    scheduler.authenticator.ensure_authenticated()
    # Simulate server-side session eviction mid-batch
    portal_state.scheduling_sessions.clear()

    res = scheduler.process_order(
        OrderInput(
            order_id="ORD-REAUTH-01",
            order_type_raw="INSTALL",
            metadata={
                "account_id": "ACC-99",
                "network_type": "FIBER",
                "city": "ZONE-ALPHA",
                "partner": "NorthGrid Services",
                "work_class": "RESIDENTIAL_INSTALL",
            },
        )
    )
    assert res.execution_path is ExecutionPath.SCHEDULED
