import csv
import logging
from pathlib import Path
from typing import Dict, List, Tuple
from app.models import Driver, OrderRequest, Truck

logger = logging.getLogger(__name__)


def _parse_bool(raw: str) -> bool:
    val = raw.strip().lower()
    if val in ("true", "1", "yes"):
        return True
    if val in ("false", "0", "no"):
        return False
    raise ValueError(f"Invalid boolean value: {raw!r}")


def load_drivers(csv_path: Path) -> Tuple[List[Driver], List[str]]:
    """Load valid drivers from CSV, quarantining malformed or duplicate rows."""
    drivers: List[Driver] = []
    warnings: List[str] = []
    seen_ids = set()

    with csv_path.open("r", encoding="utf-8", newline="") as fh:
        reader = csv.DictReader(fh)
        for line_num, row in enumerate(reader, start=2):
            try:
                driver_id = (row.get("driver_id") or "").strip()
                if not driver_id or driver_id in seen_ids:
                    raise ValueError(f"Missing or duplicate driver_id={driver_id!r}")
                driver = Driver(
                    driver_id=driver_id,
                    name=(row.get("name") or "").strip(),
                    licence_class=(row.get("licence_class") or "").strip().upper(),
                    hazmat_certified=_parse_bool(row.get("hazmat_certified", "")),
                    depot=(row.get("depot") or "").strip().upper(),
                    hours_driven_today=float(row["hours_driven_today"]),
                    on_duty=_parse_bool(row.get("on_duty", "")),
                    rating=float(row["rating"]),
                )
                seen_ids.add(driver_id)
                drivers.append(driver)
            except Exception as exc:
                msg = f"drivers.csv line {line_num} skipped: {exc}"
                logger.warning(msg)
                warnings.append(msg)

    return drivers, warnings


def load_trucks(csv_path: Path) -> Tuple[List[Truck], List[str]]:
    """Load valid trucks from CSV, quarantining malformed or duplicate rows."""
    trucks: List[Truck] = []
    warnings: List[str] = []
    seen_ids = set()

    with csv_path.open("r", encoding="utf-8", newline="") as fh:
        reader = csv.DictReader(fh)
        for line_num, row in enumerate(reader, start=2):
            try:
                truck_id = (row.get("truck_id") or "").strip()
                if not truck_id or truck_id in seen_ids:
                    raise ValueError(f"Missing or duplicate truck_id={truck_id!r}")
                truck = Truck(
                    truck_id=truck_id,
                    type=(row.get("type") or "").strip(),
                    capacity_kg=float(row["capacity_kg"]),
                    capacity_m3=float(row["capacity_m3"]),
                    gvw_kg=float(row["gvw_kg"]),
                    refrigerated=_parse_bool(row.get("refrigerated", "")),
                    hazmat_approved=_parse_bool(row.get("hazmat_approved", "")),
                    depot=(row.get("depot") or "").strip().upper(),
                    status=(row.get("status") or "").strip().lower(),
                )
                seen_ids.add(truck_id)
                trucks.append(truck)
            except Exception as exc:
                msg = f"trucks.csv line {line_num} skipped: {exc}"
                logger.warning(msg)
                warnings.append(msg)

    return trucks, warnings


def load_sample_orders(csv_path: Path) -> Tuple[List[OrderRequest], List[Dict[str, str]]]:
    """Parse orders.csv defensively, returning valid orders and rejected row diagnostics."""
    valid_orders: List[OrderRequest] = []
    rejected_rows: List[Dict[str, str]] = []
    seen_ids = set()

    with csv_path.open("r", encoding="utf-8", newline="") as fh:
        reader = csv.DictReader(fh)
        for line_num, row in enumerate(reader, start=2):
            order_id = (row.get("order_id") or "").strip()
            try:
                if order_id in seen_ids:
                    raise ValueError(f"Duplicate order_id={order_id!r}")
                order = OrderRequest(
                    order_id=order_id,
                    customer=(row.get("customer") or "").strip(),
                    pickup_lat=float(row["pickup_lat"]),
                    pickup_lon=float(row["pickup_lon"]),
                    drop_lat=float(row["drop_lat"]),
                    drop_lon=float(row["drop_lon"]),
                    weight_kg=float(row["weight_kg"]),
                    volume_m3=float(row["volume_m3"]),
                    temp_controlled=_parse_bool(row.get("temp_controlled", "false")),
                    hazmat=_parse_bool(row.get("hazmat", "false")),
                    priority=(row.get("priority") or "standard").strip().lower(),
                )
                seen_ids.add(order_id)
                valid_orders.append(order)
            except Exception as exc:
                rejected_rows.append(
                    {"line": str(line_num), "order_id": order_id, "error": str(exc)}
                )

    return valid_orders, rejected_rows