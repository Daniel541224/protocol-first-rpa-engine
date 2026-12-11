"""Tests for 3-stage campaign checkpointing, contact prep, cadence matrix, and reconciliation."""

from pathlib import Path

from protocol_rpa.campaigns.contact_prep import (
    ContactCadencePolicy,
    build_cadence_matrix,
    prepare_contact_batch,
    sanitize_phone_number,
)
from protocol_rpa.campaigns.outcome_reconciler import (
    map_disposition_code,
    reconcile_campaign_report,
)
from protocol_rpa.campaigns.state_checkpoint import PIPELINE_STAGES, CampaignCheckpointStore


def test_phone_sanitization_and_cadence_matrix() -> None:
    assert sanitize_phone_number("1-800-555-0199") == "08005550199"
    assert sanitize_phone_number("99999999") == ""
    assert sanitize_phone_number("123") == ""

    policy = ContactCadencePolicy(channel_slots=2, attempts_per_channel=3)
    matrix = build_cadence_matrix(["03035550101", "03035550102", "03035550103"], policy=policy)
    assert matrix == (
        "03035550101",
        "03035550102",
        "03035550101",
        "03035550102",
        "03035550101",
        "03035550102",
    )
    # Excluded reason suppresses outbound cadence generation
    assert build_cadence_matrix(["03035550101"], reason_code="VISIT_CONFIRMED") == ()


def test_prepare_contact_batch_deduplicates_orders_and_writes_csv(tmp_path: Path) -> None:
    raw = [
        {
            "account_id": "ACC-1",
            "order_id": "ORD-1",
            "customer_name": "Alice",
            "address": "10 Main St",
            "primary_phone": "303-555-0101",
            "secondary_phone": "303-555-0101",
            "tertiary_phone": "",
            "segment": "RESIDENTIAL",
            "zone": "ZONE-ALPHA",
            "reason_code": "PENDING",
        },
        {
            "account_id": "ACC-1",
            "order_id": "ORD-1",
            "customer_name": "Alice Duplicate",
            "address": "10 Main St",
            "primary_phone": "303-555-0101",
            "secondary_phone": "",
            "tertiary_phone": "",
            "segment": "RESIDENTIAL",
            "zone": "ZONE-ALPHA",
            "reason_code": "PENDING",
        },
    ]
    out_csv = tmp_path / "prepared.csv"
    prepared = prepare_contact_batch(raw, output_csv_path=out_csv)
    assert len(prepared) == 1
    assert prepared[0].phone_numbers == ("03035550101",)
    assert out_csv.exists()


def test_checkpoint_resumability_and_outcome_reconciler(tmp_path: Path) -> None:
    ckpt_path = tmp_path / "checkpoint.json"
    store = CampaignCheckpointStore(ckpt_path)
    assert store.pending_stages() == list(PIPELINE_STAGES)

    store.mark_stage_complete("prepare", artifacts={"rows": 5})
    reloaded = CampaignCheckpointStore(ckpt_path)
    assert reloaded.is_stage_complete("prepare") is True
    assert reloaded.pending_stages() == ["dialer_sync", "reconcile"]

    report_csv = tmp_path / "campaign_report.csv"
    report_csv.write_text(
        "order_id,contact_name,dialed_phone,disposition_code,agent_id,call_timestamp\n"
        "ORD-10,Jane Doe,03035550101,1,agent_01,2026-12-10T10:00:00\n"
        "ORD-11,John Roe,03035550102,4.0,agent_02,2026-12-10T10:05:00\n",
        encoding="utf-8",
    )
    reconciled_csv = tmp_path / "reconciled.csv"
    outcomes, counts = reconcile_campaign_report(report_csv, output_csv_path=reconciled_csv)
    assert len(outcomes) == 2
    assert counts == {"CONFIRMED": 1, "RESCHEDULED": 1}
    assert map_disposition_code("3") == "EXPEDITED"
    assert reconciled_csv.exists()
