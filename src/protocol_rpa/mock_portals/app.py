"""Local FastAPI mock server simulating all three enterprise portals offline."""

from __future__ import annotations

import csv
import html
import io
import re
import secrets
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Annotated, Any
from urllib.parse import unquote

from fastapi import FastAPI, File, Form, Header, HTTPException, Request, Response, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse

_PAGE_CHANGED_RE = re.compile(r'Type="PageChanged"\s+Value="(\d+)"')
_SELECT_ROW_RE = re.compile(r'Type="ActiveRow"\s+Level="([^"]+)"')


@dataclass
class MockPortalState:
    """In-memory mutable state shared across the three simulated enterprise portals."""

    username: str = "demo_operator"
    password: str = "demo_secret_pass"
    reference_date: date = field(default_factory=date.today)
    latency_seconds: float = 0.0

    # Scheduling portal state
    pending_2fa: dict[str, str] = field(default_factory=dict)
    latest_otp_by_user: dict[str, str] = field(default_factory=dict)
    scheduling_sessions: dict[str, dict[str, Any]] = field(default_factory=dict)
    scheduling_csrf: dict[str, str] = field(default_factory=dict)
    non_schedulable_orders: dict[str, str] = field(default_factory=dict)
    enterprise_orders: set[str] = field(default_factory=set)
    order_zone_overrides: dict[str, str] = field(default_factory=dict)
    zone_capacities: dict[tuple[str, str, str], int] = field(default_factory=dict)
    booked_orders: dict[str, dict[str, str]] = field(default_factory=dict)

    # Dispatch portal state
    dispatch_sessions: dict[str, dict[str, str]] = field(default_factory=dict)
    dispatch_activities: dict[str, dict[str, str]] = field(default_factory=dict)

    # WebForms dialer portal state
    dialer_sessions: set[str] = field(default_factory=set)
    viewstate_tokens: dict[str, dict[str, str]] = field(default_factory=dict)
    dialer_batches: list[dict[str, str]] = field(default_factory=list)
    dialer_uploaded_contacts: dict[str, list[dict[str, str]]] = field(default_factory=dict)
    dialer_campaigns: list[dict[str, str]] = field(default_factory=list)
    selected_campaign_code: str = ""

    def seed_defaults(self) -> None:
        """Populates deterministic default orders, zone capacities, activities, and campaigns."""
        base_day = self.reference_date
        if not self.zone_capacities:
            for offset in range(1, 15):
                day_str = (base_day + timedelta(days=offset)).isoformat()
                for zone in ("ZONE-ALPHA", "ZONE-BETA", "METRO-MULTIPARTNER"):
                    self.zone_capacities[(zone, day_str, "08-12")] = 25
                    self.zone_capacities[(zone, day_str, "13-18")] = 25
            # Exhaust ZONE-GAMMA across all upcoming days to exercise negative-capacity caching
            for offset in range(0, 35):
                day_str = (base_day + timedelta(days=offset)).isoformat()
                self.zone_capacities[("ZONE-GAMMA", day_str, "08-12")] = 0
                self.zone_capacities[("ZONE-GAMMA", day_str, "13-18")] = 0

        if not self.non_schedulable_orders:
            self.non_schedulable_orders["ORD-CLOSED-001"] = "Order already completed or cancelled"

        if not self.dispatch_activities:
            self.dispatch_activities = {
                "ORD-DISP-1001": {
                    "activity_id": "ACT-9001",
                    "order_id": "ORD-DISP-1001",
                    "zone": "ZONE-ALPHA",
                    "status": "pending",
                    "customer": "Northwind Logistics",
                },
                "ORD-DISP-1002": {
                    "activity_id": "ACT-9002",
                    "order_id": "ORD-DISP-1002",
                    "zone": "ZONE-BETA",
                    "status": "pending",
                    "customer": "Contoso Retail",
                },
                "ORD-DISP-1003": {
                    "activity_id": "ACT-9003",
                    "order_id": "ORD-DISP-1003",
                    "zone": "ZONE-ALPHA",
                    "status": "cancelled",
                    "customer": "Fabrikam Supply",
                },
            }

        if not self.dialer_campaigns:
            self.dialer_campaigns = [
                {"code": "CMP-RETENTION-01", "description": "Backlog Retention Wave", "status": "ACTIVE"},
                {"code": "CMP-EXPEDITE-02", "description": "Expedite Install Queue", "status": "ACTIVE"},
                {"code": "CMP-CALLBACK-03", "description": "Missed Visit Callback", "status": "PAUSED"},
                {"code": "CMP-SATELLITE-04", "description": "Regional Satellite Followup", "status": "ACTIVE"},
            ]


def _render_webform_page(
    *,
    action: str,
    viewstate: str,
    event_validation: str,
    body_html: str,
    title: str = "Enterprise WebForms Dialer",
) -> str:
    return (
        "<!DOCTYPE html><html><head><title>"
        f"{html.escape(title)}</title></head><body>"
        f'<form id="Form1" method="post" action="{html.escape(action)}">'
        f'<input type="hidden" name="__VIEWSTATE" value="{html.escape(viewstate)}" />'
        f'<input type="hidden" name="__EVENTVALIDATION" value="{html.escape(event_validation)}" />'
        '<input type="hidden" name="__EVENTTARGET" value="" />'
        '<input type="hidden" name="__EVENTARGUMENT" value="" />'
        f"{body_html}</form></body></html>"
    )


def create_mock_app(state: MockPortalState | None = None) -> FastAPI:
    """Creates a configured FastAPI application hosting all 3 mock enterprise portals."""
    portal_state = state or MockPortalState()
    portal_state.seed_defaults()

    app = FastAPI(title="Protocol-First RPA Mock Enterprise Portals", version="0.1.0")
    app.state.portal_state = portal_state

    def _maybe_delay() -> None:
        if portal_state.latency_seconds > 0:
            time.sleep(portal_state.latency_seconds)

    def _issue_viewstate(page_name: str) -> tuple[str, str]:
        vs = secrets.token_urlsafe(18)
        ev = secrets.token_urlsafe(12)
        portal_state.viewstate_tokens[vs] = {"page": page_name, "ev": ev}
        return vs, ev

    def _validate_viewstate(page_name: str, viewstate: str, event_validation: str) -> None:
        record = portal_state.viewstate_tokens.get(viewstate)
        if record is None or record["page"] != page_name or record["ev"] != event_validation:
            raise HTTPException(status_code=400, detail="Invalid __VIEWSTATE or __EVENTVALIDATION")

    # ------------------------------------------------------------------
    # PORTAL 1: Scheduling Portal (/scheduling/*)
    # ------------------------------------------------------------------
    @app.get("/scheduling/login.php", response_class=HTMLResponse)
    def scheduling_login_page() -> HTMLResponse:
        token = secrets.token_urlsafe(16)
        portal_state.scheduling_csrf[token] = "login"
        body = (
            '<html><body><form id="login_form" method="post" action="/scheduling/login.php">'
            f'<input type="hidden" name="csrf_token" value="{token}" />'
            '<input type="text" name="username" />'
            '<input type="password" name="password" />'
            '<input type="hidden" name="channel" value="email" />'
            "</form></body></html>"
        )
        return HTMLResponse(content=body)

    @app.post("/scheduling/login.php", response_class=HTMLResponse)
    def scheduling_login_submit(
        username: str = Form(...),
        password: str = Form(...),
        channel: str = Form("email"),
        csrf_token: str = Form(""),
    ) -> HTMLResponse:
        _maybe_delay()
        if csrf_token and portal_state.scheduling_csrf.pop(csrf_token, None) != "login":
            raise HTTPException(status_code=403, detail="Invalid CSRF token")
        if username != portal_state.username or password != portal_state.password:
            raise HTTPException(status_code=401, detail="Invalid credentials")

        otp = f"{secrets.randbelow(900000) + 100000:06d}"
        pending_sid = secrets.token_urlsafe(16)
        next_csrf = secrets.token_urlsafe(16)
        portal_state.pending_2fa[pending_sid] = otp
        portal_state.latest_otp_by_user[username] = otp
        portal_state.scheduling_csrf[next_csrf] = "otp"

        html_body = (
            '<html><body><form id="otp_form" method="post" action="/scheduling/verify_otp.php">'
            f'<input type="hidden" name="csrf_token" value="{next_csrf}" />'
            f'<input type="hidden" name="channel" value="{html.escape(channel)}" />'
            '<input type="text" name="otp_code" />'
            "</form></body></html>"
        )
        resp = HTMLResponse(content=html_body)
        resp.set_cookie("sched_pending_sid", pending_sid, httponly=True)
        return resp

    @app.get("/scheduling/api/otp/latest")
    def scheduling_latest_otp(
        username: str = "demo_operator",
        channel: str = "email",
    ) -> JSONResponse:
        otp = portal_state.latest_otp_by_user.get(username, "")
        if not otp:
            raise HTTPException(status_code=404, detail="No OTP generated")
        return JSONResponse({"username": username, "channel": channel, "otp": otp})

    @app.post("/scheduling/verify_otp.php", response_class=HTMLResponse)
    def scheduling_verify_otp(
        request: Request,
        otp_code: str = Form(...),
        csrf_token: str = Form(""),
    ) -> Response:
        pending_sid = request.cookies.get("sched_pending_sid", "")
        expected_otp = portal_state.pending_2fa.get(pending_sid)
        if csrf_token and portal_state.scheduling_csrf.pop(csrf_token, None) != "otp":
            raise HTTPException(status_code=403, detail="Invalid OTP CSRF token")
        if not expected_otp or otp_code.strip() != expected_otp:
            raise HTTPException(status_code=401, detail="Invalid OTP code")

        portal_state.pending_2fa.pop(pending_sid, None)
        auth_sid = secrets.token_urlsafe(20)
        portal_state.scheduling_sessions[auth_sid] = {"user": portal_state.username}
        resp = RedirectResponse(url="/scheduling/index.php", status_code=303)
        resp.set_cookie("sched_session", auth_sid, httponly=True)
        return resp

    def _require_sched_session(request: Request) -> str:
        sid = request.cookies.get("sched_session", "")
        if sid not in portal_state.scheduling_sessions:
            raise HTTPException(status_code=401, detail="Scheduling session invalid or expired")
        return sid

    @app.get("/scheduling/index.php", response_class=HTMLResponse)
    def scheduling_index(request: Request) -> HTMLResponse:
        _require_sched_session(request)
        return HTMLResponse("<html><body><h1>Scheduling Workspace</h1></body></html>")

    @app.post("/scheduling/order_lookup.php", response_class=HTMLResponse)
    def scheduling_order_lookup(
        request: Request,
        order_id: str = Form(...),
        order_category: str = Form("I"),
    ) -> HTMLResponse:
        _require_sched_session(request)
        _maybe_delay()
        if order_id in portal_state.non_schedulable_orders:
            reason = portal_state.non_schedulable_orders[order_id]
            return HTMLResponse(
                f'<html><body><div id="order_status_reason">{html.escape(reason)}</div></body></html>'
            )

        zone = portal_state.order_zone_overrides.get(order_id, "ZONE-ALPHA")
        tier = "ENTERPRISE" if order_id in portal_state.enterprise_orders else "STANDARD"
        return HTMLResponse(
            "<html><body>"
            f'<div id="order_header">Order {html.escape(order_id)} ({html.escape(order_category)})</div>'
            '<button type="button" data-action="open-scheduler">Schedule Slot</button>'
            '<form id="scheduler_context_form">'
            f'<input type="hidden" name="zone_bucket" value="{html.escape(zone)}" />'
            f'<input type="hidden" name="location_code" value="LOC-{html.escape(zone)}" />'
            f'<input type="hidden" name="account_tier" value="{tier}" />'
            "</form></body></html>"
        )

    @app.post("/scheduling/api/capacity.php")
    async def scheduling_capacity(request: Request) -> JSONResponse:
        _require_sched_session(request)
        _maybe_delay()
        form = await request.form()
        zone_bucket = str(form.get("zone_bucket") or "ZONE-ALPHA")
        location_code = str(form.get("location_code") or f"LOC-{zone_bucket}")
        start_str = str(form.get("start_date") or portal_state.reference_date.isoformat())
        end_str = str(
            form.get("end_date")
            or (portal_state.reference_date + timedelta(days=7)).isoformat()
        )
        start_dt = date.fromisoformat(start_str)
        end_dt = date.fromisoformat(end_str)

        slots: list[dict[str, Any]] = []
        cursor = start_dt
        while cursor <= end_dt:
            day_str = cursor.isoformat()
            for window in ("08-12", "13-18"):
                avail = portal_state.zone_capacities.get((zone_bucket, day_str, window), 0)
                if avail > 0:
                    slots.append(
                        {
                            "date": day_str,
                            "window": window,
                            "available": avail,
                            "zone_bucket": zone_bucket,
                            "location_code": location_code,
                            "slot_token": f"SLOT-{zone_bucket}-{day_str}-{window}",
                        }
                    )
            cursor += timedelta(days=1)
        return JSONResponse({"zone_bucket": zone_bucket, "slots": slots})

    @app.post("/scheduling/api/book_slot.php")
    def scheduling_book_slot(
        request: Request,
        order_id: str = Form(...),
        slot_date: str = Form(...),
        time_window: str = Form(...),
        zone_bucket: str = Form(...),
    ) -> JSONResponse:
        _require_sched_session(request)
        _maybe_delay()
        key = (zone_bucket, slot_date, time_window)
        remaining = portal_state.zone_capacities.get(key, 0)
        if remaining <= 0:
            return JSONResponse({"confirmed": False, "message": "Selected slot capacity exhausted"})

        portal_state.zone_capacities[key] = remaining - 1
        booking_id = f"BK-{order_id}-{slot_date.replace('-', '')}"
        portal_state.booked_orders[order_id] = {
            "booking_id": booking_id,
            "slot_date": slot_date,
            "time_window": time_window,
            "zone_bucket": zone_bucket,
        }
        return JSONResponse({"confirmed": True, "booking_id": booking_id, "remaining": remaining - 1})

    # ------------------------------------------------------------------
    # PORTAL 2: Field Dispatch Portal (/dispatch/*)
    # ------------------------------------------------------------------
    @app.post("/dispatch/auth/bootstrap")
    async def dispatch_bootstrap(request: Request) -> JSONResponse:
        body = await request.json()
        if (
            body.get("username") != portal_state.username
            or body.get("password") != portal_state.password
        ):
            raise HTTPException(status_code=401, detail="Invalid dispatch credentials")

        sid = secrets.token_urlsafe(18)
        csrf = secrets.token_urlsafe(18)
        portal_state.dispatch_sessions[sid] = {
            "csrf": csrf,
            "operator_id": str(body.get("username")),
        }
        resp = JSONResponse({"csrf_token": csrf, "operator_id": body.get("username")})
        resp.set_cookie("dispatch_sid", sid, httponly=True)
        return resp

    def _require_dispatch_session(
        request: Request,
        x_csrf_token: str | None = Header(default=None),
    ) -> dict[str, str]:
        sid = request.cookies.get("dispatch_sid", "")
        sess = portal_state.dispatch_sessions.get(sid)
        if sess is None:
            raise HTTPException(status_code=401, detail={"error": "SESSION_EXPIRED"})
        if not x_csrf_token or x_csrf_token != sess["csrf"]:
            raise HTTPException(status_code=403, detail={"error": "INVALID_CSRF"})
        return sess

    @app.get("/dispatch/api/session")
    def dispatch_session_probe(
        request: Request,
        x_csrf_token: str | None = Header(default=None),
    ) -> JSONResponse:
        sess = _require_dispatch_session(request, x_csrf_token)
        return JSONResponse({"active": True, "operator_id": sess["operator_id"]})

    @app.get("/dispatch/api/exports/stream")
    def dispatch_export_stream(
        request: Request,
        zone: str = "ALL",
        x_csrf_token: str | None = Header(default=None),
    ) -> StreamingResponse:
        _require_dispatch_session(request, x_csrf_token)

        async def _iter_csv() -> AsyncIterator[bytes]:
            buf = io.StringIO()
            writer = csv.writer(buf)
            writer.writerow(["activity_id", "order_id", "zone", "status", "customer"])
            yield buf.getvalue().encode("utf-8")
            buf.seek(0)
            buf.truncate(0)
            for item in portal_state.dispatch_activities.values():
                if zone != "ALL" and item["zone"] != zone:
                    continue
                writer.writerow(
                    [
                        item["activity_id"],
                        item["order_id"],
                        item["zone"],
                        item["status"],
                        item["customer"],
                    ]
                )
                yield buf.getvalue().encode("utf-8")
                buf.seek(0)
                buf.truncate(0)

        return StreamingResponse(
            _iter_csv(),
            media_type="text/csv",
            headers={"Content-Disposition": 'attachment; filename="dispatch_export.csv"'},
        )

    @app.get("/dispatch/api/activities/search")
    def dispatch_search_activity(
        request: Request,
        order_id: str,
        x_csrf_token: str | None = Header(default=None),
    ) -> JSONResponse:
        _require_dispatch_session(request, x_csrf_token)
        return JSONResponse({"activity": portal_state.dispatch_activities.get(order_id)})

    @app.post("/dispatch/api/activities/{activity_id}/confirm")
    async def dispatch_confirm_activity(
        activity_id: str,
        request: Request,
        x_csrf_token: str | None = Header(default=None),
    ) -> JSONResponse:
        sess = _require_dispatch_session(request, x_csrf_token)
        payload = await request.json()
        if payload.get("csrf_token") != sess["csrf"]:
            return JSONResponse({"updated": False, "error": "INVALID_CSRF"}, status_code=403)

        target = next(
            (
                act
                for act in portal_state.dispatch_activities.values()
                if act["activity_id"] == activity_id
            ),
            None,
        )
        if target is None:
            return JSONResponse({"updated": False, "message": "Activity not found"}, status_code=404)

        target["confirmation_code"] = str(payload.get("confirmation_code") or "")
        target["confirmation_label"] = str(payload.get("confirmation_label") or "")
        target["contact_name"] = str(payload.get("contact_name") or "")
        target["agent_id"] = str(payload.get("agent_id") or "")
        target["notes"] = str(payload.get("notes") or "")
        target["status"] = "confirmed"
        return JSONResponse({"updated": True, "activity_id": activity_id})

    # ------------------------------------------------------------------
    # PORTAL 3: Legacy WebForms Dialer Portal (/dialer/*)
    # ------------------------------------------------------------------
    def _require_dialer_session(request: Request) -> str:
        sid = request.cookies.get("dialer_sid", "")
        if sid not in portal_state.dialer_sessions:
            raise HTTPException(status_code=401, detail="Dialer session required")
        return sid

    @app.get("/dialer/Login.aspx", response_class=HTMLResponse)
    def dialer_login_get() -> HTMLResponse:
        vs, ev = _issue_viewstate("Login.aspx")
        body = (
            '<input type="text" name="txtUser" value="" />'
            '<input type="password" name="txtPassword" value="" />'
        )
        return HTMLResponse(
            _render_webform_page(
                action="/dialer/Login.aspx",
                viewstate=vs,
                event_validation=ev,
                body_html=body,
            )
        )

    @app.post("/dialer/Login.aspx", response_class=HTMLResponse)
    def dialer_login_post(
        viewstate: Annotated[str, Form(alias="__VIEWSTATE")],
        event_validation: Annotated[str, Form(alias="__EVENTVALIDATION")],
        txtUser: Annotated[str, Form()] = "",
        txtPassword: Annotated[str, Form()] = "",
    ) -> Response:
        _validate_viewstate("Login.aspx", viewstate, event_validation)
        if txtUser != portal_state.username or txtPassword != portal_state.password:
            raise HTTPException(status_code=401, detail="Invalid dialer credentials")
        sid = secrets.token_urlsafe(16)
        portal_state.dialer_sessions.add(sid)
        resp = RedirectResponse(url="/dialer/Campaigns.aspx", status_code=303)
        resp.set_cookie("dialer_sid", sid, httponly=True)
        return resp

    def _render_campaigns_page(*, page: int, selected_code: str = "") -> str:
        vs, ev = _issue_viewstate("Campaigns.aspx")
        page_size = 2
        total_pages = max(1, (len(portal_state.dialer_campaigns) + page_size - 1) // page_size)
        clamped_page = max(1, min(page, total_pages))
        start = (clamped_page - 1) * page_size
        slice_rows = portal_state.dialer_campaigns[start : start + page_size]

        rows_html = []
        for idx, camp in enumerate(slice_rows):
            level = f"0_{start + idx}"
            rows_html.append(
                f'<tr id="gridCampaignsr_{idx}" level="{level}">'
                f"<td>{html.escape(camp['code'])}</td>"
                f"<td>{html.escape(camp['description'])}</td>"
                f"<td>{html.escape(camp['status'])}</td>"
                "</tr>"
            )

        pager_parts = []
        for p in range(1, total_pages + 1):
            if p == clamped_page:
                pager_parts.append(str(p))
            else:
                pager_parts.append(
                    f"""<a href="javascript:pageGrid('gridCampaigns', {p})">{p}</a>"""
                )

        body = (
            '<input type="hidden" name="gridCampaigns_State" value="" />'
            f'<div id="selected_campaign_code">{html.escape(selected_code)}</div>'
            '<table id="gridCampaigns">'
            + "".join(rows_html)
            + f'<tr><td id="gridCampaigns_pager">{" ".join(pager_parts)}</td></tr>'
            "</table>"
        )
        return _render_webform_page(
            action="/dialer/Campaigns.aspx",
            viewstate=vs,
            event_validation=ev,
            body_html=body,
        )

    @app.get("/dialer/Campaigns.aspx", response_class=HTMLResponse)
    def dialer_campaigns_get(request: Request) -> HTMLResponse:
        _require_dialer_session(request)
        return HTMLResponse(_render_campaigns_page(page=1, selected_code=portal_state.selected_campaign_code))

    @app.post("/dialer/Campaigns.aspx", response_class=HTMLResponse)
    def dialer_campaigns_post(
        request: Request,
        viewstate: Annotated[str, Form(alias="__VIEWSTATE")],
        event_validation: Annotated[str, Form(alias="__EVENTVALIDATION")],
        gridCampaigns_State: Annotated[str, Form()] = "",
    ) -> HTMLResponse:
        _require_dialer_session(request)
        _validate_viewstate("Campaigns.aspx", viewstate, event_validation)
        decoded_state = unquote(gridCampaigns_State)
        page = 1
        page_match = _PAGE_CHANGED_RE.search(decoded_state)
        if page_match:
            page = int(page_match.group(1))

        sel_match = _SELECT_ROW_RE.search(decoded_state)
        if sel_match:
            level = sel_match.group(1)
            idx_str = level.split("_")[-1]
            if idx_str.isdigit():
                row_idx = int(idx_str)
                if 0 <= row_idx < len(portal_state.dialer_campaigns):
                    portal_state.selected_campaign_code = portal_state.dialer_campaigns[row_idx]["code"]

        return HTMLResponse(
            _render_campaigns_page(page=page, selected_code=portal_state.selected_campaign_code)
        )

    def _render_batches_page() -> str:
        vs, ev = _issue_viewstate("Batches.aspx")
        options = "".join(
            f'<option value="{html.escape(c["code"])}">{html.escape(c["description"])}</option>'
            for c in portal_state.dialer_campaigns
        )
        rows_html = "".join(
            f'<tr id="gridBatchesr_{i}" level="{i}">'
            f"<td>{html.escape(b['batch_id'])}</td>"
            f"<td>{html.escape(b['batch_name'])}</td>"
            f"<td>{html.escape(b['row_count'])}</td>"
            "</tr>"
            for i, b in enumerate(portal_state.dialer_batches)
        )
        body = (
            '<input type="text" name="txtBatchName" value="" />'
            f'<select name="ddlCampaign">{options}</select>'
            '<input type="hidden" name="gridBatches_State" value="" />'
            f'<table id="gridBatches">{rows_html}</table>'
        )
        return _render_webform_page(
            action="/dialer/Batches.aspx",
            viewstate=vs,
            event_validation=ev,
            body_html=body,
        )

    @app.get("/dialer/Batches.aspx", response_class=HTMLResponse)
    def dialer_batches_get(request: Request) -> HTMLResponse:
        _require_dialer_session(request)
        return HTMLResponse(_render_batches_page())

    @app.post("/dialer/Batches.aspx", response_class=HTMLResponse)
    async def dialer_batches_post(
        request: Request,
        viewstate: Annotated[str, Form(alias="__VIEWSTATE")],
        event_validation: Annotated[str, Form(alias="__EVENTVALIDATION")],
        txtBatchName: Annotated[str, Form()],
        ddlCampaign: Annotated[str, Form()],
        fileBatch: Annotated[UploadFile, File()],
    ) -> HTMLResponse:
        _require_dialer_session(request)
        _validate_viewstate("Batches.aspx", viewstate, event_validation)
        raw_bytes = await fileBatch.read()
        text = raw_bytes.decode("utf-8", errors="replace")
        rows = list(csv.DictReader(io.StringIO(text)))
        batch_id = f"BATCH-{len(portal_state.dialer_batches) + 1:03d}"
        portal_state.dialer_batches.append(
            {
                "batch_id": batch_id,
                "batch_name": txtBatchName,
                "campaign_code": ddlCampaign,
                "row_count": str(len(rows)),
            }
        )
        portal_state.dialer_uploaded_contacts.setdefault(ddlCampaign, []).extend(rows)
        return HTMLResponse(_render_batches_page())

    @app.get("/dialer/Reports.aspx", response_class=HTMLResponse)
    def dialer_reports_get(request: Request) -> HTMLResponse:
        _require_dialer_session(request)
        vs, ev = _issue_viewstate("Reports.aspx")
        options = "".join(
            f'<option value="{html.escape(c["code"])}">{html.escape(c["description"])}</option>'
            for c in portal_state.dialer_campaigns
        )
        body = f'<select name="ddlCampaignReport">{options}</select>'
        return HTMLResponse(
            _render_webform_page(
                action="/dialer/Reports.aspx",
                viewstate=vs,
                event_validation=ev,
                body_html=body,
            )
        )

    @app.post("/dialer/Reports.aspx")
    def dialer_reports_post(
        request: Request,
        viewstate: Annotated[str, Form(alias="__VIEWSTATE")],
        event_validation: Annotated[str, Form(alias="__EVENTVALIDATION")],
        ddlCampaignReport: Annotated[str, Form()],
    ) -> Response:
        _require_dialer_session(request)
        _validate_viewstate("Reports.aspx", viewstate, event_validation)
        contacts = portal_state.dialer_uploaded_contacts.get(ddlCampaignReport, [])

        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(
            [
                "order_id",
                "contact_name",
                "dialed_phone",
                "disposition_code",
                "agent_id",
                "call_timestamp",
            ]
        )
        disposition_cycle = ("1", "2", "3", "4", "1", "5")
        for idx, contact in enumerate(contacts):
            disp_code = disposition_cycle[idx % len(disposition_cycle)]
            writer.writerow(
                [
                    contact.get("ORDER_REF", f"ORD-{idx + 1}"),
                    contact.get("CUSTOMER_NAME", "Contact"),
                    contact.get("PHONE_1", ""),
                    disp_code,
                    f"agent_{(idx % 3) + 1:02d}",
                    "2026-12-10T10:15:00",
                ]
            )
        return Response(
            content=buf.getvalue().encode("utf-8"),
            media_type="text/csv",
            headers={"Content-Disposition": f'attachment; filename="{ddlCampaignReport}_report.csv"'},
        )

    return app
