"""Tests for Hybrid Session Bootstrap -> Pure HTTP FieldSyncClient."""

import csv
from pathlib import Path

from protocol_rpa.config import EngineConfig
from protocol_rpa.dispatch.field_sync_client import ConfirmationRecord, FieldSyncClient
from protocol_rpa.http_client import PooledHttpSession
from protocol_rpa.mock_portals.app import MockPortalState


def test_field_sync_bootstrap_stream_and_confirm_batch(
    engine_config: EngineConfig,
    portal_state: MockPortalState,
    asgi_session: PooledHttpSession,
    tmp_path: Path,
) -> None:
    client = FieldSyncClient(
        engine_config,
        session=asgi_session,
        session_cache_path=tmp_path / "dispatch_session.json",
    )
    meta = client.bootstrap_session()
    assert meta.csrf_token
    assert (tmp_path / "dispatch_session.json").exists()

    export_file = client.stream_dispatch_export(
        zone_code="ZONE-ALPHA",
        output_path=tmp_path / "export.csv",
    )
    rows = list(csv.DictReader(export_file.read_text(encoding="utf-8").splitlines()))
    assert len(rows) == 2
    assert all(r["zone"] == "ZONE-ALPHA" for r in rows)

    input_csv = tmp_path / "confirm_in.csv"
    input_csv.write_text(
        "order_id,confirmation_status,contact_name,agent_id,notes\n"
        "ORD-DISP-1001,CONFIRMED,Jane Doe,agent_01,Confirmed morning window\n"
        "ORD-DISP-1003,CONFIRMED,Subscriber,agent_01,Should skip cancelled\n"
        "ORD-DISP-9999,CONFIRMED,John Smith,agent_01,Missing order\n",
        encoding="utf-8",
    )
    audit_csv = tmp_path / "confirm_audit.csv"
    results = client.confirm_batch_csv(input_csv, audit_csv)

    by_order = {r.order_id: r for r in results}
    assert by_order["ORD-DISP-1001"].outcome == "CONFIRMED"
    assert by_order["ORD-DISP-1003"].outcome == "SKIPPED"
    assert by_order["ORD-DISP-9999"].outcome == "SKIPPED"
    assert portal_state.dispatch_activities["ORD-DISP-1001"]["status"] == "confirmed"
    assert audit_csv.exists()


def test_field_sync_reauthenticates_on_session_expiry_and_supports_dry_run(
    engine_config: EngineConfig,
    portal_state: MockPortalState,
    asgi_session: PooledHttpSession,
    tmp_path: Path,
) -> None:
    client = FieldSyncClient(
        engine_config,
        session=asgi_session,
        session_cache_path=tmp_path / "dispatch_session_reauth.json",
    )
    client.bootstrap_session()
    # Evict server sessions so next HTTP call triggers transparent bootstrap refresh
    portal_state.dispatch_sessions.clear()

    dry_res = client.confirm_order(
        ConfirmationRecord(
            order_id="ORD-DISP-1002",
            status_label="EXPEDITED",
            contact_name="Subscriber",
            agent_id="agent_02",
            notes="Dry run check",
        ),
        dry_run=True,
    )
    assert dry_res.outcome == "DRY_RUN"
    assert portal_state.dispatch_activities["ORD-DISP-1002"]["status"] == "pending"
