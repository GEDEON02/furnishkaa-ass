Copy and paste this complete, polished `README.md` directly into your repository's `README.md` file:

```markdown
# Order Routing API

A lightweight, production-minded dispatch service built with **FastAPI**, **Pydantic**, and **SQLite** that matches delivery orders across four regional depots (`DEL`, `BOM`, `BLR`, `HYD`) to the optimal `(driver, truck)` pair—or explains clearly which operational rules blocked fulfillment.

---

## Quick Start

### 1. Setup & Run
```bash
python -m venv .venv

# Windows
.venv\Scripts\activate
# macOS / Linux
source .venv/bin/activate

pip install -r requirements.txt
uvicorn app.main:app --reload

```

* **API Base URL:** `http://127.0.0.1:8000`
* **Interactive Swagger UI:** `http://127.0.0.1:8000/docs`

### 2. Run Automated Tests

All 16 unit and integration tests run with a single command:

```bash
pytest -v

```

---

## Project Structure

```text
order-routing-api/
├── app/
│   ├── main.py          # FastAPI routes, HTTP status mapping, and batch endpoint
│   ├── routing.py       # 8 hard constraints, composite scoring, and failure diagnostics
│   ├── database.py      # SQLite persistence, RLock + BEGIN IMMEDIATE transactions, idempotency
│   ├── loader.py        # Defensive CSV ingestion with anomaly quarantine
│   ├── models.py        # Strict Pydantic v2 request/response schemas
│   └── geo.py           # Depot coordinates and Haversine trip metrics
├── data/                # Fleet and sample order CSV datasets
├── docs/                # Data dictionary
├── tests/               # Rule unit tests and end-to-end API tests
└── requirements.txt

```

---

## API Reference & Examples

| Method | Endpoint | Description |
| --- | --- | --- |
| `GET` | `/health` | Service status, fleet counts, and CSV ingestion warnings |
| `GET` | `/drivers?available_only=true` | List drivers (optional filter: on-duty, unassigned, `< 9.0h` driven) |
| `GET` | `/trucks?available_only=true` | List trucks (optional filter: `status=available` and unassigned) |
| `POST` | `/orders/route` | Route a single order (idempotent by `order_id`) |
| `POST` | `/orders/route-batch` | Prioritize and sequentially route a list of orders |
| `GET` | `/assignments` | List assignments (optional `?status=assigned|completed|cancelled`) |
| `GET` | `/assignments/{order_id}` | Retrieve a specific assignment |
| `DELETE` | `/assignments/{order_id}` | Cancel an active assignment and release both driver and truck |
| `POST` | `/assignments/{order_id}/complete` | Mark delivered, free resources, and log trip hours to the driver |
| `POST` | `/admin/reset` | Reload clean initial fleet state from `data/*.csv` |

### Route an Order (`POST /orders/route`)

```bash
curl -X POST [http://127.0.0.1:8000/orders/route](http://127.0.0.1:8000/orders/route) \
  -H "Content-Type: application/json" \
  -d '{
    "order_id": "ORD-501",
    "customer": "Customer 06",
    "pickup_lat": 19.0661,
    "pickup_lon": 72.7329,
    "drop_lat": 18.8044,
    "drop_lon": 73.3655,
    "weight_kg": 3568,
    "volume_m3": 15.4,
    "temp_controlled": false,
    "hazmat": false,
    "priority": "express"
  }'

```

**Success (`200 OK`):**

```json
{
  "order_id": "ORD-501",
  "customer": "Customer 06",
  "depot": "BOM",
  "driver": {
    "driver_id": "D022",
    "name": "Pradeep Naik",
    "licence_class": "LMV",
    "hazmat_certified": false,
    "depot": "BOM",
    "hours_driven_today": 1.5,
    "on_duty": true,
    "rating": 4.8,
    "assigned_order_id": "ORD-501"
  },
  "truck": {
    "truck_id": "T013",
    "type": "14ft",
    "capacity_kg": 4000.0,
    "capacity_m3": 22.0,
    "gvw_kg": 7000.0,
    "refrigerated": false,
    "hazmat_approved": true,
    "depot": "BOM",
    "status": "available",
    "assigned_order_id": "ORD-501"
  },
  "depot_to_pickup_km": 15.26,
  "distance_km": 87.98,
  "estimated_hours": 2.7,
  "score": 85.39,
  "reason": "Assigned truck T013 (14ft, 89.2% capacity fit) and driver D022 (Pradeep Naik, top-rated driver (4.8/5.0) prioritized for express order) from BOM depot (15.3 km from pickup); preserved hazmat-certified drivers, refrigerated fleet.",
  "status": "assigned",
  "idempotent_replay": false
}

```

**Unroutable Order (`422 Unprocessable Entity`):**

```json
{
  "order_id": "O0026",
  "routed": false,
  "reason": "No valid driver and truck pair satisfied all routing constraints.",
  "failed_rules": [
    {
      "rule": "RULE_2_CAPACITY",
      "detail": "Order requires 9000.0 kg and 30.0 m3, exceeding available truck capacity at DEL (max 7000.0 kg, 38.0 m3)."
    }
  ]
}

```

---

## Pair Selection & Scoring Rule

Every candidate `(depot, driver, truck)` tuple must first satisfy all **8 hard rules** (availability, weight/volume capacity, refrigeration, hazmat truck + driver certification, `HMV` licence for `gvw_kg > 7,500`, same-depot co-location, `<= 9.0h` daily driving limit, and pickup within `100 km` of depot).

Valid pairs are ranked on a **0–100 composite score** (tie-broken by shortest trip hours, then `driver_id` and `truck_id`):

| Component | Weight | Formula & Dispatch Rationale |
| --- | --- | --- |
| **Capacity Fit** | `0–40 pts` | $40 \times \max\left(\frac{\text{weight\_kg}}{\text{capacity\_kg}}, \frac{\text{volume\_m3}}{\text{capacity\_m3}}\right)$ — matches load to the tightest-fitting vehicle so `mini` vans handle small parcels instead of wasting `20ft` heavy trucks. |
| **Driver Alignment** | `0–30 pts` | **Express:** $30 \times \frac{\text{rating} - 1}{4}$ (sends top-rated drivers).<br>

<br>**Standard:** $15 \times \frac{\text{rating} - 1}{4} + 15 \times \frac{9 - \text{hours\_driven}}{9}$ (balances quality with remaining shift hours). |
| **Fleet Conservation** | `0–20 pts` | Starts at `20 pts`; deducts `-8` for using a hazmat truck on non-hazmat cargo, `-6` for a hazmat driver on non-hazmat cargo, and `-6` for a reefer on ambient cargo—preserving scarce specialized capacity. |
| **Depot Proximity** | `0–10 pts` | $10 \times \left(1 - \frac{\text{depot\_to\_pickup\_km}}{100}\right)$ — minimizes empty deadhead miles to pickup. |

---

## Production Design & Assumptions

* **Idempotent Retries:** Each assignment persists a SHA-256 fingerprint of the canonical order payload. Retrying `POST /orders/route` with the same `order_id` and identical fields returns `200 OK` (`idempotent_replay: true`) without double-booking. Reusing an `order_id` with modified fields returns `409 Conflict`.
* **Concurrency Safety:** A process-level `threading.RLock` paired with SQLite `BEGIN IMMEDIATE` transactions serializes candidate evaluation and resource reservation so simultaneous requests cannot claim the same driver or truck.
* **Batch Ordering (`POST /orders/route-batch`):** Orders are sorted before sequential routing by: (1) `express` before `standard`, (2) specialized requirements (`hazmat` / `temp_controlled`) first, and (3) descending `weight_kg` and `volume_m3` (bin-packing large loads before small parcels consume heavy trucks). Responses are returned in the caller's original request order.
* **Input Validation:** Strict Pydantic v2 constraints reject zero/negative weights or volumes, out-of-range coordinates, blank IDs, and unknown priorities with `422 Unprocessable Entity`.
* **Untrusted CSV Data Handling:**
* `trucks.csv`: `T004` and `T011` have `status=maintenance` and are excluded from routing.
* `drivers.csv`: `D001` and `D002` are `on_duty=false`; six drivers start at `8.5h` driven (unable to take any trip with `distance > 0` once `0.5h` handling is added); duplicate names (`Pradeep Kumar`, `Imran Yadav`, `Sunil Singh`, `Pradeep Naik`) are handled safely by keying strictly on `driver_id`.
* `orders.csv`: `O0026` (`9,000 kg`) exceeds max truck capacity (`7,000 kg`); `O0027` requires refrigeration + hazmat in `BOM` where no `HMV` + `hazmat_certified` driver exists; `O0028` has `0 kg` / `0 m3` (rejected on validation); `O0029` is a ~1,255 km HYD–DEL trip (`31.88h`, exceeding the `9.0h` cap); duplicate `O0001` is flagged on ingestion.


* **Restart Persistence & Assumptions:**
* Fleet state and assignments persist in a local SQLite database (`data/routing_state.db`, gitignored) so active assignments and accrued driver hours survive restarts.
* Completing an order (`POST /assignments/{order_id}/complete`) frees both the truck and the driver for subsequent dispatches while permanently adding `estimated_hours` to the driver's `hours_driven_today`.
* Orders do not specify a depot; all depots within `100 km` of pickup are evaluated.



---

## What I Would Do Next

* **Global Batch Optimization:** Replace greedy priority-sorted sequential dispatch in `/orders/route-batch` with min-cost bipartite matching / MILP (e.g., OR-Tools) to maximize total fleet utilization across the whole batch.
* **Road-Network Distance & ETAs:** Integrate OSRM or Google Routes API for turn-by-turn road distances and traffic-aware travel times instead of straight-line Haversine distance at a constant 40 km/h.
* **Multi-Stop Consolidation:** Allow vehicles with spare weight and volume capacity to combine nearby same-corridor deliveries into milk runs.
* **Horizontal Scaling:** Move from SQLite to PostgreSQL (`SELECT ... FOR UPDATE SKIP LOCKED`) to support multi-worker API deployments.

```
