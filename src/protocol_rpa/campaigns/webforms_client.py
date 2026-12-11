"""Stateful ASP.NET WebForms HTTP client with __VIEWSTATE and AJAX grid delta encoding."""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote, urljoin

import requests
from bs4 import BeautifulSoup, Tag

from protocol_rpa.config import EngineConfig
from protocol_rpa.http_client import (
    PooledHttpSession,
    PortalError,
    build_session_headers,
)

logger = logging.getLogger(__name__)


class WebFormsProtocolError(PortalError):
    """Raised when a WebForms page violates expected form/ViewState contracts."""


class WebFormsAuthError(WebFormsProtocolError):
    """Raised when WebForms credentials or session state are rejected."""


@dataclass(frozen=True)
class GridRow:
    """Single parsed row from a stateful WebForms data grid."""

    level: str
    cells: tuple[str, ...]


class GridStateEncoder:
    """Encodes XML state-delta payloads for AJAX grid pagination and row selection."""

    @staticmethod
    def encode(xml_payload: str) -> str:
        return quote(xml_payload, safe="/")

    @classmethod
    def empty(cls) -> str:
        return cls.encode("<DisplayLayout><StateChanges></StateChanges></DisplayLayout>")

    @classmethod
    def page_changed(cls, page_number: int) -> str:
        return cls.encode(
            "<DisplayLayout><StateChanges>"
            f'<StateChange Type="PageChanged" Value="{page_number}"></StateChange>'
            "</StateChanges></DisplayLayout>"
        )

    @classmethod
    def select_row(cls, level: str) -> str:
        return cls.encode(
            "<DisplayLayout><StateChanges>"
            f'<StateChange Type="ActiveRow" Level="{level}"></StateChange>'
            f'<StateChange Type="SelectedRows" Value="true" Level="{level}"></StateChange>'
            "</StateChanges></DisplayLayout>"
        )


def normalize_legacy_url(raw_url: str) -> str:
    """Converts legacy ``%uXXXX`` UTF-16 URL escapes into standard UTF-8 percent-encoding."""
    if not raw_url or "%u" not in raw_url.lower():
        return raw_url
    return re.sub(
        r"%u([0-9a-fA-F]{4})",
        lambda match: quote(chr(int(match.group(1), 16))),
        raw_url,
    )


def extract_form_state(
    html_text: str,
    *,
    form_id: str | None = "Form1",
) -> tuple[str, dict[str, str]]:
    """Extracts the form action and all serializable fields (including ``__VIEWSTATE``)."""
    soup = BeautifulSoup(html_text or "", "lxml")
    form = soup.find("form", id=form_id) if form_id else soup.find("form")
    if not isinstance(form, Tag):
        form = soup.find("form")
    if not isinstance(form, Tag):
        raise WebFormsProtocolError("HTML response contains no <form> element")

    action = str(form.get("action") or "").strip()
    fields: dict[str, str] = {}

    for tag in form.find_all(["input", "select", "textarea"]):
        if not isinstance(tag, Tag):
            continue
        name = str(tag.get("name") or "").strip()
        if not name or tag.has_attr("disabled"):
            continue
        tag_name = tag.name.lower()
        if tag_name == "input":
            input_type = str(tag.get("type") or "text").lower()
            if input_type in {"submit", "button", "image", "reset", "file"}:
                continue
            if input_type in {"checkbox", "radio"}:
                if tag.has_attr("checked"):
                    fields[name] = str(tag.get("value") or "on")
                continue
            fields[name] = str(tag.get("value") or "")
        elif tag_name == "textarea":
            fields[name] = tag.text or ""
        elif tag_name == "select":
            selected = tag.find("option", selected=True)
            if not isinstance(selected, Tag):
                selected = tag.find("option")
            if isinstance(selected, Tag):
                fields[name] = str(selected.get("value") or selected.get_text(strip=True))
            else:
                fields[name] = ""

    return action, fields


def parse_grid_rows(html_text: str, grid_id: str) -> list[GridRow]:
    """Parses ``<tr id="{grid_id}r_...">`` rows from a WebForms grid table."""
    soup = BeautifulSoup(html_text or "", "lxml")
    prefix = f"{grid_id}r_"
    rows: list[GridRow] = []
    for tr in soup.find_all("tr", id=re.compile(rf"^{re.escape(prefix)}\d+$")):
        if not isinstance(tr, Tag):
            continue
        row_id = str(tr.get("id") or "")
        level = str(tr.get("level") or row_id[len(prefix) :])
        cells = tuple(
            td.get_text(" ", strip=True).replace("\xa0", " ").strip()
            for td in tr.find_all("td", recursive=False)
            if isinstance(td, Tag)
        )
        rows.append(GridRow(level=level, cells=cells))
    return rows


def parse_grid_pager(html_text: str, grid_id: str) -> tuple[int, list[int]]:
    """Parses current page and linked page numbers from ``<td id="{grid_id}_pager">``."""
    soup = BeautifulSoup(html_text or "", "lxml")
    pager_td = soup.find(id=f"{grid_id}_pager")
    if not isinstance(pager_td, Tag):
        return 1, []

    linked_pages: list[int] = []
    for anchor in pager_td.find_all("a"):
        if not isinstance(anchor, Tag):
            continue
        href = str(anchor.get("href") or "")
        match = re.search(
            rf"pageGrid\(\s*['\"]{re.escape(grid_id)}['\"]\s*,\s*(\d+)\s*\)",
            href,
            re.IGNORECASE,
        )
        if match:
            linked_pages.append(int(match.group(1)))

    current_page = 1
    for node in pager_td.find_all(string=True, recursive=False):
        for token in str(node).strip().split():
            if token.isdigit():
                current_page = int(token)
                break

    return current_page, sorted(set(linked_pages))


class WebFormsDialerClient:
    """Stateful HTTP client automating the legacy ASP.NET WebForms Dialer Portal."""

    def __init__(
        self,
        config: EngineConfig,
        *,
        session: requests.Session | None = None,
    ) -> None:
        self.config = config
        self.base_url = config.portals.campaigns_base_url.rstrip("/")
        self.session: requests.Session = session or PooledHttpSession(
            config.http,
            base_url=self.base_url,
            default_referer=f"{self.base_url}/Login.aspx",
        )
        self._authenticated = False

    def _url(self, page: str) -> str:
        return normalize_legacy_url(f"{self.base_url}/{page.lstrip('/')}")

    def login(self) -> None:
        """Authenticates against ``Login.aspx`` preserving ViewState and EventValidation."""
        login_url = self._url("Login.aspx")
        get_resp = self.session.get(
            login_url,
            headers=build_session_headers(user_agent=self.config.http.user_agent),
            timeout=self.config.http.timeout_seconds,
        )
        get_resp.raise_for_status()

        action, fields = extract_form_state(get_resp.text)
        if "__VIEWSTATE" not in fields:
            raise WebFormsProtocolError("Login.aspx missing required __VIEWSTATE field")

        fields["txtUser"] = self.config.auth.username
        fields["txtPassword"] = self.config.auth.password
        fields["__EVENTTARGET"] = "btnLogin"
        fields["__EVENTARGUMENT"] = ""

        post_url = urljoin(login_url, normalize_legacy_url(action)) if action else login_url
        post_resp = self.session.post(
            post_url,
            data=fields,
            headers=build_session_headers(
                user_agent=self.config.http.user_agent,
                origin=self.base_url,
                referer=login_url,
            ),
            timeout=self.config.http.timeout_seconds,
            allow_redirects=True,
        )
        if post_resp.status_code in {401, 403} or "Login.aspx" in str(post_resp.url):
            raise WebFormsAuthError("WebForms dialer authentication failed")

        self._authenticated = True
        logger.info("webforms_auth_success user=%s", self.config.auth.username)

    def ensure_logged_in(self) -> None:
        """Ensures an authenticated WebForms session exists."""
        if not self._authenticated:
            self.login()

    def upload_contact_batch(
        self,
        *,
        batch_name: str,
        csv_path: Path,
        campaign_code: str,
    ) -> dict[str, str]:
        """Uploads a contact batch CSV to ``Batches.aspx`` and associates it with ``campaign_code``."""
        self.ensure_logged_in()
        batches_url = self._url("Batches.aspx")
        page_resp = self.session.get(
            batches_url,
            headers=build_session_headers(user_agent=self.config.http.user_agent),
            timeout=self.config.http.timeout_seconds,
        )
        page_resp.raise_for_status()
        action, fields = extract_form_state(page_resp.text)
        fields["txtBatchName"] = batch_name
        fields["ddlCampaign"] = campaign_code
        fields["__EVENTTARGET"] = "btnUploadBatch"
        fields["__EVENTARGUMENT"] = ""
        fields["gridBatches_State"] = GridStateEncoder.empty()

        post_url = urljoin(batches_url, normalize_legacy_url(action)) if action else batches_url
        with open(csv_path, mode="rb") as handle:
            upload_resp = self.session.post(
                post_url,
                data=fields,
                files={"fileBatch": (csv_path.name, handle, "text/csv")},
                headers=build_session_headers(
                    user_agent=self.config.http.user_agent,
                    origin=self.base_url,
                    referer=batches_url,
                ),
                timeout=self.config.http.timeout_seconds,
            )
        upload_resp.raise_for_status()
        rows = parse_grid_rows(upload_resp.text, "gridBatches")
        matched = next((r for r in rows if batch_name in r.cells), None)
        if matched is None:
            raise WebFormsProtocolError(f"Uploaded batch {batch_name!r} not visible in grid")
        return {
            "batch_id": matched.cells[0],
            "batch_name": matched.cells[1],
            "campaign_code": campaign_code,
            "row_count": matched.cells[2] if len(matched.cells) > 2 else "0",
        }

    def list_campaigns_all_pages(self) -> list[dict[str, str]]:
        """Navigates paginated ``Campaigns.aspx`` via ViewState + ``GridStateEncoder.page_changed``."""
        self.ensure_logged_in()
        campaigns_url = self._url("Campaigns.aspx")
        resp = self.session.get(
            campaigns_url,
            headers=build_session_headers(user_agent=self.config.http.user_agent),
            timeout=self.config.http.timeout_seconds,
        )
        resp.raise_for_status()

        all_campaigns: list[dict[str, str]] = []
        visited_pages: set[int] = set()
        current_html = resp.text

        while True:
            current_page, linked_pages = parse_grid_pager(current_html, "gridCampaigns")
            visited_pages.add(current_page)
            for row in parse_grid_rows(current_html, "gridCampaigns"):
                if len(row.cells) >= 2:
                    all_campaigns.append(
                        {
                            "campaign_code": row.cells[0],
                            "description": row.cells[1],
                            "status": row.cells[2] if len(row.cells) > 2 else "",
                            "level": row.level,
                        }
                    )

            next_pages = [p for p in linked_pages if p not in visited_pages]
            if not next_pages:
                break
            target_page = next_pages[0]
            action, fields = extract_form_state(current_html)
            fields["__EVENTTARGET"] = "gridCampaigns"
            fields["__EVENTARGUMENT"] = f"Page:{target_page}"
            fields["gridCampaigns_State"] = GridStateEncoder.page_changed(target_page)

            post_url = urljoin(campaigns_url, normalize_legacy_url(action)) if action else campaigns_url
            page_resp = self.session.post(
                post_url,
                data=fields,
                headers=build_session_headers(
                    user_agent=self.config.http.user_agent,
                    origin=self.base_url,
                    referer=campaigns_url,
                ),
                timeout=self.config.http.timeout_seconds,
            )
            page_resp.raise_for_status()
            current_html = page_resp.text

        return all_campaigns

    def select_campaign_row(self, campaign_code: str) -> dict[str, str]:
        """Selects a campaign row on ``Campaigns.aspx`` via ``GridStateEncoder.select_row``."""
        self.ensure_logged_in()
        campaigns_url = self._url("Campaigns.aspx")
        resp = self.session.get(
            campaigns_url,
            headers=build_session_headers(user_agent=self.config.http.user_agent),
            timeout=self.config.http.timeout_seconds,
        )
        resp.raise_for_status()

        target_row = next(
            (
                row
                for row in parse_grid_rows(resp.text, "gridCampaigns")
                if row.cells and row.cells[0] == campaign_code
            ),
            None,
        )
        if target_row is None:
            raise WebFormsProtocolError(f"Campaign {campaign_code!r} not found in grid")

        action, fields = extract_form_state(resp.text)
        fields["__EVENTTARGET"] = "gridCampaigns"
        fields["__EVENTARGUMENT"] = f"Select:{target_row.level}"
        fields["gridCampaigns_State"] = GridStateEncoder.select_row(target_row.level)

        post_url = urljoin(campaigns_url, normalize_legacy_url(action)) if action else campaigns_url
        post_resp = self.session.post(
            post_url,
            data=fields,
            headers=build_session_headers(
                user_agent=self.config.http.user_agent,
                origin=self.base_url,
                referer=campaigns_url,
            ),
            timeout=self.config.http.timeout_seconds,
        )
        post_resp.raise_for_status()
        soup = BeautifulSoup(post_resp.text, "lxml")
        selected_banner = soup.find(id="selected_campaign_code")
        return {
            "campaign_code": campaign_code,
            "selected_level": target_row.level,
            "portal_selected": selected_banner.get_text(strip=True) if selected_banner else "",
        }

    def download_campaign_report(
        self,
        *,
        campaign_code: str,
        output_path: Path,
    ) -> Path:
        """Submits the stateful report export postback on ``Reports.aspx`` and saves the CSV."""
        self.ensure_logged_in()
        reports_url = self._url("Reports.aspx")
        resp = self.session.get(
            reports_url,
            headers=build_session_headers(user_agent=self.config.http.user_agent),
            timeout=self.config.http.timeout_seconds,
        )
        resp.raise_for_status()
        action, fields = extract_form_state(resp.text)
        fields["ddlCampaignReport"] = campaign_code
        fields["__EVENTTARGET"] = "btnDownloadReport"
        fields["__EVENTARGUMENT"] = ""

        post_url = urljoin(reports_url, normalize_legacy_url(action)) if action else reports_url
        export_resp = self.session.post(
            post_url,
            data=fields,
            headers=build_session_headers(
                user_agent=self.config.http.user_agent,
                origin=self.base_url,
                referer=reports_url,
            ),
            timeout=self.config.http.timeout_seconds,
        )
        export_resp.raise_for_status()
        output_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = output_path.with_name(f"{output_path.name}.tmp")
        tmp_path.write_bytes(export_resp.content)
        os.replace(tmp_path, output_path)
        return output_path
