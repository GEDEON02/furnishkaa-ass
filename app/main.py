import os
from pathlib import Path
from typing import List, Optional
from fastapi import FastAPI, HTTPException, Query, status
from fastapi.responses import JSONResponse
from app.database import (
    ConflictError,
    InvalidStateTransitionError,
    NotFoundError,
    RoutingStore,
)
from app.models import (
    AssignmentRecord,
    BatchRouteResponse,
    Driver,
    OrderRequest,
    Truck,
)

BASE_DIR = Path(__file__).resolve().parent.parent
DEFAULT_DB_PATH = Path(os.getenv("ROUTING_DB_PATH", str(BASE_DIR / "data" / "routing_state.db")))
DRIVERS_CSV = Path(os.getenv("DRIVERS_CSV_PATH", str(BASE_DIR / "data" / "drivers.csv")))
TRUCKS_CSV = Path(os.getenv("TRUCKS_CSV_PATH", str(BASE_DIR / "data" / "trucks.csv")))


def create_app(
    db_path: Path = DEFAULT_DB_PATH,
    drivers_csv: Path = DRIVERS_CSV,
    trucks_csv: Path = TRUCKS_CSV,
) -> FastAPI:
    app = FastAPI(
        title="Order Routing API",
        description="Assigns delivery orders to the optimal valid driver and truck pair.",
        version="1.0.0",
    )
    store = RoutingStore(db_path=db_path, drivers_csv=drivers_csv, trucks_csv=trucks_csv)
    app.state.store = store

    @app.get("/health")
    def health() -> dict:
        return {
            "status": "ok",
            "drivers_total": len(store.list_drivers()),
            "trucks_total": len(store.list_trucks()),
            "csv_warnings": store.csv_warnings,
        }

    @app.get("/drivers", response_model=List[Driver])
    def get_drivers(
        available_only: bool = Query(
            default=False,
            description="When true, return only on-duty, unassigned drivers under the 9h driving limit.",
        )
    ) -> List[Driver]:
        return store.list_drivers(available_only=available_only)

    @app.get("/trucks", response_model=List[Truck])
    def get_trucks(
        available_only: bool = Query(
            default=False,
            description="When true, return only trucks with status='available' and no open order.",
        )
    ) -> List[Truck]:
        return store.list_trucks(available_only=available_only)

    @app.post("/orders/route")
    def route_order(order: OrderRequest):
        try:
            assignment, failure = store.route_order(order)
        except ConflictError as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc

        if failure is not None:
            return JSONResponse(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                content=failure.model_dump(),
            )
        assert assignment is not None
        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content=assignment.model_dump(),
        )

    @app.post("/orders/route-batch", response_model=BatchRouteResponse)
    def route_batch(orders: List[OrderRequest]) -> BatchRouteResponse:
        if not orders:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Batch must contain at least one order.",
            )
        return store.route_batch(orders)

    @app.get("/assignments", response_model=List[AssignmentRecord])
    def get_assignments(
        status_filter: Optional[str] = Query(
            default=None,
            alias="status",
            description="Optional filter: assigned, completed, or cancelled.",
        )
    ) -> List[AssignmentRecord]:
        return store.list_assignments(status=status_filter)

    @app.get("/assignments/{order_id}", response_model=AssignmentRecord)
    def get_assignment(order_id: str) -> AssignmentRecord:
        try:
            return store.get_assignment(order_id)
        except NotFoundError as exc:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc

    @app.delete("/assignments/{order_id}", response_model=AssignmentRecord)
    def cancel_assignment(order_id: str) -> AssignmentRecord:
        try:
            return store.cancel_assignment(order_id)
        except NotFoundError as exc:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
        except InvalidStateTransitionError as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc

    @app.post("/assignments/{order_id}/complete", response_model=AssignmentRecord)
    def complete_assignment(order_id: str) -> AssignmentRecord:
        try:
            return store.complete_assignment(order_id)
        except NotFoundError as exc:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
        except InvalidStateTransitionError as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc

    @app.post("/admin/reset")
    def reset_fleet_state() -> dict:
        store.reset_state()
        return {"status": "reset", "message": "Fleet state reloaded from CSV files."}

    return app


app = create_app()