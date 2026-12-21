"""City defaults, Haversine distance, and deterministic delivery ETA calculation."""

from __future__ import annotations

import math

CITY_COORDINATES: dict[str, tuple[float, float]] = {
    "Bengaluru": (12.9716, 77.5946),
    "Chennai": (13.0827, 80.2707),
    "Delhi": (28.6139, 77.2090),
    "Hyderabad": (17.3850, 78.4867),
    "Mumbai": (19.0760, 72.8777),
    "Pune": (18.5204, 73.8567),
}

_CITY_LOOKUP = {name.lower(): name for name in CITY_COORDINATES}
_EARTH_RADIUS_KM = 6371.0
# Realistic urban delivery speed ~17 km/h => ~3.5 min/km, minimum 5 min pickup/handover.
_MINUTES_PER_KM = 3.5
_MIN_TRAVEL_MINUTES = 5


def canonicalize_city(city: str) -> str:
    """Return canonical city casing for known Twiggy cities, else trimmed input."""
    cleaned = city.strip()
    if not cleaned:
        raise ValueError("City cannot be empty.")
    return _CITY_LOOKUP.get(cleaned.lower(), cleaned)


def default_coords_for_city(city: str) -> tuple[float, float]:
    """Return default representative coordinates for a city."""
    canonical = canonicalize_city(city)
    if canonical in CITY_COORDINATES:
        return CITY_COORDINATES[canonical]
    return CITY_COORDINATES["Bengaluru"]


def haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    """Compute great-circle distance in kilometers between two coordinates."""
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    d_phi = math.radians(lat2 - lat1)
    d_lambda = math.radians(lng2 - lng1)
    a = (
        math.sin(d_phi / 2) ** 2
        + math.cos(phi1) * math.cos(phi2) * math.sin(d_lambda / 2) ** 2
    )
    c = 2 * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - a)))
    return round(_EARTH_RADIUS_KM * c, 2)


def estimate_travel_minutes(
    restaurant_lat: float,
    restaurant_lng: float,
    user_lat: float,
    user_lng: float,
) -> tuple[float, int]:
    """Return (distance_km, travel_minutes) between restaurant and delivery address."""
    dist_km = haversine_km(restaurant_lat, restaurant_lng, user_lat, user_lng)
    travel_minutes = max(_MIN_TRAVEL_MINUTES, round(dist_km * _MINUTES_PER_KM))
    return dist_km, int(travel_minutes)


def calculate_eta_minutes(
    prep_minutes: int,
    restaurant_lat: float,
    restaurant_lng: float,
    user_lat: float,
    user_lng: float,
) -> tuple[float, int, int]:
    """Return (distance_km, travel_minutes, total_eta_minutes)."""
    dist_km, travel_minutes = estimate_travel_minutes(
        restaurant_lat, restaurant_lng, user_lat, user_lng
    )
    return dist_km, travel_minutes, int(prep_minutes) + travel_minutes
