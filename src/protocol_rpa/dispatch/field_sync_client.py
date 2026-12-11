"""Hybrid session bootstrap and pure-HTTP client for field dispatch synchronization."""

from __future__ import annotations

import csv
import json
import logging
import os
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import requests

from protocol_rpa.config import EngineConfig
from protocol_rpa.http_client import (
    DEFAULT_AJAX_ACCEPT_HEADER,
    PooledHttpSession,
    PortalError,
    SessionExpiredError,
    build_session_headers,
)

logger = logging.getLogger(__name__)

CONFIRMATION_STATUS_CODES: dict[str, str] = {
    "CONFIRMED": "1",
    "NO_ANSWER": "2",
    "EXPEDITED": "3",
    "RESCHEDULED": "4",
    "CANCELLED": "5",
    "INVALID_NUMBER": "6",
}

GENERIC_CONTACT_PLACEHOLDERS = frozenset(
    {
        "",
        "subscriber",
        "customer",
        "client",
        "owner",
        "n/a",
        "na",
        "none",
        "unknown",
        "-",
        ".",
    }
)


class ManualShutdownError(PortalError):
    """Raised when an interactive bootstrap browser session is closed manually."""


class SessionEvictedError(PortalError):
    """Raised when the remote dispatch portal explicitly terminates or locks a session."""


class DispatchSessionExpiredError(SessionEvictedError, SessionExpiredError):
    """Raised when dispatch session cookies or anti-CSRF tokens expire."""


@dataclass(frozen=True)
class DispatchSessionMetadata:
    """Serializable session bootstrap snapshot persisted for pure-HTTP operations."""

    csrf_token: str
    cookies: dict[str, str]
    operator_id: str
    captured_at: str = field(
        default_factory=lambda: datetime.now(UTC).isoformat(timespec="seconds")
    )

    def to_dict(self) -> dict[str, Any]:
        return {
            "csrf_token": self.csrf_token,
            "cookies": self.cookies,
            "operator_id": self.operator_id,
            "captured_at": self.captured_at,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> DispatchSessionMetadata:
        return cls(
            csrf_token=str(raw.get("csrf_token") or ""),
            cookies={str(k): str(v) for k, v in dict(raw.get("cookies") or {}).items()},
            operator_id=str(raw.get("operator_id") or ""),
            captured_at=str(raw.get("captured_at") or ""),
        )


@dataclass(frozen=True)
class ConfirmationRecord:
    """Single row input/output for field dispatch order confirmation."""

    order_id: str
    status_label: str
    contact_name: str
    agent_id: str
    notes: str


@dataclass(frozen=True)
class ConfirmationResult:
    """Structured per-order outcome emitted by ``FieldSyncClient``."""

    order_id: str
    activity_id: str
    activity_status: str
    outcome: str
    status_code: str
    detail: str


class FieldSyncClient:
    """Hybrid session-bootstrap and pure-HTTP client for the Field Dispatch Portal."""

    def __init__(
        self,
        config: EngineConfig,
        *,
        session: requests.Session | None = None,
        session_cache_path: Path | None = None,
        bootstrap_provider: Callable[[], DispatchSessionMetadata] | None = None,
    ) -> None:
        self.config = config
        self.base_url = config.portals.dispatch_base_url.rstrip("/")
        self.session: requests.Session = session or PooledHttpSession(
            config.http,
            base_url=self.base_url,
            default_referer=f"{self.base_url}/workspace",
        )
        self.session_cache_path = session_cache_path or (
            config.state_dir / "dispatch_session.json"
        )
        self._bootstrap_provider = bootstrap_provider
        self._csrf_token: str = ""
        self._operator_id: str = config.auth.username

    def bootstrap_session(self, *, force: bool = False) -> DispatchSessionMetadata:
        """Loads persisted session state or runs the hybrid HTTP/browser bootstrap flow."""
        if not force and self.session_cache_path.exists():
            try:
                cached = DispatchSessionMetadata.from_dict(
                    json.loads(self.session_cache_path.read_text(encoding="utf-8"))
                )
                if cached.csrf_token and cached.cookies:
                    self._apply_metadata(cached)
                    if self._probe_session():
                        return cached
            except Exception as exc:
                logger.debug("Cached dispatch session invalid (%s); refreshing", exc)

        metadata = (
            self._bootstrap_provider()
            if self._bootstrap_provider is not None
            else self._http_bootstrap()
        )
        self._apply_metadata(metadata)
        self._persist_metadata(metadata)
        return metadata

    def _http_bootstrap(self) -> DispatchSessionMetadata:
        resp = self.session.post(
            f"{self.base_url}/auth/bootstrap",
            json={
                "username": self.config.auth.username,
                "password": self.config.auth.password,
            },
            headers=build_session_headers(
                user_agent=self.config.http.user_agent,
                origin=self.base_url,
                referer=f"{self.base_url}/login",
            ),
            timeout=self.config.http.timeout_seconds,
        )
        if resp.status_code in {401, 403}:
            raise SessionEvictedError("Dispatch portal rejected bootstrap credentials")
        resp.raise_for_status()
        payload = resp.json()
        csrf_token = str(payload.get("csrf_token") or "")
        if not csrf_token:
            raise SessionEvictedError("Dispatch bootstrap response omitted csrf_token")
        cookies = self.session.cookies.get_dict()
        return DispatchSessionMetadata(
            csrf_token=csrf_token,
            cookies=cookies,
            operator_id=str(payload.get("operator_id") or self.config.auth.username),
        )

    def _apply_metadata(self, metadata: DispatchSessionMetadata) -> None:
        self._csrf_token = metadata.csrf_token
        self._operator_id = metadata.operator_id
        for cookie_name, cookie_val in metadata.cookies.items():
            self.session.cookies.set(cookie_name, cookie_val)

    def _persist_metadata(self, metadata: DispatchSessionMetadata) -> None:
        self.session_cache_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self.session_cache_path.with_name(f"{self.session_cache_path.name}.tmp")
        tmp_path.write_text(
            json.dumps(metadata.to_dict(), indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
        os.replace(tmp_path, self.session_cache_path)

    def _probe_session(self) -> bool:
        try:
            resp = self.session.get(
                f"{self.base_url}/api/session",
                headers=self._api_headers(),
                timeout=self.config.http.timeout_seconds,
            )
            return resp.status_code == 200 and bool(resp.json().get("active"))
        except Exception:
            return False

    def _api_headers(self) -> dict[str, str]:
        extra = {"X-CSRF-Token": self._csrf_token} if self._csrf_token else None
        return build_session_headers(
            user_agent=self.config.http.user_agent,
            accept=DEFAULT_AJAX_ACCEPT_HEADER,
            origin=self.base_url,
            referer=f"{self.base_url}/workspace",
            x_requested_with="XMLHttpRequest",
            extra_headers=extra,
        )

    def _request_with_reauth(
        self,
        method: str,
        path: str,
        **kwargs: Any,
    ) -> requests.Response:
        if not self._csrf_token:
            self.bootstrap_session()

        url = f"{self.base_url}/{path.lstrip('/')}"
        for attempt in range(2):
            resp = self.session.request(
                method=method.upper(),
                url=url,
                headers=self._api_headers(),
                timeout=self.config.http.timeout_seconds,
                **kwargs,
            )
            if resp.status_code in {401, 403, 419} or self._has_session_error(resp):
                if attempt == 0:
                    logger.info("dispatch_session_refresh path=%s", path)
                    self.bootstrap_session(force=True)
                    continue
                raise DispatchSessionExpiredError(
                    f"Dispatch session/CSRF rejected on {path} (status={resp.status_code})"
                )
            resp.raise_for_status()
            return resp
        raise DispatchSessionExpiredError("Dispatch request exhausted authentication retries")

    @staticmethod
    def _has_session_error(resp: requests.Response) -> bool:
        try:
            body = resp.json()
        except Exception:
            return False
        if not isinstance(body, dict):
            return False
        err = str(body.get("error") or "").upper()
        return err in {"SESSION_EXPIRED", "SESSION_DESTROYED", "INVALID_CSRF", "CSRF_ERROR"}

    def stream_dispatch_export(
        self,
        *,
        zone_code: str,
        output_path: Path,
        chunk_size: int = 8192,
    ) -> Path:
        """Streams a field dispatch report export directly to disk atomically."""
        if not self._csrf_token:
            self.bootstrap_session()

        url = f"{self.base_url}/api/exports/stream"
        output_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = output_path.with_name(f"{output_path.name}.part")

        for attempt in range(2):
            with self.session.get(
                url,
                params={"zone": zone_code},
                headers=self._api_headers(),
                stream=True,
                timeout=self.config.http.timeout_seconds,
            ) as resp:
                if resp.status_code in {401, 403, 419}:
                    if attempt == 0:
                        self.bootstrap_session(force=True)
                        continue
                    raise DispatchSessionExpiredError("Export stream rejected due to expired session")
                resp.raise_for_status()
                with open(tmp_path, mode="wb") as handle:
                    for chunk in resp.iter_content(chunk_size=chunk_size):
                        if chunk:
                            handle.write(chunk)
                    handle.flush()
                    os.fsync(handle.fileno())
            os.replace(tmp_path, output_path)
            return output_path

        raise DispatchSessionExpiredError("Export stream failed after session refresh")

    def confirm_order(
        self,
        record: ConfirmationRecord,
        *,
        dry_run: bool = False,
    ) -> ConfirmationResult:
        """Looks up an activity and atomically applies the confirmation status via HTTP."""
        status_token = record.status_label.strip().upper().replace(" ", "_")
        status_code = CONFIRMATION_STATUS_CODES.get(status_token)
        if status_code is None:
            return ConfirmationResult(
                order_id=record.order_id,
                activity_id="",
                activity_status="",
                outcome="ERROR",
                status_code="",
                detail=f"Unsupported confirmation status: {record.status_label}",
            )

        lookup_resp = self._request_with_reauth(
            "GET",
            "api/activities/search",
            params={"order_id": record.order_id},
        )
        lookup_data = lookup_resp.json()
        activity = lookup_data.get("activity")
        if not isinstance(activity, dict):
            return ConfirmationResult(
                order_id=record.order_id,
                activity_id="",
                activity_status="",
                outcome="SKIPPED",
                status_code=status_code,
                detail="Order not found in active field dispatch queue",
            )

        activity_id = str(activity.get("activity_id") or "")
        activity_status = str(activity.get("status") or "")
        if activity_status.lower() in {"cancelled", "completed"}:
            return ConfirmationResult(
                order_id=record.order_id,
                activity_id=activity_id,
                activity_status=activity_status,
                outcome="SKIPPED",
                status_code=status_code,
                detail=f"Terminal activity status '{activity_status}' requires no update",
            )

        normalized_contact = self._sanitize_contact_name(record.contact_name)
        if dry_run:
            return ConfirmationResult(
                order_id=record.order_id,
                activity_id=activity_id,
                activity_status=activity_status,
                outcome="DRY_RUN",
                status_code=status_code,
                detail=f"Validated dry-run payload for contact={normalized_contact or 'N/A'}",
            )

        update_resp = self._request_with_reauth(
            "POST",
            f"api/activities/{activity_id}/confirm",
            json={
                "csrf_token": self._csrf_token,
                "order_id": record.order_id,
                "confirmation_code": status_code,
                "confirmation_label": status_token,
                "contact_name": normalized_contact,
                "agent_id": record.agent_id.strip() or self._operator_id,
                "notes": record.notes.strip(),
            },
        )
        update_payload = update_resp.json()
        if not bool(update_payload.get("updated")):
            return ConfirmationResult(
                order_id=record.order_id,
                activity_id=activity_id,
                activity_status=activity_status,
                outcome="ERROR",
                status_code=status_code,
                detail=str(update_payload.get("message") or "Portal rejected update"),
            )

        return ConfirmationResult(
            order_id=record.order_id,
            activity_id=activity_id,
            activity_status=activity_status,
            outcome="CONFIRMED",
            status_code=status_code,
            detail="Confirmed atomically via pure HTTP",
        )

    def confirm_batch_csv(
        self,
        input_csv_path: Path,
        audit_csv_path: Path,
        *,
        dry_run: bool = False,
    ) -> list[ConfirmationResult]:
        """Processes a CSV confirmation batch and writes an atomic per-row audit CSV."""
        self.bootstrap_session()
        results: list[ConfirmationResult] = []
        with open(input_csv_path, encoding="utf-8", newline="") as handle:
            reader = csv.DictReader(handle)
            for row in reader:
                record = ConfirmationRecord(
                    order_id=str(row.get("order_id") or "").strip(),
                    status_label=str(row.get("confirmation_status") or "").strip(),
                    contact_name=str(row.get("contact_name") or "").strip(),
                    agent_id=str(row.get("agent_id") or "").strip(),
                    notes=str(row.get("notes") or "").strip(),
                )
                results.append(self.confirm_order(record, dry_run=dry_run))

        self._write_confirmation_audit(audit_csv_path, results)
        return results

    @staticmethod
    def _sanitize_contact_name(raw_name: str) -> str:
        cleaned = " ".join((raw_name or "").strip().split())
        if cleaned.lower() in GENERIC_CONTACT_PLACEHOLDERS:
            return ""
        return cleaned

    @staticmethod
    def _write_confirmation_audit(
        audit_csv_path: Path,
        results: list[ConfirmationResult],
    ) -> None:
        audit_csv_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = audit_csv_path.with_name(f"{audit_csv_path.name}.tmp")
        fieldnames = [
            "order_id",
            "activity_id",
            "activity_status",
            "outcome",
            "status_code",
            "detail",
        ]
        with open(tmp_path, mode="w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=fieldnames)
            writer.writeheader()
            for res in results:
                writer.writerow(
                    {
                        "order_id": res.order_id,
                        "activity_id": res.activity_id,
                        "activity_status": res.activity_status,
                        "outcome": res.outcome,
                        "status_code": res.status_code,
                        "detail": res.detail,
                    }
                )
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, audit_csv_path)
