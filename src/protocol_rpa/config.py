"""Typed environment-driven configuration for the protocol-first RPA engine."""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from pathlib import Path

_TRUE_TOKENS = frozenset({"1", "true", "yes", "on", "enabled"})
_VALID_SAME_DAY_MODES = frozenset({"off", "standard", "all"})


def _parse_bool(raw: str | None, default: bool) -> bool:
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in _TRUE_TOKENS


def _parse_int(raw: str | None, default: int, *, minimum: int = 0) -> int:
    if raw is None or not raw.strip():
        return default
    try:
        return max(minimum, int(raw.strip()))
    except ValueError:
        return default


def _parse_float(raw: str | None, default: float, *, minimum: float = 0.0) -> float:
    if raw is None or not raw.strip():
        return default
    try:
        return max(minimum, float(raw.strip()))
    except ValueError:
        return default


def normalize_same_day_mode(
    mode: str | None = None,
    allow_same_day: bool | None = None,
) -> str:
    """Normalizes the same-day slot eligibility mode.

    Args:
        mode: Explicit mode string (``"off"``, ``"standard"``, or ``"all"``).
        allow_same_day: Legacy boolean override when ``mode`` is omitted.

    Returns:
        Canonical mode token: ``"off"``, ``"standard"``, or ``"all"``.
    """
    if mode is not None:
        cleaned = mode.strip().lower()
        if cleaned in _VALID_SAME_DAY_MODES:
            return cleaned
        if cleaned in _TRUE_TOKENS:
            return "standard"
        if cleaned in {"0", "false", "no", "disabled"}:
            return "off"
    if allow_same_day is not None:
        return "standard" if allow_same_day else "off"
    return "off"


@dataclass(frozen=True)
class HttpSettings:
    """HTTP transport, pooling, and retry policy settings."""

    timeout_seconds: float = 15.0
    max_retries: int = 3
    backoff_factor: float = 0.3
    verify_ssl: bool = True
    user_agent: str = "ProtocolFirstRPA/0.1 (configurable-http-session)"
    accept_language: str = "en-US,en;q=0.9"
    pool_connections: int = 16
    pool_maxsize: int = 32


@dataclass(frozen=True)
class AuthSettings:
    """Portal authentication and two-factor verification settings."""

    username: str = "demo_operator"
    password: str = "demo_secret_pass"
    two_factor_mode: str = "rest_otp"
    two_factor_channel: str = "email"
    otp_endpoint: str = "http://127.0.0.1:8765/scheduling/api/otp/latest"
    imap_host: str = "127.0.0.1"
    imap_port: int = 993
    imap_mailbox: str = "INBOX"
    otp_poll_timeout_seconds: float = 20.0
    otp_poll_interval_seconds: float = 0.5


@dataclass(frozen=True)
class PortalSettings:
    """Base URLs for the three target enterprise portals."""

    scheduling_base_url: str = "http://127.0.0.1:8765/scheduling"
    dispatch_base_url: str = "http://127.0.0.1:8765/dispatch"
    campaigns_base_url: str = "http://127.0.0.1:8765/dialer"


@dataclass(frozen=True)
class SchedulingSettings:
    """Slot eligibility, caching, and ledger persistence configuration."""

    same_day_mode: str = "off"
    history_retention_days: int = 30
    multi_partner_excluded_cities: frozenset[str] = field(
        default_factory=lambda: frozenset({"METRO-MULTIPARTNER"})
    )
    jitter_enabled: bool = False
    inter_order_delay_bounds: tuple[float, float] = (0.0, 0.0)


@dataclass(frozen=True)
class EngineConfig:
    """Top-level configuration bundle loaded from environment variables."""

    http: HttpSettings = field(default_factory=HttpSettings)
    auth: AuthSettings = field(default_factory=AuthSettings)
    portals: PortalSettings = field(default_factory=PortalSettings)
    scheduling: SchedulingSettings = field(default_factory=SchedulingSettings)
    state_dir: Path = Path("runtime_state")
    output_dir: Path = Path("output")
    log_level: str = "INFO"

    @classmethod
    def from_env(cls, base_dir: Path | None = None) -> EngineConfig:
        """Builds an ``EngineConfig`` instance from ``RPA_*`` environment variables.

        Args:
            base_dir: Optional root directory used to resolve relative runtime paths.

        Returns:
            Populated immutable ``EngineConfig``.
        """
        root = base_dir or Path.cwd()
        raw_state = os.getenv("RPA_STATE_DIR", "runtime_state").strip() or "runtime_state"
        raw_output = os.getenv("RPA_OUTPUT_DIR", "output").strip() or "output"
        state_path = Path(raw_state)
        output_path = Path(raw_output)
        if not state_path.is_absolute():
            state_path = root / state_path
        if not output_path.is_absolute():
            output_path = root / output_path

        sched_url = (
            os.getenv("RPA_SCHEDULING_BASE_URL", "http://127.0.0.1:8765/scheduling")
            .strip()
            .rstrip("/")
        )
        disp_url = (
            os.getenv("RPA_DISPATCH_BASE_URL", "http://127.0.0.1:8765/dispatch")
            .strip()
            .rstrip("/")
        )
        camp_url = (
            os.getenv("RPA_CAMPAIGNS_BASE_URL", "http://127.0.0.1:8765/dialer")
            .strip()
            .rstrip("/")
        )

        otp_endpoint = os.getenv(
            "RPA_2FA_OTP_ENDPOINT", f"{sched_url}/api/otp/latest"
        ).strip()

        return cls(
            http=HttpSettings(
                timeout_seconds=_parse_float(
                    os.getenv("RPA_HTTP_TIMEOUT_SECONDS"), 15.0, minimum=0.5
                ),
                max_retries=_parse_int(os.getenv("RPA_HTTP_MAX_RETRIES"), 3, minimum=0),
                backoff_factor=_parse_float(
                    os.getenv("RPA_HTTP_BACKOFF_FACTOR"), 0.3, minimum=0.0
                ),
                verify_ssl=_parse_bool(os.getenv("RPA_HTTP_VERIFY_SSL"), True),
                user_agent=(
                    os.getenv("RPA_HTTP_PROFILE_UA")
                    or HttpSettings.user_agent
                ).strip(),
            ),
            auth=AuthSettings(
                username=os.getenv("RPA_AUTH_USERNAME", "demo_operator").strip(),
                password=os.getenv("RPA_AUTH_PASSWORD", "demo_secret_pass").strip(),
                two_factor_mode=os.getenv("RPA_2FA_MODE", "rest_otp").strip().lower(),
                two_factor_channel=os.getenv("RPA_2FA_CHANNEL", "email").strip().lower(),
                otp_endpoint=otp_endpoint,
                imap_host=os.getenv("RPA_IMAP_HOST", "127.0.0.1").strip(),
                imap_port=_parse_int(os.getenv("RPA_IMAP_PORT"), 993, minimum=1),
                otp_poll_timeout_seconds=_parse_float(
                    os.getenv("RPA_OTP_POLL_TIMEOUT_SECONDS"), 20.0, minimum=0.5
                ),
                otp_poll_interval_seconds=_parse_float(
                    os.getenv("RPA_OTP_POLL_INTERVAL_SECONDS"), 0.5, minimum=0.05
                ),
            ),
            portals=PortalSettings(
                scheduling_base_url=sched_url,
                dispatch_base_url=disp_url,
                campaigns_base_url=camp_url,
            ),
            scheduling=SchedulingSettings(
                same_day_mode=normalize_same_day_mode(os.getenv("RPA_SAME_DAY_MODE")),
                history_retention_days=_parse_int(
                    os.getenv("RPA_HISTORY_RETENTION_DAYS"), 30, minimum=0
                ),
                jitter_enabled=_parse_bool(os.getenv("RPA_JITTER_ENABLED"), False),
            ),
            state_dir=state_path,
            output_dir=output_path,
            log_level=os.getenv("RPA_LOG_LEVEL", "INFO").strip().upper(),
        )


def configure_structured_logging(level: str = "INFO") -> None:
    """Configures key-value structured logging for CLI and batch runs."""
    numeric_level = getattr(logging, level.upper(), logging.INFO)
    logging.basicConfig(
        level=numeric_level,
        format="%(asctime)s level=%(levelname)s logger=%(name)s msg=%(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S",
        force=True,
    )
