from dataclasses import dataclass
from typing import Dict, List, Optional, Set, Tuple
from app.geo import DEPOTS, compute_trip_metrics, haversine_km
from app.models import (
    AssignmentRecord,
    Driver,
    OrderRequest,
    RouteFailureResponse,
    RuleFailure,
    Truck,
)

MAX_DAILY_DRIVING_HOURS = 9.0
MAX_PICKUP_RADIUS_KM = 100.0
HMV_GVW_THRESHOLD_KG = 7500.0


@dataclass
class CandidateMatch:
    depot: str
    driver: Driver
    truck: Truck
    depot_to_pickup_km: float
    distance_km: float
    estimated_hours: float
    score: float
    reason: str


def _score_candidate(
    order: OrderRequest,
    depot: str,
    driver: Driver,
    truck: Truck,
    depot_to_pickup_km: float,
) -> Tuple[float, str]:
    """Score a valid (depot, driver, truck) pair on a 0-100 scale and explain why."""
    # 1. Capacity right-sizing (0-40 pts): avoid wasting large trucks on small orders
    weight_util = order.weight_kg / truck.capacity_kg
    vol_util = order.volume_m3 / truck.capacity_m3
    dominant_util = min(1.0, max(weight_util, vol_util))
    capacity_score = 40.0 * dominant_util

    # 2. Driver rating & workload alignment (0-30 pts)
    norm_rating = (driver.rating - 1.0) / 4.0
    remaining_ratio = max(0.0, (MAX_DAILY_DRIVING_HOURS - driver.hours_driven_today) / MAX_DAILY_DRIVING_HOURS)
    if order.priority == "express":
        driver_score = 30.0 * norm_rating
    else:
        driver_score = (15.0 * norm_rating) + (15.0 * remaining_ratio)

    # 3. Specialized resource conservation (0-20 pts)
    conservation_score = 20.0
    preserved_notes: List[str] = []
    if truck.hazmat_approved and not order.hazmat:
        conservation_score -= 8.0
    elif not truck.hazmat_approved and not order.hazmat:
        preserved_notes.append("hazmat truck capacity")

    if driver.hazmat_certified and not order.hazmat:
        conservation_score -= 6.0
    elif not driver.hazmat_certified and not order.hazmat:
        preserved_notes.append("hazmat-certified drivers")

    if truck.refrigerated and not order.temp_controlled:
        conservation_score -= 6.0
    elif not truck.refrigerated and not order.temp_controlled:
        preserved_notes.append("refrigerated fleet")

    # 4. Depot proximity / deadhead minimization (0-10 pts)
    proximity_score = 10.0 * max(0.0, 1.0 - (depot_to_pickup_km / MAX_PICKUP_RADIUS_KM))

    total_score = round(capacity_score + driver_score + conservation_score + proximity_score, 2)

    # Build human-readable justification for dispatchers
    util_pct = round(dominant_util * 100, 1)
    priority_note = (
        f"top-rated driver ({driver.rating:.1f}/5.0) prioritized for express order"
        if order.priority == "express"
        else f"driver rating {driver.rating:.1f}/5.0 with {driver.hours_driven_today:.1f}h driven today"
    )
    conservation_note = (
        f"; preserved {', '.join(preserved_notes)}"
        if preserved_notes
        else "; matched specialized equipment requirements"
    )
    reason = (
        f"Assigned truck {truck.truck_id} ({truck.type}, {util_pct}% capacity fit) and "
        f"driver {driver.driver_id} ({driver.name}, {priority_note}) from {depot} depot "
        f"({depot_to_pickup_km:.1f} km from pickup){conservation_note}."
    )
    return total_score, reason


def _diagnose_failures(
    order: OrderRequest,
    drivers: List[Driver],
    trucks: List[Truck],
    eligible_depots: List[Tuple[str, float]],
) -> List[RuleFailure]:
    """Identify which hard rules blocked routing when no valid pair exists."""
    triggered: Dict[str, str] = {}

    for depot, d_pickup in eligible_depots:
        _, total_dist, est_hours = compute_trip_metrics(
            depot, order.pickup_lat, order.pickup_lon, order.drop_lat, order.drop_lon
        )
        depot_trucks = [t for t in trucks if t.depot == depot]
        depot_drivers = [d for d in drivers if d.depot == depot]

        avail_trucks = [
            t for t in depot_trucks if t.status == "available" and t.assigned_order_id is None
        ]
        avail_drivers = [
            d for d in depot_drivers if d.on_duty and d.assigned_order_id is None
        ]

        if not avail_trucks:
            triggered.setdefault(
                "RULE_1_TRUCK_AVAILABILITY",
                f"No available unassigned trucks at depot {depot}.",
            )
            continue
        if not avail_drivers:
            triggered.setdefault(
                "RULE_1_DRIVER_AVAILABILITY",
                f"No on-duty unassigned drivers at depot {depot}.",
            )
            continue

        cap_trucks = [
            t
            for t in avail_trucks
            if t.capacity_kg >= order.weight_kg and t.capacity_m3 >= order.volume_m3
        ]
        if not cap_trucks:
            max_kg = max(t.capacity_kg for t in avail_trucks)
            max_m3 = max(t.capacity_m3 for t in avail_trucks)
            triggered.setdefault(
                "RULE_2_CAPACITY",
                f"Order requires {order.weight_kg} kg and {order.volume_m3} m3, exceeding available truck capacity at {depot} (max {max_kg} kg, {max_m3} m3).",
            )
            continue

        temp_trucks = [t for t in cap_trucks if not order.temp_controlled or t.refrigerated]
        if not temp_trucks:
            triggered.setdefault(
                "RULE_3_TEMPERATURE_CONTROL",
                f"Order requires refrigeration, but no available capacity-valid truck at {depot} is refrigerated.",
            )
            continue

        haz_trucks = [t for t in temp_trucks if not order.hazmat or t.hazmat_approved]
        if not haz_trucks:
            triggered.setdefault(
                "RULE_4_HAZMAT_TRUCK",
                f"Order is hazmat, but no available refrigerated/capacity-valid truck at {depot} is hazmat_approved.",
            )
            continue

        haz_drivers = [d for d in avail_drivers if not order.hazmat or d.hazmat_certified]
        if not haz_drivers:
            triggered.setdefault(
                "RULE_4_HAZMAT_DRIVER",
                f"Order is hazmat, but no on-duty unassigned driver at {depot} is hazmat_certified.",
            )
            continue

        # Check Rule 5 (HMV licence for GVW > 7,500 kg) combined with eligible drivers
        hmv_valid_pairs: List[Tuple[Driver, Truck]] = []
        for truck in haz_trucks:
            for driver in haz_drivers:
                if truck.gvw_kg > HMV_GVW_THRESHOLD_KG and driver.licence_class != "HMV":
                    continue
                hmv_valid_pairs.append((driver, truck))

        if not hmv_valid_pairs:
            triggered.setdefault(
                "RULE_5_HMV_LICENCE",
                f"Qualifying trucks at {depot} exceed {HMV_GVW_THRESHOLD_KG:.0f} kg GVW and require an HMV-licensed (and hazmat-certified, if hazmat) driver, none of whom are available at {depot}.",
            )
            continue

        # Check Rule 7 (9-hour daily limit)
        min_hours_driven = min(d.hours_driven_today for d, _ in hmv_valid_pairs)
        triggered.setdefault(
            "RULE_7_MAX_DRIVING_HOURS",
            f"Estimated trip takes {est_hours:.2f}h ({total_dist:.1f} km), pushing every eligible driver at {depot} (lowest already driven: {min_hours_driven:.1f}h) over the {MAX_DAILY_DRIVING_HOURS:.1f}h daily limit.",
        )

    return [RuleFailure(rule=k, detail=v) for k, v in triggered.items()]


def route_single_order(
    order: OrderRequest,
    drivers: List[Driver],
    trucks: List[Truck],
) -> Tuple[Optional[AssignmentRecord], Optional[RouteFailureResponse]]:
    """Evaluate all 8 hard rules and return either the highest-scoring AssignmentRecord or a structured RouteFailureResponse."""
    # Rule 8: Pickup must be within 100 km of at least one depot
    depot_distances: List[Tuple[str, float]] = []
    for depot, (dlat, dlon) in DEPOTS.items():
        dist = haversine_km(dlat, dlon, order.pickup_lat, order.pickup_lon)
        depot_distances.append((depot, dist))

    depot_distances.sort(key=lambda item: item[1])
    eligible_depots = [(d, dist) for d, dist in depot_distances if dist <= MAX_PICKUP_RADIUS_KM]

    if not eligible_depots:
        nearest_depot, nearest_dist = depot_distances[0]
        return None, RouteFailureResponse(
            order_id=order.order_id,
            routed=False,
            reason=f"Pickup location is outside the {MAX_PICKUP_RADIUS_KM:.0f} km service radius of all depots.",
            failed_rules=[
                RuleFailure(
                    rule="RULE_8_PICKUP_RADIUS",
                    detail=f"Nearest depot is {nearest_depot} at {nearest_dist:.2f} km (limit is {MAX_PICKUP_RADIUS_KM:.0f} km).",
                )
            ],
        )

    valid_candidates: List[CandidateMatch] = []

    for depot, depot_to_pickup_km in eligible_depots:
        _, total_distance_km, estimated_hours = compute_trip_metrics(
            depot, order.pickup_lat, order.pickup_lon, order.drop_lat, order.drop_lon
        )

        # Rule 6: Co-located drivers and trucks at the same depot
        # Rule 1: Truck available & unassigned; Driver on_duty & unassigned
        depot_trucks = [
            t
            for t in trucks
            if t.depot == depot and t.status == "available" and t.assigned_order_id is None
        ]
        depot_drivers = [
            d
            for d in drivers
            if d.depot == depot and d.on_duty and d.assigned_order_id is None
        ]

        for truck in depot_trucks:
            # Rule 2: Weight and volume capacity
            if truck.capacity_kg < order.weight_kg or truck.capacity_m3 < order.volume_m3:
                continue
            # Rule 3: Refrigeration requirement
            if order.temp_controlled and not truck.refrigerated:
                continue
            # Rule 4 (truck): Hazmat approval
            if order.hazmat and not truck.hazmat_approved:
                continue

            for driver in depot_drivers:
                # Rule 4 (driver): Hazmat certification
                if order.hazmat and not driver.hazmat_certified:
                    continue
                # Rule 5: HMV licence required if truck GVW > 7,500 kg
                if truck.gvw_kg > HMV_GVW_THRESHOLD_KG and driver.licence_class != "HMV":
                    continue
                # Rule 7: Total daily driving hours <= 9.0
                if driver.hours_driven_today + estimated_hours > MAX_DAILY_DRIVING_HOURS:
                    continue

                score, reason = _score_candidate(
                    order=order,
                    depot=depot,
                    driver=driver,
                    truck=truck,
                    depot_to_pickup_km=depot_to_pickup_km,
                )
                valid_candidates.append(
                    CandidateMatch(
                        depot=depot,
                        driver=driver,
                        truck=truck,
                        depot_to_pickup_km=round(depot_to_pickup_km, 2),
                        distance_km=round(total_distance_km, 2),
                        estimated_hours=round(estimated_hours, 2),
                        score=score,
                        reason=reason,
                    )
                )

    if not valid_candidates:
        failures = _diagnose_failures(order, drivers, trucks, eligible_depots)
        return None, RouteFailureResponse(
            order_id=order.order_id,
            routed=False,
            reason="No valid driver and truck pair satisfied all routing constraints.",
            failed_rules=failures,
        )

    # Sort best first: highest score, then shortest trip duration, then deterministic ID tie-breakers
    valid_candidates.sort(
        key=lambda c: (-c.score, c.estimated_hours, c.driver.driver_id, c.truck.truck_id)
    )
    best = valid_candidates[0]

    assigned_driver = best.driver.model_copy(update={"assigned_order_id": order.order_id})
    assigned_truck = best.truck.model_copy(update={"assigned_order_id": order.order_id})

    assignment = AssignmentRecord(
        order_id=order.order_id,
        customer=order.customer,
        depot=best.depot,
        driver=assigned_driver,
        truck=assigned_truck,
        depot_to_pickup_km=best.depot_to_pickup_km,
        distance_km=best.distance_km,
        estimated_hours=best.estimated_hours,
        score=best.score,
        reason=best.reason,
        status="assigned",
        idempotent_replay=False,
    )
    return assignment, None