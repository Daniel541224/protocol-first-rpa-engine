# Protocol-First RPA Engine

High-throughput, pure-HTTP automation engine for **Automated Service Dispatch & Outbound Campaign Orchestration**, packaged with a self-contained **FastAPI** mock enterprise portal suite for 100% offline execution and verification.

---

## Overview

Traditional Robotic Process Automation (RPA) relies on fragile DOM selectors, heavy headless browser instances, and synchronous UI waits that break whenever CSS classes shift or modal dialogs lag. **Protocol-First RPA** replaces browser-click scripts with deterministic HTTP state machines, connection-pooled transports, explicit session/CSRF lifecycle management, and server-side state parsing.

### Key Engineering Capabilities

1. **Service Slot Scheduling (`protocol_rpa.scheduling`)**
   - **Pure-HTTP State Machine:** Queries order eligibility, capacity matrices, and slot reservations over pooled `requests.Session` connections with automated 2FA session recovery (`RestOtpProvider` / `ImapOtpProvider`).
   - **Negative-Capacity Memoization:** Caches exhausted `(network_type, city, partner, work_class)` capacity tuples in RAM to skip redundant server roundtrips, with configurable exclusions for multi-partner hubs (`METRO-MULTIPARTNER`).
   - **Algorithmic Holiday & Calendar Policy:** Computes Easter Sunday via the Meeus/Jones/Butcher algorithm and applies configurable Monday-shift holiday rules (`MondayShiftCalendarPolicy`) plus enterprise/satellite/same-day slot constraints with zero external calendar APIs.
   - **Idempotent TTL Ledger & Retry Repacking:** Persists booked orders atomically (`HistoryStore`) with configurable retention pruning, and repacks unscheduled `NO_CAPACITY` orders from multi-sheet Excel audit workbooks into atomic CSV retry queues.

2. **Field Dispatch Synchronization (`protocol_rpa.dispatch`)**
   - **Hybrid Session Bootstrap → Pure HTTP:** Separates session/CSRF acquisition (`DispatchSessionMetadata` persisted atomically) from high-speed streaming CSV exports and atomic order confirmation mutations.
   - **Explicit Session Lifecycle Exceptions:** Distinguishes `ManualShutdownError`, `SessionEvictedError`, and `DispatchSessionExpiredError` for transparent re-authentication on token expiry.

3. **Stateful Legacy WebForms & Campaign Orchestration (`protocol_rpa.campaigns`)**
   - **Stateful WebForms Protocol (`WebFormsDialerClient`):** Extracts and submits `__VIEWSTATE`, `__EVENTVALIDATION`, and URL-encoded XML grid state deltas (`<DisplayLayout><StateChanges>`) for AJAX pagination and row selection.
   - **Contact Sanitization & N×M Cadence Matrix:** Normalizes PBX dialable phone numbers, deduplicates order records, and builds balanced outreach cadence schedules (`ContactCadencePolicy`).
   - **Resumable 3-Stage Checkpointing:** Tracks `prepare → dialer_sync → reconcile` state atomically on disk (`CampaignCheckpointStore`) so interrupted batches resume cleanly without duplicating uploads.

---

## Architecture Diagram

```mermaid
flowchart TD
    CLI["CLI / Batch Orchestrator"] --> AUTH["TwoFactorSessionManager<br/>(REST OTP / IMAPS UID Poller)"]
    CLI --> SCHED["SlotScheduler<br/>(Pure HTTP + Negative Cache)"]
    CLI --> DISP["FieldSyncClient<br/>(Hybrid Bootstrap → Pure HTTP)"]
    CLI --> CAMP["Campaign Pipeline<br/>(Prepare → WebForms → Reconcile)"]

    SCHED --> CAL["MondayShiftCalendarPolicy<br/>(Algorithmic Easter & Monday Shifts)"]
    SCHED --> LEDGER["HistoryStore<br/>(Idempotent JSON + TTL Pruning)"]
    SCHED --> AUDIT["Audit Reporter & Retry Repacker<br/>(CSV / XLSX)"]

    CAMP --> CKPT["CampaignCheckpointStore<br/>(3-Stage Atomic JSON)"]
    CAMP --> WF["WebFormsDialerClient<br/>(__VIEWSTATE + Grid Delta XML)"]

    AUTH --> MOCK1["Mock Portal 1: /scheduling<br/>(FastAPI: 2FA + Zone Capacity)"]
    SCHED --> MOCK1
    DISP --> MOCK2["Mock Portal 2: /dispatch<br/>(FastAPI: CSRF + Stream Export)"]
    WF --> MOCK3["Mock Portal 3: /dialer<br/>(FastAPI: WebForms + AJAX Grid)"]
```

```mermaid
sequenceDiagram
    participant Engine as SlotScheduler
    participant Ledger as HistoryStore (TTL)
    participant Cache as Negative Capacity Cache
    participant Portal as Mock Scheduling Portal

    Engine->>Portal: POST /login.php + POST /verify_otp.php (2FA)
    Portal-->>Engine: Authenticated Session Cookie
    loop For each Work Order
        Engine->>Ledger: is_order_booked(order_id)?
        alt Already in TTL Ledger
            Ledger-->>Engine: ALREADY_BOOKED (0 HTTP calls)
        else Not booked
            Engine->>Cache: capacity_key in no_capacity_cache?
            alt Memoized Exhausted Zone (non-excluded hub)
                Cache-->>Engine: NO_CAPACITY (0 HTTP calls)
            else Cache Miss or Multi-Partner Hub
                Engine->>Portal: POST /order_lookup.php
                Engine->>Portal: POST /api/capacity.php
                Portal-->>Engine: Candidate Slots JSON
                Engine->>Engine: evaluate_slot_policy()
                Engine->>Portal: POST /api/book_slot.php
                Portal-->>Engine: Confirmed Booking ID
                Engine->>Ledger: record_booking() + save()
            end
        end
    end
```

---

## Tech Stack

- **Language:** Python 3.11+ (PEP 604 type annotations, `StrEnum`, frozen `dataclasses`)
- **HTTP & Parsing:** `requests` (connection pooling + `urllib3` retry adapter), `beautifulsoup4`, `lxml`
- **Local Mock Portals:** `fastapi`, `uvicorn`, `python-multipart`, `httpx`
- **Reporting:** `openpyxl` (multi-sheet audit workbooks) + atomic temp-file CSV/JSON persistence
- **Quality & Testing:** `pytest` (in-process ASGI `TestClient` transport), `ruff`, `mypy --strict`

---

## Synthetic Performance Benchmarks

Measured locally via `python scripts/run_local_demo.py` against the local FastAPI mock portal (`127.0.0.1`, simulated `8 ms` per-request server latency, `120` synthetic orders with ~66% targeting an exhausted zone):

| Execution Mode | Orders | Elapsed Time | Throughput | HTTP Requests | Cache Hits | Notes |
|---|---:|---:|---:|---:|---:|---|
| **Protocol-First (Negative Cache ON)** | 120 | **1.504 s** | **4,787.2 orders/min** | **123** | 78 | **55.9% fewer HTTP requests**, 2.15x faster than uncached |
| **Protocol-First (Negative Cache OFF)** | 120 | 3.229 s | 2,229.9 orders/min | 279 | 0 | Queries lookup + capacity per order |
| *Simulated Browser UI RPA Baseline* | 120 | *~480–720 s* | *~10–15 orders/min* | *N/A (DOM)* | 0 | *Estimated 4–6 s/order for page render & DOM waits* |

> In the same end-to-end run, the orchestrator also streamed `224` bytes from the Field Dispatch export endpoint, discovered `4` paginated WebForms campaigns, prepared & uploaded `24` sanitized contact rows, reconciled all `24` outcomes (`CONFIRMED: 8`, `NO_ANSWER: 4`, `EXPEDITED: 4`, `RESCHEDULED: 4`, `CANCELLED: 4`), and executed atomic dispatch confirmations.

---

## One-Command Quickstart

### 1. Create a virtual environment and install dependencies

```bash
python -m venv .venv
# Linux/macOS: source .venv/bin/activate
# Windows PowerShell: .\.venv\Scripts\Activate.ps1
pip install -e ".[dev]"
```

### 2. Run the full offline E2E demo & benchmark

```bash
python scripts/run_local_demo.py
```

### 3. Run the automated test suite and static checks

```bash
pytest -v
ruff check .
mypy src
```

### 4. Generate standalone synthetic datasets or run CLI subcommands

```bash
python scripts/generate_mock_data.py --data-dir data --orders 120 --contacts 24
protocol-rpa serve-mocks --host 127.0.0.1 --port 8765
```

---

## Project Layout

```text
protocol-first-rpa-engine/
├── pyproject.toml
├── .env.example
├── .gitignore
├── README.md
├── scripts/
│   ├── generate_mock_data.py
│   └── run_local_demo.py
├── src/
│   └── protocol_rpa/
│       ├── __init__.py
│       ├── cli.py
│       ├── config.py
│       ├── http_client.py
│       ├── auth/
│       │   ├── __init__.py
│       │   └── two_factor_auth.py
│       ├── scheduling/
│       │   ├── __init__.py
│       │   ├── audit_reporter.py
│       │   ├── calendar_policy.py
│       │   ├── history_store.py
│       │   ├── models.py
│       │   └── slot_scheduler.py
│       ├── dispatch/
│       │   ├── __init__.py
│       │   └── field_sync_client.py
│       ├── campaigns/
│       │   ├── __init__.py
│       │   ├── contact_prep.py
│       │   ├── outcome_reconciler.py
│       │   ├── state_checkpoint.py
│       │   └── webforms_client.py
│       └── mock_portals/
│           ├── __init__.py
│           └── app.py
└── tests/
    ├── conftest.py
    ├── test_calendar_policy.py
    ├── test_campaign_pipeline.py
    ├── test_field_sync_client.py
    ├── test_history_store.py
    ├── test_slot_scheduler_e2e.py
    └── test_webforms_protocol.py
```
