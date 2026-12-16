import hashlib
import json
import sqlite3
import threading
from pathlib import Path
from typing import List, Optional, Tuple
from app.loader import load_drivers, load_trucks
from app.models import (
    AssignmentRecord,
    BatchItemResult,
    BatchRouteResponse,
    Driver,
    OrderRequest,
    RouteFailureResponse,
    Truck,
)
from app.routing import route_single_order


def _order_fingerprint(order: OrderRequest) -> str:
    """Compute a deterministic SHA-256 hash of an order's routing-relevant payload."""
    canonical = json.dumps(order.model_dump(), sort_keys=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class ConflictError(Exception):
    """Raised when an order_id is reused with a conflicting payload."""


class NotFoundError(Exception):
    """Raised when a requested resource or assignment does not exist."""


class InvalidStateTransitionError(Exception):
    """Raised when cancelling or completing an assignment that is not currently active."""


class RoutingStore:
    """Thread-safe SQLite-backed state store for fleet resources and assignments."""

    def __init__(self, db_path: Path, drivers_csv: Path, trucks_csv: Path):
        self.db_path = db_path
        self.drivers_csv = drivers_csv
        self.trucks_csv = trucks_csv
        self._lock = threading.RLock()
        self.csv_warnings: List[str] = []
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        with self._lock:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            with self._connect() as conn:
                conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS drivers (
                        driver_id TEXT PRIMARY KEY,
                        name TEXT NOT NULL,
                        licence_class TEXT NOT NULL,
                        hazmat_certified INTEGER NOT NULL,
                        depot TEXT NOT NULL,
                        hours_driven_today REAL NOT NULL,
                        on_duty INTEGER NOT NULL,
                        rating REAL NOT NULL,
                        assigned_order_id TEXT
                    );

                    CREATE TABLE IF NOT EXISTS trucks (
                        truck_id TEXT PRIMARY KEY,
                        type TEXT NOT NULL,
                        capacity_kg REAL NOT NULL,
                        capacity_m3 REAL NOT NULL,
                        gvw_kg REAL NOT NULL,
                        refrigerated INTEGER NOT NULL,
                        hazmat_approved INTEGER NOT NULL,
                        depot TEXT NOT NULL,
                        status TEXT NOT NULL,
                        assigned_order_id TEXT
                    );

                    CREATE TABLE IF NOT EXISTS assignments (
                        order_id TEXT PRIMARY KEY,
                        payload_hash TEXT NOT NULL,
                        status TEXT NOT NULL,
                        record_json TEXT NOT NULL
                    );
                    """
                )
                count = conn.execute("SELECT COUNT(*) FROM drivers").fetchone()[0]
                if count == 0:
                    self._seed_from_csv(conn)

    def _seed_from_csv(self, conn: sqlite3.Connection) -> None:
        drivers, d_warn = load_drivers(self.drivers_csv)
        trucks, t_warn = load_trucks(self.trucks_csv)
        self.csv_warnings = d_warn + t_warn

        conn.executemany(
            """
            INSERT INTO drivers (
                driver_id, name, licence_class, hazmat_certified,
                depot, hours_driven_today, on_duty, rating, assigned_order_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    d.driver_id,
                    d.name,
                    d.licence_class,
                    int(d.hazmat_certified),
                    d.depot,
                    d.hours_driven_today,
                    int(d.on_duty),
                    d.rating,
                    None,
                )
                for d in drivers
            ],
        )
        conn.executemany(
            """
            INSERT INTO trucks (
                truck_id, type, capacity_kg, capacity_m3, gvw_kg,
                refrigerated, hazmat_approved, depot, status, assigned_order_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    t.truck_id,
                    t.type,
                    t.capacity_kg,
                    t.capacity_m3,
                    t.gvw_kg,
                    int(t.refrigerated),
                    int(t.hazmat_approved),
                    t.depot,
                    t.status,
                    None,
                )
                for t in trucks
            ],
        )

    def reset_state(self) -> None:
        """Clear persisted tables and reload initial fleet from CSV files."""
        with self._lock:
            with self._connect() as conn:
                conn.executescript(
                    """
                    DELETE FROM assignments;
                    DELETE FROM drivers;
                    DELETE FROM trucks;
                    """
                )
                self._seed_from_csv(conn)

    @staticmethod
    def _row_to_driver(row: sqlite3.Row) -> Driver:
        return Driver(
            driver_id=row["driver_id"],
            name=row["name"],
            licence_class=row["licence_class"],
            hazmat_certified=bool(row["hazmat_certified"]),
            depot=row["depot"],
            hours_driven_today=row["hours_driven_today"],
            on_duty=bool(row["on_duty"]),
            rating=row["rating"],
            assigned_order_id=row["assigned_order_id"],
        )

    @staticmethod
    def _row_to_truck(row: sqlite3.Row) -> Truck:
        return Truck(
            truck_id=row["truck_id"],
            type=row["type"],
            capacity_kg=row["capacity_kg"],
            capacity_m3=row["capacity_m3"],
            gvw_kg=row["gvw_kg"],
            refrigerated=bool(row["refrigerated"]),
            hazmat_approved=bool(row["hazmat_approved"]),
            depot=row["depot"],
            status=row["status"],
            assigned_order_id=row["assigned_order_id"],
        )

    def list_drivers(self, available_only: bool = False) -> List[Driver]:
        with self._lock:
            with self._connect() as conn:
                rows = conn.execute("SELECT * FROM drivers ORDER BY driver_id").fetchall()
                drivers = [self._row_to_driver(r) for r in rows]
                if available_only:
                    drivers = [
                        d
                        for d in drivers
                        if d.on_duty
                        and d.assigned_order_id is None
                        and d.hours_driven_today < 9.0
                    ]
                return drivers

    def list_trucks(self, available_only: bool = False) -> List[Truck]:
        with self._lock:
            with self._connect() as conn:
                rows = conn.execute("SELECT * FROM trucks ORDER BY truck_id").fetchall()
                trucks = [self._row_to_truck(r) for r in rows]
                if available_only:
                    trucks = [
                        t
                        for t in trucks
                        if t.status == "available" and t.assigned_order_id is None
                    ]
                return trucks

    def route_order(
        self, order: OrderRequest
    ) -> Tuple[Optional[AssignmentRecord], Optional[RouteFailureResponse]]:
        """Atomically evaluate, score, and reserve a (driver, truck) pair with idempotency."""
        fingerprint = _order_fingerprint(order)

        with self._lock:
            with self._connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                existing = conn.execute(
                    "SELECT payload_hash, record_json FROM assignments WHERE order_id = ?",
                    (order.order_id,),
                ).fetchone()

                if existing is not None:
                    if existing["payload_hash"] != fingerprint:
                        conn.rollback()
                        raise ConflictError(
                            f"Order '{order.order_id}' already exists with different payload parameters."
                        )
                    record = AssignmentRecord.model_validate_json(existing["record_json"])
                    record.idempotent_replay = True
                    conn.commit()
                    return record, None

                drivers = [
                    self._row_to_driver(r)
                    for r in conn.execute("SELECT * FROM drivers").fetchall()
                ]
                trucks = [
                    self._row_to_truck(r)
                    for r in conn.execute("SELECT * FROM trucks").fetchall()
                ]

                assignment, failure = route_single_order(order, drivers, trucks)
                if failure is not None:
                    conn.commit()
                    return None, failure

                assert assignment is not None
                conn.execute(
                    "UPDATE drivers SET assigned_order_id = ? WHERE driver_id = ?",
                    (order.order_id, assignment.driver.driver_id),
                )
                conn.execute(
                    "UPDATE trucks SET assigned_order_id = ? WHERE truck_id = ?",
                    (order.order_id, assignment.truck.truck_id),
                )
                conn.execute(
                    """
                    INSERT INTO assignments (order_id, payload_hash, status, record_json)
                    VALUES (?, ?, ?, ?)
                    """,
                    (
                        order.order_id,
                        fingerprint,
                        "assigned",
                        assignment.model_dump_json(),
                    ),
                )
                conn.commit()
                return assignment, None

    def route_batch(self, orders: List[OrderRequest]) -> BatchRouteResponse:
        """Prioritize and sequentially route a batch of orders."""
        # Sort: express first, then specialized (hazmat/temp_controlled), then heaviest/largest first
        indexed_orders = list(enumerate(orders))
        indexed_orders.sort(
            key=lambda pair: (
                0 if pair[1].priority == "express" else 1,
                0 if (pair[1].hazmat or pair[1].temp_controlled) else 1,
                -pair[1].weight_kg,
                -pair[1].volume_m3,
                pair[0],
            )
        )

        outcome_by_id = {}
        seen_in_batch = set()

        for _, order in indexed_orders:
            if order.order_id in seen_in_batch:
                # Re-run through route_order so identical retries succeed and conflicting duplicates report clearly
                try:
                    assignment, failure = self.route_order(order)
                    outcome_by_id[order.order_id] = BatchItemResult(
                        order_id=order.order_id,
                        routed=assignment is not None,
                        assignment=assignment,
                        failure=failure,
                    )
                except ConflictError as exc:
                    outcome_by_id[f"{order.order_id}__dup"] = BatchItemResult(
                        order_id=order.order_id,
                        routed=False,
                        failure=RouteFailureResponse(
                            order_id=order.order_id,
                            routed=False,
                            reason=str(exc),
                            failed_rules=[],
                        ),
                    )
                continue

            seen_in_batch.add(order.order_id)
            try:
                assignment, failure = self.route_order(order)
                outcome_by_id[order.order_id] = BatchItemResult(
                    order_id=order.order_id,
                    routed=assignment is not None,
                    assignment=assignment,
                    failure=failure,
                )
            except ConflictError as exc:
                outcome_by_id[order.order_id] = BatchItemResult(
                    order_id=order.order_id,
                    routed=False,
                    failure=RouteFailureResponse(
                        order_id=order.order_id,
                        routed=False,
                        reason=str(exc),
                        failed_rules=[],
                    ),
                )

        # Return results aligned with caller's original request sequence
        results: List[BatchItemResult] = []
        used_primary = set()
        for order in orders:
            if order.order_id not in used_primary:
                used_primary.add(order.order_id)
                results.append(outcome_by_id[order.order_id])
            elif f"{order.order_id}__dup" in outcome_by_id:
                results.append(outcome_by_id[f"{order.order_id}__dup"])
            else:
                results.append(outcome_by_id[order.order_id])

        routed_count = sum(1 for r in results if r.routed)
        return BatchRouteResponse(
            total=len(results),
            routed_count=routed_count,
            failed_count=len(results) - routed_count,
            results=results,
        )

    def list_assignments(self, status: Optional[str] = None) -> List[AssignmentRecord]:
        with self._lock:
            with self._connect() as conn:
                if status:
                    rows = conn.execute(
                        "SELECT record_json FROM assignments WHERE status = ? ORDER BY rowid",
                        (status,),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        "SELECT record_json FROM assignments ORDER BY rowid"
                    ).fetchall()
                return [AssignmentRecord.model_validate_json(r["record_json"]) for r in rows]

    def get_assignment(self, order_id: str) -> AssignmentRecord:
        with self._lock:
            with self._connect() as conn:
                row = conn.execute(
                    "SELECT record_json FROM assignments WHERE order_id = ?",
                    (order_id,),
                ).fetchone()
                if row is None:
                    raise NotFoundError(f"Assignment for order '{order_id}' not found.")
                return AssignmentRecord.model_validate_json(row["record_json"])

    def cancel_assignment(self, order_id: str) -> AssignmentRecord:
        """Cancel an active assignment and release both driver and truck without adding hours."""
        with self._lock:
            with self._connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(
                    "SELECT status, record_json FROM assignments WHERE order_id = ?",
                    (order_id,),
                ).fetchone()
                if row is None:
                    conn.rollback()
                    raise NotFoundError(f"Assignment for order '{order_id}' not found.")

                record = AssignmentRecord.model_validate_json(row["record_json"])
                if record.status != "assigned":
                    conn.rollback()
                    raise InvalidStateTransitionError(
                        f"Cannot cancel order '{order_id}' in status '{record.status}'."
                    )

                conn.execute(
                    "UPDATE drivers SET assigned_order_id = NULL WHERE driver_id = ?",
                    (record.driver.driver_id,),
                )
                conn.execute(
                    "UPDATE trucks SET assigned_order_id = NULL WHERE truck_id = ?",
                    (record.truck.truck_id,),
                )

                record.status = "cancelled"
                record.driver.assigned_order_id = None
                record.truck.assigned_order_id = None

                conn.execute(
                    "UPDATE assignments SET status = ?, record_json = ? WHERE order_id = ?",
                    ("cancelled", record.model_dump_json(), order_id),
                )
                conn.commit()
                return record

    def complete_assignment(self, order_id: str) -> AssignmentRecord:
        """Mark assignment delivered: free truck & driver, and add trip hours to driver."""
        with self._lock:
            with self._connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(
                    "SELECT status, record_json FROM assignments WHERE order_id = ?",
                    (order_id,),
                ).fetchone()
                if row is None:
                    conn.rollback()
                    raise NotFoundError(f"Assignment for order '{order_id}' not found.")

                record = AssignmentRecord.model_validate_json(row["record_json"])
                if record.status != "assigned":
                    conn.rollback()
                    raise InvalidStateTransitionError(
                        f"Cannot complete order '{order_id}' in status '{record.status}'."
                    )

                driver_row = conn.execute(
                    "SELECT hours_driven_today FROM drivers WHERE driver_id = ?",
                    (record.driver.driver_id,),
                ).fetchone()
                new_hours = round(driver_row["hours_driven_today"] + record.estimated_hours, 2)

                conn.execute(
                    """
                    UPDATE drivers
                    SET assigned_order_id = NULL, hours_driven_today = ?
                    WHERE driver_id = ?
                    """,
                    (new_hours, record.driver.driver_id),
                )
                conn.execute(
                    "UPDATE trucks SET assigned_order_id = NULL WHERE truck_id = ?",
                    (record.truck.truck_id,),
                )

                record.status = "completed"
                record.driver.assigned_order_id = None
                record.driver.hours_driven_today = new_hours
                record.truck.assigned_order_id = None

                conn.execute(
                    "UPDATE assignments SET status = ?, record_json = ? WHERE order_id = ?",
                    ("completed", record.model_dump_json(), order_id),
                )
                conn.commit()
                return record