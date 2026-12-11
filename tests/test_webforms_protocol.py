"""Tests for stateful WebForms (__VIEWSTATE / __EVENTVALIDATION / AJAX deltas) protocol."""

from pathlib import Path

from protocol_rpa.campaigns.webforms_client import (
    GridStateEncoder,
    WebFormsDialerClient,
    extract_form_state,
    normalize_legacy_url,
    parse_grid_pager,
    parse_grid_rows,
)
from protocol_rpa.config import EngineConfig
from protocol_rpa.http_client import PooledHttpSession


def test_grid_delta_encoders_and_legacy_url_normalization() -> None:
    assert "%C3%A9" in normalize_legacy_url("/dialer/Caf%u00E9.aspx")
    assert "PageChanged" in GridStateEncoder.page_changed(2)
    assert "SelectedRows" in GridStateEncoder.select_row("0_1")


def test_webforms_client_login_pagination_selection_upload_and_report(
    engine_config: EngineConfig,
    asgi_session: PooledHttpSession,
    tmp_path: Path,
) -> None:
    client = WebFormsDialerClient(engine_config, session=asgi_session)
    client.login()

    campaigns = client.list_campaigns_all_pages()
    codes = [c["campaign_code"] for c in campaigns]
    assert codes == [
        "CMP-RETENTION-01",
        "CMP-EXPEDITE-02",
        "CMP-CALLBACK-03",
        "CMP-SATELLITE-04",
    ]

    selection = client.select_campaign_row("CMP-EXPEDITE-02")
    assert selection["portal_selected"] == "CMP-EXPEDITE-02"

    batch_csv = tmp_path / "batch.csv"
    batch_csv.write_text(
        "PHONE_1,ORDER_REF,CUSTOMER_NAME\n"
        "03035550101,ORD-DISP-1001,Alice Morgan\n"
        "03035550102,ORD-DISP-1002,Bob Carter\n",
        encoding="utf-8",
    )
    uploaded = client.upload_contact_batch(
        batch_name="WAVE-TEST-01",
        csv_path=batch_csv,
        campaign_code="CMP-EXPEDITE-02",
    )
    assert uploaded["row_count"] == "2"

    report_path = client.download_campaign_report(
        campaign_code="CMP-EXPEDITE-02",
        output_path=tmp_path / "report.csv",
    )
    content = report_path.read_text(encoding="utf-8")
    assert "ORD-DISP-1001" in content
    assert "ORD-DISP-1002" in content


def test_html_form_and_grid_parsers() -> None:
    sample_html = (
        '<form id="Form1" action="/dialer/Test.aspx">'
        '<input type="hidden" name="__VIEWSTATE" value="vs123" />'
        '<select name="ddl"><option value="A">Alpha</option><option value="B" selected>Beta</option></select>'
        '<table id="gridX">'
        '<tr id="gridXr_0" level="0_0"><td>C1</td><td>Desc 1</td></tr>'
        '<tr><td id="gridX_pager">1 <a href="javascript:pageGrid(\'gridX\', 2)">2</a></td></tr>'
        "</table></form>"
    )
    action, fields = extract_form_state(sample_html)
    assert action == "/dialer/Test.aspx"
    assert fields["__VIEWSTATE"] == "vs123"
    assert fields["ddl"] == "B"
    rows = parse_grid_rows(sample_html, "gridX")
    assert len(rows) == 1
    assert rows[0].cells == ("C1", "Desc 1")
    current, linked = parse_grid_pager(sample_html, "gridX")
    assert current == 1
    assert linked == [2]
