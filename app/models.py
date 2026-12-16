from typing import List, Literal, Optional
from pydantic import BaseModel, Field, field_validator


class Driver(BaseModel):
    driver_id: str
    name: str
    licence_class: Literal["LMV", "HMV"]
    hazmat_certified: bool
    depot: Literal["DEL", "BOM", "BLR", "HYD"]
    hours_driven_today: float = Field(ge=0.0)
    on_duty: bool
    rating: float = Field(ge=1.0, le=5.0)
    assigned_order_id: Optional[str] = None


class Truck(BaseModel):
    truck_id: str
    type: str
    capacity_kg: float = Field(gt=0.0)
    capacity_m3: float = Field(gt=0.0)
    gvw_kg: float = Field(gt=0.0)
    refrigerated: bool
    hazmat_approved: bool
    depot: Literal["DEL", "BOM", "BLR", "HYD"]
    status: Literal["available", "maintenance"]
    assigned_order_id: Optional[str] = None


class OrderRequest(BaseModel):
    order_id: str = Field(min_length=1, max_length=64)
    customer: str = Field(default="Unknown", min_length=1, max_length=128)
    pickup_lat: float = Field(ge=-90.0, le=90.0)
    pickup_lon: float = Field(ge=-180.0, le=180.0)
    drop_lat: float = Field(ge=-90.0, le=90.0)
    drop_lon: float = Field(ge=-180.0, le=180.0)
    weight_kg: float = Field(gt=0.0, description="Cargo weight in kg (must be > 0)")
    volume_m3: float = Field(gt=0.0, description="Cargo volume in m3 (must be > 0)")
    temp_controlled: bool = False
    hazmat: bool = False
    priority: Literal["express", "standard"] = "standard"

    @field_validator("order_id", "customer")
    @classmethod
    def strip_non_empty(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Field must not be blank")
        return cleaned


class RuleFailure(BaseModel):
    rule: str
    detail: str


class AssignmentRecord(BaseModel):
    order_id: str
    customer: str
    depot: str
    driver: Driver
    truck: Truck
    depot_to_pickup_km: float
    distance_km: float
    estimated_hours: float
    score: float
    reason: str
    status: Literal["assigned", "completed", "cancelled"] = "assigned"
    idempotent_replay: bool = False


class RouteFailureResponse(BaseModel):
    order_id: str
    routed: bool = False
    reason: str
    failed_rules: List[RuleFailure]


class BatchItemResult(BaseModel):
    order_id: str
    routed: bool
    assignment: Optional[AssignmentRecord] = None
    failure: Optional[RouteFailureResponse] = None


class BatchRouteResponse(BaseModel):
    total: int
    routed_count: int
    failed_count: int
    results: List[BatchItemResult]