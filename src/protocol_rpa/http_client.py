"""Pooled HTTP session transport, retry policies, and cooperative batch stopping."""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable, Mapping
from typing import Any

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from protocol_rpa.config import HttpSettings

DEFAULT_PROFILE_USER_AGENT = "ProtocolFirstRPA/0.1 (configurable-http-session)"
DEFAULT_DOC_ACCEPT_HEADER = (
    "text/html,application/xhtml+xml,application/xml;q=0.9,"
    "image/avif,image/webp,image/apng,*/*;q=0.8"
)
DEFAULT_AJAX_ACCEPT_HEADER = "application/json, text/javascript, */*; q=0.01"


class PortalError(RuntimeError):
    """Base exception for protocol-level portal errors."""


class PortalDownError(PortalError):
    """Raised when a target portal returns HTTP 5xx or an unrecoverable HTML gateway error."""


class SessionExpiredError(PortalError):
    """Raised when portal cookies or anti-CSRF tokens are rejected or expired."""


class StopRequested(BaseException):
    """Raised when a cooperative stop signal is triggered mid-batch."""


class BatchStopController:
    """Cooperative cancellation and interruptible wait controller for long-running batches."""

    def __init__(
        self,
        *,
        stop_checker: Callable[[], str | None] | None = None,
    ) -> None:
        self._stopped = False
        self._reason = ""
        self._stop_checker = stop_checker

    @property
    def stopped(self) -> bool:
        """Whether a stop signal has been observed."""
        return self._stopped

    @property
    def reason(self) -> str:
        """Human-readable reason for the stop request, if any."""
        return self._reason

    def request_stop(self, reason: str = "operator request") -> None:
        """Marks the batch controller as stopped."""
        self._stopped = True
        if not self._reason:
            self._reason = reason

    def check_stop(self) -> bool:
        """Evaluates external stop predicates and returns True if stopped."""
        if self._stopped:
            return True
        if self._stop_checker is not None:
            detected = self._stop_checker()
            if detected:
                self.request_stop(str(detected))
                return True
        return False

    def raise_if_stopped(self) -> None:
        """Raises ``StopRequested`` if a stop condition has been triggered."""
        if self.check_stop():
            raise StopRequested(self._reason or "batch interrupted")

    def wait(self, seconds: float, *, poll_interval: float = 0.1) -> None:
        """Sleeps up to ``seconds`` while polling ``check_stop()``."""
        if seconds <= 0:
            self.raise_if_stopped()
            return
        deadline = time.monotonic() + seconds
        while True:
            self.raise_if_stopped()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            time.sleep(min(poll_interval, remaining))


def build_session_headers(
    *,
    user_agent: str | None = None,
    accept_language: str = "en-US,en;q=0.9",
    accept: str | None = None,
    origin: str | None = None,
    referer: str | None = None,
    x_requested_with: str | None = None,
    extra_headers: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Constructs standard HTTP client headers for persistent portal sessions."""
    resolved_ua = (user_agent or "").strip()
    if not resolved_ua or "python-requests" in resolved_ua.lower():
        resolved_ua = DEFAULT_PROFILE_USER_AGENT

    headers: dict[str, str] = {
        "User-Agent": resolved_ua,
        "Accept": accept or DEFAULT_DOC_ACCEPT_HEADER,
        "Accept-Language": accept_language,
    }
    if origin:
        headers["Origin"] = origin.rstrip("/")
    if referer:
        headers["Referer"] = referer
    if x_requested_with:
        headers["X-Requested-With"] = x_requested_with
    if extra_headers:
        for key, value in extra_headers.items():
            headers[key] = value
    return headers


class PooledHttpSession(requests.Session):
    """``requests.Session`` configured with connection pooling, retries, and header hygiene."""

    def __init__(
        self,
        settings: HttpSettings | None = None,
        *,
        base_url: str | None = None,
        default_referer: str | None = None,
    ) -> None:
        super().__init__()
        cfg = settings or HttpSettings()
        self.default_timeout = cfg.timeout_seconds
        self.verify = cfg.verify_ssl

        retry_policy = Retry(
            total=cfg.max_retries,
            connect=cfg.max_retries,
            read=cfg.max_retries,
            status=cfg.max_retries,
            backoff_factor=cfg.backoff_factor,
            status_forcelist=(429, 500, 502, 503, 504),
            allowed_methods=frozenset({"GET", "HEAD", "OPTIONS", "POST"}),
            raise_on_status=False,
        )
        adapter = HTTPAdapter(
            pool_connections=cfg.pool_connections,
            pool_maxsize=cfg.pool_maxsize,
            max_retries=retry_policy,
        )
        self.mount("http://", adapter)
        self.mount("https://", adapter)

        self.headers.update(
            build_session_headers(
                user_agent=cfg.user_agent,
                accept_language=cfg.accept_language,
                origin=base_url.rstrip("/") if base_url else None,
                referer=default_referer,
            )
        )

    def prepare_request(self, request: requests.Request) -> requests.PreparedRequest:
        prepared = super().prepare_request(request)
        ua = str(prepared.headers.get("User-Agent") or "")
        if not ua or "python-requests" in ua.lower():
            prepared.headers["User-Agent"] = DEFAULT_PROFILE_USER_AGENT
        return prepared


def flatten_nested_params(payload: Any, prefix: str = "") -> list[tuple[str, str]]:
    """Serializes nested dicts/lists into jQuery-compatible form tuples."""
    pairs: list[tuple[str, str]] = []
    if isinstance(payload, Mapping):
        for key, value in payload.items():
            next_key = f"{prefix}[{key}]" if prefix else str(key)
            pairs.extend(flatten_nested_params(value, next_key))
    elif isinstance(payload, (list, tuple)):
        for idx, item in enumerate(payload):
            if isinstance(item, (Mapping, list, tuple)):
                next_key = f"{prefix}[{idx}]"
                pairs.extend(flatten_nested_params(item, next_key))
            else:
                next_key = f"{prefix}[]"
                pairs.append((next_key, "" if item is None else str(item)))
    else:
        pairs.append((prefix, "" if payload is None else str(payload)))
    return pairs


def parse_json_tolerant(raw_text: str) -> Any:
    """Parses JSON responses while tolerating UTF-8 BOM or trailing diagnostic HTML."""
    cleaned = (raw_text or "").lstrip("\ufeff").strip()
    if not cleaned:
        raise ValueError("Empty JSON response body")
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        match = re.search(r"([{\[].*[}\]])", cleaned, re.S)
        if not match:
            raise
        return json.loads(match.group(1))


def detect_portal_error_body(html_text: str) -> str | None:
    """Detects generic gateway/database error banners in portal HTML payloads."""
    lowered = (html_text or "").lower()
    markers = (
        ("service unavailable", "HTTP 503 service unavailable"),
        ("502 bad gateway", "HTTP 502 bad gateway"),
        ("504 gateway time-out", "HTTP 504 gateway timeout"),
        ("fatal error:", "Backend runtime error"),
        ("sqlstate[", "Backend database error"),
    )
    for needle, label in markers:
        if needle in lowered:
            return label
    return None
