"""Typed domain models for automated service slot scheduling."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from datetime import date, datetime
from enum import StrEnum


class WorkOrderType(StrEnum):
    """Canonical service category transmitted to the scheduling portal."""

    INSTALL = "INSTALL"
    REPAIR = "REPAIR"

    @property
    def portal_code(self) -> str:
        """Short single-letter portal payload code."""
        return "I" if self is WorkOrderType.INSTALL else "R"


class ExecutionPath(StrEnum):
    """Deterministic scheduling state-machine outcome."""

    NON_SCHEDULABLE = "NON_SCHEDULABLE"
    NO_CAPACITY = "NO_CAPACITY"
    SCHEDULED = "SCHEDULED"
    ALREADY_BOOKED = "ALREADY_BOOKED"
    PORTAL_UNAVAILABLE = "PORTAL_UNAVAILABLE"
    ERROR = "ERROR"


_REPAIR_ALIASES = frozenset(
    {
        "R",
        "REPAIR",
        "SERVICE_CALL",
        "SERVICE CALL",
        "MAINTENANCE",
        "BREAKFIX",
    }
)
_INSTALL_ALIASES = frozenset(
    {
        "I",
        "INSTALL",
        "INSTALLATION",
        "PROVISIONING",
        "NEW_INSTALL",
    }
)
_SAT_REPAIR_ALIASES = frozenset(
    {
        "SATELLITE_REPAIR",
        "SATELLITE REPAIR",
        "SAT_REPAIR",
        "SAT-REPAIR",
    }
)
_SAT_INSTALL_ALIASES = frozenset(
    {
        "SATELLITE_INSTALL",
        "SATELLITE INSTALL",
        "SAT_INSTALL",
        "SAT-INSTALL",
    }
)

_INVALID_PARTNER_TOKENS = frozenset(
    {
        "",
        "NODATA",
        "NO DATA",
        "NAN",
        "NONE",
        "NULL",
        "N/A",
        "NA",
        "UNKNOWN",
        "UNASSIGNED",
        "PENDING",
        "PENDING_PARTNER",
    }
)

_TECHNICAL_CODE_RE = re.compile(
    r"^(?:[A-Z]{2,5}\d+[A-Z0-9_-]*|\d+[A-Z_-]+[A-Z0-9_-]*|\d+)$"
)


def strip_accents_upper(value: str) -> str:
    """Normalizes text to uppercase ASCII with collapsed whitespace."""
    normalized = unicodedata.normalize("NFKD", value.strip())
    ascii_only = "".join(ch for ch in normalized if not unicodedata.combining(ch))
    return " ".join(ascii_only.upper().split())


def normalize_network_type(value: object) -> str:
    """Normalizes network technology tags into canonical labels."""
    if value is None:
        return ""
    token = strip_accents_upper(str(value))
    if token in {"FIBER_OPTIC", "OPTICAL", "FIB", "FBR"}:
        return "FIBER"
    return token


def is_valid_service_partner(value: object) -> bool:
    """Returns True only if ``value`` represents a commercial partner name, not a technical ID."""
    if value is None:
        return False
    token = strip_accents_upper(str(value))
    if token in _INVALID_PARTNER_TOKENS:
        return False
    if len(token) < 2 or re.fullmatch(r"[-_.\s/]+", token):
        return False
    if _TECHNICAL_CODE_RE.fullmatch(token):
        return False
    return not (" " not in token and any(ch.isdigit() for ch in token))


def classify_work_order_type(raw_type: str) -> tuple[WorkOrderType, str, int]:
    """Maps raw order labels to ``(WorkOrderType, canonical_label, max_calendar_weeks)``."""
    if not raw_type or not str(raw_type).strip():
        raise ValueError("Order type cannot be empty")
    token = strip_accents_upper(str(raw_type))
    if token in _SAT_INSTALL_ALIASES:
        return WorkOrderType.INSTALL, "SATELLITE_INSTALL", 4
    if token in _SAT_REPAIR_ALIASES:
        return WorkOrderType.REPAIR, "SATELLITE_REPAIR", 4
    if token in _REPAIR_ALIASES:
        return WorkOrderType.REPAIR, "REPAIR", 1
    if token in _INSTALL_ALIASES:
        return WorkOrderType.INSTALL, "INSTALL", 1
    raise ValueError(
        f"Unrecognized order type {raw_type!r}; expected INSTALL, REPAIR, SATELLITE_INSTALL, or SATELLITE_REPAIR"
    )


@dataclass(frozen=True)
class OrderInput:
    """Normalized work order queued for slot scheduling."""

    order_id: str
    order_type_raw: str
    missing_profile_data: bool = False
    metadata: dict[str, str] = field(default_factory=dict, compare=False, repr=False)
    order_type: WorkOrderType = field(init=False)
    order_label: str = field(init=False)
    max_calendar_weeks: int = field(init=False)

    def __post_init__(self) -> None:
        cleaned = "".join(ch for ch in str(self.order_id).strip() if ch.isalnum() or ch == "-")
        if not cleaned:
            raise ValueError(f"Invalid order_id: {self.order_id!r}")
        work_type, label, max_weeks = classify_work_order_type(self.order_type_raw)
        object.__setattr__(self, "order_id", cleaned)
        object.__setattr__(self, "missing_profile_data", bool(self.missing_profile_data))
        object.__setattr__(self, "metadata", dict(self.metadata or {}))
        object.__setattr__(self, "order_type", work_type)
        object.__setattr__(self, "order_label", label)
        object.__setattr__(self, "max_calendar_weeks", max_weeks)

    @property
    def is_satellite(self) -> bool:
        """Whether the order uses extended 4-week satellite scheduling rules."""
        return self.order_label in {"SATELLITE_INSTALL", "SATELLITE_REPAIR"}

    @property
    def capacity_key(self) -> tuple[str, str, str, str] | None:
        """Normalized 4-tuple ``(network, city, partner, work_class)`` for negative-capacity memoization."""
        network = normalize_network_type(self.metadata.get("network_type", ""))
        city = strip_accents_upper(self.metadata.get("city", ""))
        partner = strip_accents_upper(self.metadata.get("partner", ""))
        work_class = strip_accents_upper(self.metadata.get("work_class", ""))
        if not (network and city and partner and work_class):
            return None
        if not is_valid_service_partner(partner):
            return None
        return (network, city, partner, work_class)


@dataclass(frozen=True)
class SlotInfo:
    """Schedulable appointment slot parsed from the portal capacity matrix."""

    slot_date: date
    time_window: str
    available_units: int
    zone_bucket: str
    location_code: str
    slot_token: str = ""
    raw_metadata: dict[str, str] = field(default_factory=dict)

    @property
    def summary(self) -> str:
        """Compact pipe-delimited descriptor used in audit ledgers."""
        return (
            f"date={self.slot_date.isoformat()} | window={self.time_window} | "
            f"bucket={self.zone_bucket} | location={self.location_code} | "
            f"slot_id={self.slot_token}"
        )


@dataclass(frozen=True)
class OrderResult:
    """Outcome emitted by ``SlotScheduler`` for a single order."""

    order_id: str
    order_label: str
    execution_path: ExecutionPath
    booked_slot: SlotInfo | None = None
    reason: str = ""
    cache_hit: bool = False
    http_requests_made: int = 0
    processed_at: str = field(
        default_factory=lambda: datetime.now().isoformat(timespec="seconds")
    )
    metadata: dict[str, str] = field(default_factory=dict)

    @property
    def slot_detail(self) -> str:
        """Human-readable booked slot descriptor or empty string."""
        return self.booked_slot.summary if self.booked_slot is not None else ""
