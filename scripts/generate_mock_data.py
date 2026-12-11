"""Generates synthetic service orders and outbound contact lists for offline testing."""

from __future__ import annotations

import argparse
import csv
from pathlib import Path


def generate_service_orders(output_path: Path, *, count: int = 120) -> Path:
    """Writes a synthetic batch of service orders covering all scheduling paths."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    fieldnames = [
        "order_id",
        "order_type",
        "account_id",
        "network_type",
        "city",
        "partner",
        "work_class",
        "missing_profile_data",
    ]
    rows: list[dict[str, str]] = []
    for idx in range(1, count + 1):
        if idx == 1:
            rows.append(
                {
                    "order_id": "ORD-CLOSED-001",
                    "order_type": "INSTALL",
                    "account_id": "ACC-90001",
                    "network_type": "FIBER",
                    "city": "ZONE-ALPHA",
                    "partner": "NorthGrid Services",
                    "work_class": "RESIDENTIAL_INSTALL",
                    "missing_profile_data": "NO",
                }
            )
            continue

        # ~65% of orders target ZONE-GAMMA (exhausted) to demonstrate negative-capacity cache savings
        if idx % 3 != 0:
            city = "ZONE-GAMMA"
            partner = "Gamma Field Ops"
            network = "COAX"
            work_class = "STANDARD_REPAIR"
            order_type = "REPAIR"
        elif idx % 6 == 0:
            city = "METRO-MULTIPARTNER"
            partner = "Metro Alliance"
            network = "FIBER"
            work_class = "SATELLITE_DISPATCH"
            order_type = "SATELLITE_INSTALL"
        else:
            city = "ZONE-ALPHA" if idx % 2 == 0 else "ZONE-BETA"
            partner = "Alpha Dispatch Co"
            network = "FIBER"
            work_class = "RESIDENTIAL_INSTALL"
            order_type = "INSTALL"

        rows.append(
            {
                "order_id": f"ORD-{10000 + idx}",
                "order_type": order_type,
                "account_id": f"ACC-{50000 + idx}",
                "network_type": network,
                "city": city,
                "partner": partner,
                "work_class": work_class,
                "missing_profile_data": "NO",
            }
        )

    with open(output_path, mode="w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)
    return output_path


def generate_raw_contacts(output_path: Path, *, count: int = 24) -> Path:
    """Writes synthetic outbound campaign contact lists with messy phone formats and duplicates."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    fieldnames = [
        "account_id",
        "order_id",
        "customer_name",
        "address",
        "primary_phone",
        "secondary_phone",
        "tertiary_phone",
        "segment",
        "zone",
        "reason_code",
    ]
    rows: list[dict[str, str]] = []
    for idx in range(1, count + 1):
        base_num = 5550100 + idx
        rows.append(
            {
                "account_id": f"ACC-{7000 + idx}",
                "order_id": f"ORD-DISP-{1000 + idx}",
                "customer_name": f"Synthetic Customer {idx}",
                "address": f"{100 + idx} Oakwood Ave",
                "primary_phone": f"1-800-{base_num}",
                "secondary_phone": f"(303) {base_num + 100}",
                "tertiary_phone": "0000000" if idx % 2 == 0 else f"555-{base_num + 200}",
                "segment": "RESIDENTIAL" if idx % 4 else "COMMERCIAL",
                "zone": "ZONE-ALPHA" if idx % 2 else "ZONE-BETA",
                "reason_code": "PENDING_CONFIRMATION",
            }
        )
    # Add an intentional duplicate order_id to verify deterministic deduplication
    if rows:
        rows.append(dict(rows[0]))

    with open(output_path, mode="w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)
    return output_path


def main() -> int:
    parser = argparse.ArgumentParser(description="Generate synthetic demo datasets")
    parser.add_argument("--data-dir", default="data", help="Destination directory for synthetic CSVs")
    parser.add_argument("--orders", type=int, default=120, help="Number of synthetic orders")
    parser.add_argument("--contacts", type=int, default=24, help="Number of synthetic contacts")
    args = parser.parse_args()

    base = Path(args.data_dir)
    orders_path = generate_service_orders(base / "synthetic_orders.csv", count=args.orders)
    contacts_path = generate_raw_contacts(base / "synthetic_contacts.csv", count=args.contacts)
    print(f"Generated {orders_path} ({args.orders} orders) and {contacts_path} ({args.contacts} contacts)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
