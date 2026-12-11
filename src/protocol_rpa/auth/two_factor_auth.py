"""Pluggable two-factor authentication and session lifecycle manager."""

from __future__ import annotations

import contextlib
import email
import imaplib
import logging
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol

import requests
from bs4 import BeautifulSoup, Tag

from protocol_rpa.config import AuthSettings, HttpSettings
from protocol_rpa.http_client import (
    BatchStopController,
    PortalError,
    SessionExpiredError,
    build_session_headers,
)

logger = logging.getLogger(__name__)

_OTP_PATTERN = re.compile(r"\b(\d{6})\b")


class AuthenticationError(PortalError):
    """Raised when portal credentials or two-factor verification fail."""


class OtpProvider(Protocol):
    """Protocol for pluggable one-time password retrieval backends."""

    def fetch_otp(self, *, channel: str, username: str) -> str:
        """Retrieves a 6-digit OTP code for the requested user and channel."""


@dataclass
class RestOtpProvider:
    """Fetches OTP tokens from an HTTP REST endpoint (e.g., local mock portal or inbox API)."""

    session: requests.Session
    endpoint: str
    timeout_seconds: float = 10.0

    def fetch_otp(self, *, channel: str, username: str) -> str:
        resp = self.session.get(
            self.endpoint,
            params={"channel": channel, "username": username},
            timeout=self.timeout_seconds,
        )
        resp.raise_for_status()
        payload = resp.json()
        code = str(payload.get("otp") or payload.get("code") or "").strip()
        if not code:
            raise AuthenticationError("OTP endpoint returned an empty code")
        return code


@dataclass
class ImapOtpProvider:
    """Polls an IMAPS mailbox directly via UID cursor to extract 6-digit 2FA tokens."""

    host: str
    port: int
    username: str
    password: str
    mailbox: str = "INBOX"
    subject_filter: str = "verification code"
    poll_timeout_seconds: float = 20.0
    poll_interval_seconds: float = 0.5

    def fetch_otp(self, *, channel: str, username: str) -> str:
        deadline = time.monotonic() + self.poll_timeout_seconds
        last_uid = 0
        while time.monotonic() <= deadline:
            code, last_uid = self._poll_once(last_uid=last_uid)
            if code:
                return code
            time.sleep(self.poll_interval_seconds)
        raise AuthenticationError(
            f"Timed out waiting for IMAPS OTP on {self.host}:{self.port} for {username}"
        )

    def _poll_once(self, *, last_uid: int) -> tuple[str | None, int]:
        client = imaplib.IMAP4_SSL(self.host, self.port)
        try:
            client.login(self.username, self.password)
            client.select(self.mailbox, readonly=True)
            status, data = client.uid("search", "ALL")
            if status != "OK" or not data or not data[0]:
                return None, last_uid

            uids = sorted(int(token) for token in data[0].split() if token.isdigit())
            newest_uid = max(uids) if uids else last_uid
            for uid in reversed(uids):
                if uid <= last_uid:
                    break
                fetch_status, msg_data = client.uid("fetch", str(uid), "(RFC822)")
                if fetch_status != "OK" or not msg_data:
                    continue
                raw_bytes = self._extract_raw_bytes(msg_data)
                if not raw_bytes:
                    continue
                msg = email.message_from_bytes(raw_bytes)
                subject = str(msg.get("Subject") or "").lower()
                if self.subject_filter.lower() not in subject:
                    continue
                body = self._extract_text_body(msg)
                match = _OTP_PATTERN.search(body)
                if match:
                    return match.group(1), newest_uid
            return None, newest_uid
        finally:
            with contextlib.suppress(Exception):
                client.logout()

    @staticmethod
    def _extract_raw_bytes(msg_data: list[object]) -> bytes:
        for part in msg_data:
            if isinstance(part, tuple) and len(part) >= 2 and isinstance(part[1], (bytes, bytearray)):
                return bytes(part[1])
        return b""

    @staticmethod
    def _extract_text_body(msg: email.message.Message) -> str:
        if msg.is_multipart():
            chunks: list[str] = []
            for part in msg.walk():
                if part.get_content_type() in {"text/plain", "text/html"}:
                    payload = part.get_payload(decode=True)
                    if isinstance(payload, bytes):
                        chunks.append(payload.decode("utf-8", errors="replace"))
            return "\n".join(chunks)
        payload = msg.get_payload(decode=True)
        if isinstance(payload, bytes):
            return payload.decode("utf-8", errors="replace")
        return str(msg.get_payload() or "")


@dataclass
class CallbackOtpProvider:
    """Adapts a callable ``(channel, username) -> otp_code`` into an ``OtpProvider``."""

    callback: Callable[[str, str], str]

    def fetch_otp(self, *, channel: str, username: str) -> str:
        code = str(self.callback(channel, username) or "").strip()
        if not code:
            raise AuthenticationError("OTP callback returned an empty code")
        return code


class TwoFactorSessionManager:
    """Manages login, two-factor challenge verification, and transparent session refresh."""

    def __init__(
        self,
        session: requests.Session,
        base_url: str,
        auth_settings: AuthSettings,
        http_settings: HttpSettings | None = None,
        *,
        otp_provider: OtpProvider | None = None,
        stop_controller: BatchStopController | None = None,
    ) -> None:
        self.session = session
        self.base_url = base_url.rstrip("/")
        self.auth_settings = auth_settings
        self.http_settings = http_settings or HttpSettings()
        self.stop_controller = stop_controller
        self._authenticated = False
        self.otp_provider: OtpProvider = otp_provider or self._build_default_provider()

    def _build_default_provider(self) -> OtpProvider:
        if self.auth_settings.two_factor_mode == "imap":
            return ImapOtpProvider(
                host=self.auth_settings.imap_host,
                port=self.auth_settings.imap_port,
                username=self.auth_settings.username,
                password=self.auth_settings.password,
                mailbox=self.auth_settings.imap_mailbox,
                poll_timeout_seconds=self.auth_settings.otp_poll_timeout_seconds,
                poll_interval_seconds=self.auth_settings.otp_poll_interval_seconds,
            )
        return RestOtpProvider(
            session=self.session,
            endpoint=self.auth_settings.otp_endpoint,
            timeout_seconds=self.http_settings.timeout_seconds,
        )

    def ensure_authenticated(self, *, force_refresh: bool = False) -> None:
        """Ensures an active authenticated session, executing 2FA login if required."""
        if self.stop_controller is not None:
            self.stop_controller.raise_if_stopped()

        if self._authenticated and not force_refresh and self.is_session_active():
            return

        self.login()

    def is_session_active(self) -> bool:
        """Probes the scheduling portal index to confirm the session cookie is valid."""
        try:
            resp = self.session.get(
                f"{self.base_url}/index.php",
                headers=build_session_headers(
                    user_agent=self.http_settings.user_agent,
                    referer=f"{self.base_url}/login.php",
                ),
                timeout=self.http_settings.timeout_seconds,
                allow_redirects=False,
            )
        except requests.RequestException:
            return False

        if resp.status_code in {401, 403}:
            return False
        if resp.status_code in {301, 302, 303, 307, 308}:
            location = str(resp.headers.get("Location") or "").lower()
            if "login" in location:
                return False
        if "login_form" in resp.text or 'name="otp_code"' in resp.text:
            return False
        return resp.status_code == 200

    def login(self) -> None:
        """Executes username/password authentication followed by OTP challenge resolution."""
        login_url = f"{self.base_url}/login.php"
        challenge_url = f"{self.base_url}/verify_otp.php"

        get_resp = self.session.get(
            login_url,
            headers=build_session_headers(user_agent=self.http_settings.user_agent),
            timeout=self.http_settings.timeout_seconds,
        )
        get_resp.raise_for_status()

        csrf_token = self._extract_csrf_token(get_resp.text)
        login_payload = {
            "username": self.auth_settings.username,
            "password": self.auth_settings.password,
            "channel": self.auth_settings.two_factor_channel,
        }
        if csrf_token:
            login_payload["csrf_token"] = csrf_token

        post_resp = self.session.post(
            login_url,
            data=login_payload,
            headers=build_session_headers(
                user_agent=self.http_settings.user_agent,
                origin=self.base_url,
                referer=login_url,
            ),
            timeout=self.http_settings.timeout_seconds,
            allow_redirects=True,
        )
        if post_resp.status_code in {401, 403}:
            raise AuthenticationError("Portal rejected operator credentials")

        # Request OTP dispatch if the challenge page expects an explicit channel selection.
        otp_code = self.otp_provider.fetch_otp(
            channel=self.auth_settings.two_factor_channel,
            username=self.auth_settings.username,
        )
        challenge_csrf = self._extract_csrf_token(post_resp.text) or csrf_token
        verify_payload = {
            "otp_code": otp_code,
            "channel": self.auth_settings.two_factor_channel,
        }
        if challenge_csrf:
            verify_payload["csrf_token"] = challenge_csrf

        verify_resp = self.session.post(
            challenge_url,
            data=verify_payload,
            headers=build_session_headers(
                user_agent=self.http_settings.user_agent,
                origin=self.base_url,
                referer=challenge_url,
            ),
            timeout=self.http_settings.timeout_seconds,
            allow_redirects=True,
        )
        if verify_resp.status_code >= 400 or 'name="otp_code"' in verify_resp.text:
            raise AuthenticationError("Two-factor OTP verification failed")

        self._authenticated = True
        logger.info(
            "auth_success user=%s channel=%s",
            self.auth_settings.username,
            self.auth_settings.two_factor_channel,
        )

    def refresh_on_expiry(self) -> None:
        """Clears cached auth state and re-authenticates after a session expiry signal."""
        self._authenticated = False
        self.ensure_authenticated(force_refresh=True)
        if not self.is_session_active():
            raise SessionExpiredError("Unable to re-establish scheduling portal session")

    @staticmethod
    def _extract_csrf_token(html_text: str) -> str:
        soup = BeautifulSoup(html_text or "", "lxml")
        token_input = soup.find("input", attrs={"name": "csrf_token"})
        if not isinstance(token_input, Tag):
            return ""
        return str(token_input.get("value") or "").strip()
