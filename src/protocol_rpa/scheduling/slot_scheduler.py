"""Pure-HTTP service slot scheduler with negative-capacity memoization."""

from __future__ import annotations

import logging
import re
from datetime import date, datetime, timedelta
from typing import Any

import requests
from bs4 import BeautifulSoup

from protocol_rpa.auth.two_factor_auth import TwoFactorSessionManager
from protocol_rpa.config import EngineConfig
from protocol_rpa.http_client import (
    DEFAULT_AJAX_ACCEPT_HEADER,
    DEFAULT_DOC_ACCEPT_HEADER,
    BatchStopController,
    PooledHttpSession,
    PortalDownError,
    SessionExpiredError,
    build_session_headers,
    detect_portal_error_body,
    flatten_nested_params,
    parse_json_tolerant,
)
from protocol_rpa.scheduling.calendar_policy import (
    DEFAULT_CALENDAR_POLICY,
    MondayShiftCalendarPolicy,
    evaluate_slot_policy,
)
from protocol_rpa.scheduling.history_store import HistoryStore
from protocol_rpa.scheduling.models import (
    ExecutionPath,
    OrderInput,
    OrderResult,
    SlotInfo,
    strip_accents_upper,
)

logger = logging.getLogger(__name__)


class SlotScheduler:
    """Pure-HTTP scheduling engine replacing browser UI interaction with stateful API calls."""

    def __init__(
        self,
        config: EngineConfig,
        *,
        session: requests.Session | None = None,
        authenticator: TwoFactorSessionManager | None = None,
        history_store: HistoryStore | None = None,
        no_capacity_cache: dict[tuple[str, str, str, str], str] | None = None,
        enable_negative_cache: bool = True,
        today_override: date | None = None,
        stop_controller: BatchStopController | None = None,
        calendar_policy: MondayShiftCalendarPolicy = DEFAULT_CALENDAR_POLICY,
    ) -> None:
        self.config = config
        self.base_url = config.portals.scheduling_base_url.rstrip("/")
        self.session: requests.Session = session or PooledHttpSession(
            config.http,
            base_url=self.base_url,
            default_referer=f"{self.base_url}/index.php",
        )
        self.stop_controller = stop_controller
        self.authenticator = authenticator or TwoFactorSessionManager(
            self.session,
            self.base_url,
            config.auth,
            config.http,
            stop_controller=stop_controller,
        )
        self.history_store = history_store
        self.enable_negative_cache = enable_negative_cache
        self.no_capacity_cache: dict[tuple[str, str, str, str], str] = (
            no_capacity_cache if no_capacity_cache is not None else {}
        )
        self.today_override = today_override
        self.calendar_policy = calendar_policy
        self._current_referer = f"{self.base_url}/index.php"
        self._request_counter = 0

    def _url(self, endpoint: str) -> str:
        return f"{self.base_url}/{endpoint.lstrip('/')}"

    def _request(
        self,
        method: str,
        endpoint: str,
        *,
        data: Any = None,
        params: Any = None,
        is_ajax: bool = False,
    ) -> requests.Response:
        if self.stop_controller is not None:
            self.stop_controller.raise_if_stopped()

        url = self._url(endpoint)
        method_upper = method.upper()
        headers = build_session_headers(
            user_agent=self.config.http.user_agent,
            accept_language=self.config.http.accept_language,
            accept=DEFAULT_AJAX_ACCEPT_HEADER if is_ajax else DEFAULT_DOC_ACCEPT_HEADER,
            origin=self.base_url if method_upper in {"POST", "PUT", "PATCH", "DELETE"} else None,
            referer=self._current_referer,
            x_requested_with="XMLHttpRequest" if is_ajax else None,
        )
        self._request_counter += 1
        resp = self.session.request(
            method=method_upper,
            url=url,
            data=data,
            params=params,
            headers=headers,
            timeout=self.config.http.timeout_seconds,
            verify=self.config.http.verify_ssl,
            allow_redirects=True,
        )
        if resp.status_code >= 500:
            raise PortalDownError(f"Portal returned HTTP {resp.status_code} on {endpoint}")
        if resp.status_code in {401, 403} or self._looks_like_login_redirect(resp):
            raise SessionExpiredError(f"Session expired on {endpoint}")
        error_banner = detect_portal_error_body(resp.text)
        if error_banner:
            raise PortalDownError(f"{error_banner} on {endpoint}")
        return resp

    @staticmethod
    def _looks_like_login_redirect(resp: requests.Response) -> bool:
        final_url = str(resp.url or "").lower()
        if "login.php" in final_url or "verify_otp.php" in final_url:
            return True
        return 'id="login_form"' in resp.text

    def _is_cache_excluded(self, key: tuple[str, str, str, str] | None) -> bool:
        if key is None:
            return True
        city_token = strip_accents_upper(key[1])
        return city_token in self.config.scheduling.multi_partner_excluded_cities

    def process_batch(self, orders: list[OrderInput]) -> list[OrderResult]:
        """Processes a sequence of work orders, updating negative cache and history ledger."""
        self.authenticator.ensure_authenticated()
        results: list[OrderResult] = []
        for order in orders:
            if self.stop_controller is not None:
                self.stop_controller.raise_if_stopped()
            result = self.process_order(order)
            results.append(result)
            if self.history_store is not None and result.execution_path is ExecutionPath.SCHEDULED:
                self.history_store.record_booking(result)

        if self.history_store is not None:
            self.history_store.save()
        return results

    def process_order(self, order: OrderInput) -> OrderResult:
        """Executes the scheduling state machine for a single order with 1 session-refresh retry."""
        start_requests = self._request_counter
        if self.history_store is not None and self.history_store.is_order_booked(order.order_id):
            return OrderResult(
                order_id=order.order_id,
                order_label=order.order_label,
                execution_path=ExecutionPath.ALREADY_BOOKED,
                reason="Order already present in idempotent TTL ledger",
                http_requests_made=0,
                metadata=order.metadata,
            )

        cap_key = order.capacity_key
        if (
            self.enable_negative_cache
            and cap_key is not None
            and not self._is_cache_excluded(cap_key)
            and cap_key in self.no_capacity_cache
        ):
            return OrderResult(
                order_id=order.order_id,
                order_label=order.order_label,
                execution_path=ExecutionPath.NO_CAPACITY,
                reason=f"Negative-capacity memoization hit: {self.no_capacity_cache[cap_key]}",
                cache_hit=True,
                http_requests_made=0,
                metadata=order.metadata,
            )

        for attempt in range(2):
            try:
                return self._execute_order_flow(order, start_requests=start_requests)
            except SessionExpiredError:
                if attempt == 0:
                    logger.info("session_refresh order_id=%s", order.order_id)
                    self.authenticator.refresh_on_expiry()
                    continue
                return OrderResult(
                    order_id=order.order_id,
                    order_label=order.order_label,
                    execution_path=ExecutionPath.ERROR,
                    reason="Session could not be recovered after refresh",
                    http_requests_made=self._request_counter - start_requests,
                    metadata=order.metadata,
                )
            except PortalDownError as exc:
                return OrderResult(
                    order_id=order.order_id,
                    order_label=order.order_label,
                    execution_path=ExecutionPath.PORTAL_UNAVAILABLE,
                    reason=str(exc),
                    http_requests_made=self._request_counter - start_requests,
                    metadata=order.metadata,
                )

        return OrderResult(
            order_id=order.order_id,
            order_label=order.order_label,
            execution_path=ExecutionPath.ERROR,
            reason="Unexpected scheduling retry exhaustion",
            http_requests_made=self._request_counter - start_requests,
            metadata=order.metadata,
        )

    def _execute_order_flow(self, order: OrderInput, *, start_requests: int) -> OrderResult:
        today = self.today_override or date.today()
        lookup_resp = self._request(
            "POST",
            "order_lookup.php",
            data={
                "order_id": order.order_id,
                "order_category": order.order_type.portal_code,
            },
        )
        self._current_referer = lookup_resp.url
        soup = BeautifulSoup(lookup_resp.text, "lxml")

        schedule_btn = soup.find(attrs={"data-action": "open-scheduler"})
        if schedule_btn is None:
            status_node = soup.find(id="order_status_reason")
            reason = (
                status_node.get_text(" ", strip=True)
                if status_node is not None
                else "Scheduling action unavailable for current order state"
            )
            return OrderResult(
                order_id=order.order_id,
                order_label=order.order_label,
                execution_path=ExecutionPath.NON_SCHEDULABLE,
                reason=reason,
                http_requests_made=self._request_counter - start_requests,
                metadata=order.metadata,
            )

        context_form = soup.find("form", id="scheduler_context_form")
        context_fields = self._extract_hidden_fields(context_form)
        is_enterprise = context_fields.get("account_tier", "").upper() == "ENTERPRISE"
        zone_bucket = context_fields.get("zone_bucket") or order.metadata.get("city", "ZONE-A")
        location_code = context_fields.get("location_code") or "LOC-01"

        week_end = today + timedelta(days=7 * order.max_calendar_weeks)
        cap_payload = {
            "order_id": order.order_id,
            "order_category": order.order_type.portal_code,
            "zone_bucket": zone_bucket,
            "location_code": location_code,
            "start_date": today.isoformat(),
            "end_date": week_end.isoformat(),
            "fields": context_fields,
        }
        cap_resp = self._request(
            "POST",
            "api/capacity.php",
            data=flatten_nested_params(cap_payload),
            is_ajax=True,
        )
        cap_data = parse_json_tolerant(cap_resp.text)
        candidate_slots = self._parse_slots(cap_data, zone_bucket=zone_bucket, location_code=location_code)

        eligible_slot: SlotInfo | None = None
        rejection_reasons: list[str] = []
        for slot in candidate_slots:
            if slot.available_units <= 0:
                continue
            allowed, reject_reason = evaluate_slot_policy(
                slot.slot_date,
                slot.time_window,
                today=today,
                is_enterprise_account=is_enterprise,
                is_satellite=order.is_satellite,
                missing_profile_data=order.missing_profile_data,
                same_day_mode=self.config.scheduling.same_day_mode,
                calendar_policy=self.calendar_policy,
            )
            if allowed:
                eligible_slot = slot
                break
            rejection_reasons.append(f"{slot.slot_date.isoformat()} {slot.time_window}: {reject_reason}")

        if eligible_slot is None:
            reason_summary = (
                "No available capacity in eligible policy windows"
                if not rejection_reasons
                else f"No eligible slots ({rejection_reasons[0]})"
            )
            cap_key = order.capacity_key
            if (
                self.enable_negative_cache
                and cap_key is not None
                and not self._is_cache_excluded(cap_key)
                and not rejection_reasons
            ):
                self.no_capacity_cache[cap_key] = reason_summary

            return OrderResult(
                order_id=order.order_id,
                order_label=order.order_label,
                execution_path=ExecutionPath.NO_CAPACITY,
                reason=reason_summary,
                http_requests_made=self._request_counter - start_requests,
                metadata=order.metadata,
            )

        book_resp = self._request(
            "POST",
            "api/book_slot.php",
            data={
                "order_id": order.order_id,
                "order_category": order.order_type.portal_code,
                "slot_date": eligible_slot.slot_date.isoformat(),
                "time_window": eligible_slot.time_window,
                "zone_bucket": eligible_slot.zone_bucket,
                "location_code": eligible_slot.location_code,
                "slot_token": eligible_slot.slot_token,
            },
            is_ajax=True,
        )
        book_payload = parse_json_tolerant(book_resp.text)
        if not bool(book_payload.get("confirmed")):
            detail = str(book_payload.get("message") or "Booking rejected by portal")
            return OrderResult(
                order_id=order.order_id,
                order_label=order.order_label,
                execution_path=ExecutionPath.NO_CAPACITY,
                reason=detail,
                http_requests_made=self._request_counter - start_requests,
                metadata=order.metadata,
            )

        confirmed_slot = SlotInfo(
            slot_date=eligible_slot.slot_date,
            time_window=eligible_slot.time_window,
            available_units=eligible_slot.available_units,
            zone_bucket=eligible_slot.zone_bucket,
            location_code=eligible_slot.location_code,
            slot_token=str(book_payload.get("booking_id") or eligible_slot.slot_token),
        )
        return OrderResult(
            order_id=order.order_id,
            order_label=order.order_label,
            execution_path=ExecutionPath.SCHEDULED,
            booked_slot=confirmed_slot,
            reason="Slot confirmed via HTTP protocol",
            http_requests_made=self._request_counter - start_requests,
            metadata=order.metadata,
        )

    @staticmethod
    def _extract_hidden_fields(form: Any) -> dict[str, str]:
        if form is None:
            return {}
        extracted: dict[str, str] = {}
        for inp in form.find_all("input"):
            name = str(inp.get("name") or "").strip()
            if name:
                extracted[name] = str(inp.get("value") or "").strip()
        return extracted

    @staticmethod
    def _parse_slots(
        payload: Any,
        *,
        zone_bucket: str,
        location_code: str,
    ) -> list[SlotInfo]:
        raw_slots = payload.get("slots", []) if isinstance(payload, dict) else []
        parsed: list[SlotInfo] = []
        for item in raw_slots:
            if not isinstance(item, dict):
                continue
            raw_date = str(item.get("date") or "").strip()
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw_date):
                continue
            slot_dt = datetime.strptime(raw_date, "%Y-%m-%d").date()
            parsed.append(
                SlotInfo(
                    slot_date=slot_dt,
                    time_window=str(item.get("window") or "").strip(),
                    available_units=int(item.get("available", 0)),
                    zone_bucket=str(item.get("zone_bucket") or zone_bucket),
                    location_code=str(item.get("location_code") or location_code),
                    slot_token=str(item.get("slot_token") or ""),
                )
            )
        parsed.sort(key=lambda s: (s.slot_date, s.time_window))
        return parsed
