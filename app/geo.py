import math
from typing import Dict, Tuple

EARTH_RADIUS_KM = 6371.0
AVERAGE_SPEED_KMH = 40.0
HANDLING_HOURS = 0.5

DEPOTS: Dict[str, Tuple[float, float]] = {
    "DEL": (28.6139, 77.2090),
    "BOM": (19.0760, 72.8777),
    "BLR": (12.9716, 77.5946),
    "HYD": (17.3850, 78.4867),
}


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Return great-circle distance in kilometers between two decimal-degree points."""
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    d_phi = math.radians(lat2 - lat1)
    d_lambda = math.radians(lon2 - lon1)

    a = (
        math.sin(d_phi / 2.0) ** 2
        + math.cos(phi1) * math.cos(phi2) * math.sin(d_lambda / 2.0) ** 2
    )
    c = 2.0 * math.atan2(math.sqrt(a), math.sqrt(1.0 - a))
    return EARTH_RADIUS_KM * c


def compute_trip_metrics(
    depot: str, pickup_lat: float, pickup_lon: float, drop_lat: float, drop_lon: float
) -> Tuple[float, float, float]:
    """Return (depot_to_pickup_km, total_distance_km, estimated_hours) for a depot."""
    depot_lat, depot_lon = DEPOTS[depot]
    depot_to_pickup = haversine_km(depot_lat, depot_lon, pickup_lat, pickup_lon)
    pickup_to_drop = haversine_km(pickup_lat, pickup_lon, drop_lat, drop_lon)
    total_distance = depot_to_pickup + pickup_to_drop
    estimated_hours = (total_distance / AVERAGE_SPEED_KMH) + HANDLING_HOURS
    return depot_to_pickup, total_distance, estimated_hours