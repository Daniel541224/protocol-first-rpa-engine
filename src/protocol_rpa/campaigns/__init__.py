"""Outbound campaign orchestration subpackage."""

from protocol_rpa.campaigns.contact_prep import (
    ContactCadencePolicy,
    PreparedContactRow,
    build_cadence_matrix,
    prepare_contact_batch,
    sanitize_phone_number,
    write_prepared_batch_csv,
)
from protocol_rpa.campaigns.outcome_reconciler import (
    ReconciledOutcome,
    map_disposition_code,
    reconcile_campaign_report,
)
from protocol_rpa.campaigns.state_checkpoint import PIPELINE_STAGES, CampaignCheckpointStore
from protocol_rpa.campaigns.webforms_client import (
    GridRow,
    GridStateEncoder,
    WebFormsAuthError,
    WebFormsDialerClient,
    WebFormsProtocolError,
    extract_form_state,
    normalize_legacy_url,
    parse_grid_pager,
    parse_grid_rows,
)

__all__ = [
    "PIPELINE_STAGES",
    "CampaignCheckpointStore",
    "ContactCadencePolicy",
    "GridRow",
    "GridStateEncoder",
    "PreparedContactRow",
    "ReconciledOutcome",
    "WebFormsAuthError",
    "WebFormsDialerClient",
    "WebFormsProtocolError",
    "build_cadence_matrix",
    "extract_form_state",
    "map_disposition_code",
    "normalize_legacy_url",
    "parse_grid_pager",
    "parse_grid_rows",
    "prepare_contact_batch",
    "reconcile_campaign_report",
    "sanitize_phone_number",
    "write_prepared_batch_csv",
]
