from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from fastapi.testclient import TestClient
from app.main import create_app

DATA_DIR = Path(__file__).resolve().parent.parent / "data"


def _build_client(tmp_path: Path) -> TestClient:
    app = create_app(
        db_path=tmp_path / "test_routing.db",
        drivers_csv=DATA_DIR / "drivers.csv",
        trucks_csv=DATA_DIR / "trucks.csv",
    )
    return TestClient(app)


def _sample_bom_order(order_id: str = "ORD-101", **overrides) -> dict:
    payload = {
        "order_id": order_id,
        "customer": "Mumbai Retail",
        "pickup_lat": 19.0800,
        "pickup_lon": 72.8800,
        "drop_lat": 19.1500,
        "drop_lon": 72.9100,
        "weight_kg": 450.0,
        "volume_m3": 2.2,
        "temp_controlled": False,
        "hazmat": False,
        "priority": "standard",
    }
    payload.update(overrides)
    return payload


def test_health_and_fleet_listing(tmp_path: Path):
    client = _build_client(tmp_path)

    health = client.get("/health")
    assert health.status_code == 200
    assert health.json()["drivers_total"] == 30
    assert health.json()["trucks_total"] == 32

    all_trucks = client.get("/trucks").json()
    avail_trucks = client.get("/trucks?available_only=true").json()
    # T004 and T011 are in maintenance
    assert len(all_trucks) == 32
    assert len(avail_trucks) == 30


def test_route_retry_idempotency_and_conflict(tmp_path: Path):
    client = _build_client(tmp_path)
    payload = _sample_bom_order("ORD-RETRY")

    first = client.post("/orders/route", json=payload)
    assert first.status_code == 200
    first_data = first.json()
    assert first_data["idempotent_replay"] is False

    # Retrying identical payload returns exact same assignment without booking a second pair
    second = client.post("/orders/route", json=payload)
    assert second.status_code == 200
    second_data = second.json()
    assert second_data["idempotent_replay"] is True
    assert second_data["driver"]["driver_id"] == first_data["driver"]["driver_id"]
    assert second_data["truck"]["truck_id"] == first_data["truck"]["truck_id"]
    assert len(client.get("/assignments").json()) == 1

    # Reusing order_id with modified weight returns 409 Conflict
    conflicting_payload = _sample_bom_order("ORD-RETRY", weight_kg=999.0)
    conflict = client.post("/orders/route", json=conflicting_payload)
    assert conflict.status_code == 409


def test_cancel_and_complete_lifecycle(tmp_path: Path):
    client = _build_client(tmp_path)
    payload = _sample_bom_order("ORD-LIFE")

    routed = client.post("/orders/route", json=payload).json()
    driver_id = routed["driver"]["driver_id"]
    truck_id = routed["truck"]["truck_id"]
    initial_hours = routed["driver"]["hours_driven_today"]
    trip_hours = routed["estimated_hours"]

    # Cancel frees both driver and truck without adding hours
    cancelled = client.delete("/assignments/ORD-LIFE")
    assert cancelled.status_code == 200
    assert cancelled.json()["status"] == "cancelled"

    drivers = {d["driver_id"]: d for d in client.get("/drivers").json()}
    trucks = {t["truck_id"]: t for t in client.get("/trucks").json()}
    assert drivers[driver_id]["assigned_order_id"] is None
    assert drivers[driver_id]["hours_driven_today"] == initial_hours
    assert trucks[truck_id]["assigned_order_id"] is None

    # Route another order and mark it complete -> adds trip hours to driver
    routed2 = client.post("/orders/route", json=_sample_bom_order("ORD-COMP")).json()
    d2_id = routed2["driver"]["driver_id"]
    d2_start = routed2["driver"]["hours_driven_today"]
    d2_trip = routed2["estimated_hours"]

    completed = client.post("/assignments/ORD-COMP/complete")
    assert completed.status_code == 200
    assert completed.json()["status"] == "completed"

    drivers_after = {d["driver_id"]: d for d in client.get("/drivers").json()}
    assert drivers_after[d2_id]["assigned_order_id"] is None
    assert drivers_after[d2_id]["hours_driven_today"] == round(d2_start + d2_trip, 2)


def test_batch_prioritizes_express_over_standard(tmp_path: Path):
    client = _build_client(tmp_path)
    # Standard order sent first in array, Express order sent second
    batch = [
        _sample_bom_order("ORD-STD", priority="standard", weight_kg=400.0, volume_m3=2.0),
        _sample_bom_order("ORD-EXP", priority="express", weight_kg=400.0, volume_m3=2.0),
    ]
    res = client.post("/orders/route-batch", json=batch)
    assert res.status_code == 200
    body = res.json()
    assert body["routed_count"] == 2

    by_id = {item["order_id"]: item["assignment"] for item in body["results"]}
    # Express order should have claimed BOM's highest-rated eligible driver (D022, rating 4.8)
    assert by_id["ORD-EXP"]["driver"]["driver_id"] == "D022"
    assert by_id["ORD-STD"]["driver"]["driver_id"] != "D022"


def test_bad_input_and_unroutable_order_responses(tmp_path: Path):
    client = _build_client(tmp_path)

    # Zero weight -> Pydantic 422 validation error
    bad_weight = client.post("/orders/route", json=_sample_bom_order("ORD-BAD", weight_kg=0))
    assert bad_weight.status_code == 422

    # Unknown priority -> Pydantic 422 validation error
    bad_prio = client.post("/orders/route", json=_sample_bom_order("ORD-PRIO", priority="urgent"))
    assert bad_prio.status_code == 422

    # Overweight order (9000 kg) -> Structured 422 failure explaining RULE_2_CAPACITY
    overweight = client.post("/orders/route", json=_sample_bom_order("ORD-HEAVY", weight_kg=9000))
    assert overweight.status_code == 422
    assert overweight.json()["routed"] is False
    assert overweight.json()["failed_rules"][0]["rule"] == "RULE_2_CAPACITY"


def test_concurrent_requests_never_double_book_resources(tmp_path: Path):
    client = _build_client(tmp_path)
    orders = [_sample_bom_order(f"CONC-{i}") for i in range(6)]

    def send_order(payload: dict):
        return client.post("/orders/route", json=payload)

    with ThreadPoolExecutor(max_workers=6) as pool:
        responses = list(pool.map(send_order, orders))

    assigned_drivers = []
    assigned_trucks = []
    for resp in responses:
        if resp.status_code == 200:
            data = resp.json()
            assigned_drivers.append(data["driver"]["driver_id"])
            assigned_trucks.append(data["truck"]["truck_id"])

    # Every routed order must receive a distinct driver and distinct truck
    assert len(assigned_drivers) == len(set(assigned_drivers))
    assert len(assigned_trucks) == len(set(assigned_trucks))


def test_state_persists_across_app_restart(tmp_path: Path):
    db_file = tmp_path / "persistent.db"
    app1 = create_app(
        db_path=db_file,
        drivers_csv=DATA_DIR / "drivers.csv",
        trucks_csv=DATA_DIR / "trucks.csv",
    )
    client1 = TestClient(app1)
    res = client1.post("/orders/route", json=_sample_bom_order("ORD-PERSIST"))
    assert res.status_code == 200

    # Simulate service restart with a brand-new FastAPI instance pointing at same SQLite DB
    app2 = create_app(
        db_path=db_file,
        drivers_csv=DATA_DIR / "drivers.csv",
        trucks_csv=DATA_DIR / "trucks.csv",
    )
    client2 = TestClient(app2)
    fetched = client2.get("/assignments/ORD-PERSIST")
    assert fetched.status_code == 200
    assert fetched.json()["order_id"] == "ORD-PERSIST"