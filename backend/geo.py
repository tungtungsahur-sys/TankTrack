"""Geospatial utilities, BWSSB distance-slab tariffs, and 500m Split-Tanker pool matching."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

EARTH_RADIUS_KM = 6371.0
SPLIT_TANKER_RADIUS_METERS = 500.0
SOURCE_GEOFENCE_METERS = 50.0
DELIVERY_GEOFENCE_METERS = 30.0


@dataclass(frozen=True)
class WaterSource:
    """Authorized filling station (borewell, Cauvery station, or tertiary STP)."""

    source_id: str
    name: str
    locality: str
    station_type: str  # "borewell" | "cauvery" | "stp"
    water_type: str  # "potable" | "stp"
    lat: float
    lon: float
    tds_ppm: int
    daily_cap_kl: int
    verified: bool = True


@dataclass(frozen=True)
class LocalityProfile:
    """Bengaluru ward/locality profile with default RWA coordinates and water sources."""

    locality: str
    ward: str
    rwa_name: str
    lat: float
    lon: float
    potable_source_id: str
    stp_source_id: str


WATER_SOURCES: Dict[str, WaterSource] = {
    "BLR-042": WaterSource(
        source_id="BLR-042",
        name="Borewell #BLR-042 (Sarjapur Rd)",
        locality="Bellandur",
        station_type="borewell",
        water_type="potable",
        lat=12.9056,
        lon=77.6612,
        tds_ppm=240,
        daily_cap_kl=180,
    ),
    "STP-150": WaterSource(
        source_id="STP-150",
        name="Bellandur Tertiary STP #STP-150",
        locality="Bellandur",
        station_type="stp",
        water_type="stp",
        lat=12.9362,
        lon=77.6685,
        tds_ppm=420,
        daily_cap_kl=240,
    ),
    "WFD-118": WaterSource(
        source_id="WFD-118",
        name="Borewell #WFD-118 (ITPL Main Rd)",
        locality="Whitefield",
        station_type="borewell",
        water_type="potable",
        lat=12.9895,
        lon=77.7215,
        tds_ppm=265,
        daily_cap_kl=160,
    ),
    "STP-084": WaterSource(
        source_id="STP-084",
        name="Whitefield Recycled STP #STP-084",
        locality="Whitefield",
        station_type="stp",
        water_type="stp",
        lat=12.9610,
        lon=77.7350,
        tds_ppm=410,
        daily_cap_kl=200,
    ),
    "IND-04": WaterSource(
        source_id="IND-04",
        name="Cauvery Filling Stn #IND-04",
        locality="Indiranagar",
        station_type="cauvery",
        water_type="potable",
        lat=12.9642,
        lon=77.6305,
        tds_ppm=185,
        daily_cap_kl=220,
    ),
    "STP-080": WaterSource(
        source_id="STP-080",
        name="Indiranagar Reuse Plant #STP-080",
        locality="Indiranagar",
        station_type="stp",
        water_type="stp",
        lat=12.9712,
        lon=77.6518,
        tds_ppm=390,
        daily_cap_kl=150,
    ),
    "RRN-019": WaterSource(
        source_id="RRN-019",
        name="Borewell #RRN-019 (Kenchenahalli)",
        locality="RR Nagar",
        station_type="borewell",
        water_type="potable",
        lat=12.9310,
        lon=77.4980,
        tds_ppm=250,
        daily_cap_kl=140,
    ),
    "STP-160": WaterSource(
        source_id="STP-160",
        name="Vrishabhavathi Tertiary STP #STP-160",
        locality="RR Nagar",
        station_type="stp",
        water_type="stp",
        lat=12.9285,
        lon=77.5355,
        tds_ppm=430,
        daily_cap_kl=190,
    ),
}


LOCALITIES: Dict[str, LocalityProfile] = {
    "Bellandur": LocalityProfile(
        locality="Bellandur",
        ward="Ward 150",
        rwa_name="Prestige Lakeside RWA • Bellandur",
        lat=12.9279,
        lon=77.6762,
        potable_source_id="BLR-042",
        stp_source_id="STP-150",
    ),
    "Whitefield": LocalityProfile(
        locality="Whitefield",
        ward="Ward 84",
        rwa_name="Brigade Cosmopolis RWA • Whitefield",
        lat=12.9698,
        lon=77.7499,
        potable_source_id="WFD-118",
        stp_source_id="STP-084",
    ),
    "Indiranagar": LocalityProfile(
        locality="Indiranagar",
        ward="Ward 80",
        rwa_name="Defence Colony RWA • Indiranagar",
        lat=12.9784,
        lon=77.6408,
        potable_source_id="IND-04",
        stp_source_id="STP-080",
    ),
    "RR Nagar": LocalityProfile(
        locality="RR Nagar",
        ward="Ward 160",
        rwa_name="Ideal Homes RWA • RR Nagar",
        lat=12.9141,
        lon=77.5197,
        potable_source_id="RRN-019",
        stp_source_id="STP-160",
    ),
}

BASE_WATER_TARIFF_INR: Dict[int, int] = {
    3000: 450,
    6000: 700,
    12000: 1250,
}


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Compute great-circle Haversine distance in kilometers."""
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    d_phi = math.radians(lat2 - lat1)
    d_lambda = math.radians(lon2 - lon1)

    a = (
        math.sin(d_phi / 2.0) ** 2
        + math.cos(phi1) * math.cos(phi2) * math.sin(d_lambda / 2.0) ** 2
    )
    c = 2.0 * math.asin(min(1.0, math.sqrt(a)))
    return EARTH_RADIUS_KM * c


def haversine_meters(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Compute great-circle Haversine distance in meters."""
    return haversine_km(lat1, lon1, lat2, lon2) * 1000.0


def is_within_geofence(
    lat: float,
    lon: float,
    center_lat: float,
    center_lon: float,
    radius_meters: float,
) -> Tuple[bool, float]:
    """Return whether (lat, lon) lies within radius_meters of center and the exact distance."""
    dist_m = haversine_meters(lat, lon, center_lat, center_lon)
    return dist_m <= radius_meters, round(dist_m, 2)


def get_locality_profile(locality: str) -> LocalityProfile:
    """Resolve a Bengaluru locality name (case-insensitive) to its LocalityProfile."""
    for key, profile in LOCALITIES.items():
        if key.lower() == locality.strip().lower():
            return profile
    raise ValueError(
        f"Unsupported locality '{locality}'. Expected one of: {', '.join(LOCALITIES.keys())}"
    )


def get_source_for_locality(locality: str, water_type: str = "potable") -> WaterSource:
    """Return the assigned authorized borewell/Cauvery or STP source for a locality."""
    profile = get_locality_profile(locality)
    normalized_type = water_type.strip().lower()
    if normalized_type not in ("potable", "stp"):
        raise ValueError("water_type must be 'potable' or 'stp'")
    source_id = (
        profile.potable_source_id if normalized_type == "potable" else profile.stp_source_id
    )
    return WATER_SOURCES[source_id]


def resolve_distance_slab(distance_km: float) -> Tuple[str, int]:
    """Map Haversine haul distance (km) to the regulated BWSSB distance-slab fee (INR)."""
    if distance_km <= 2.0:
        return "0-2 km slab", 100
    if distance_km <= 5.0:
        return "2-5 km slab", 150
    if distance_km <= 10.0:
        return "5-10 km slab", 250
    extra_km = max(0.0, distance_km - 10.0)
    return "10+ km slab", 250 + round(extra_km * 30)


def calculate_bwssb_tariff(
    locality: str,
    capacity_liters: int,
    water_type: str = "potable",
    dest_lat: Optional[float] = None,
    dest_lon: Optional[float] = None,
) -> Dict[str, Any]:
    """Calculate dynamic BWSSB regulated tariff from Haversine source-to-sump distance."""
    if capacity_liters not in BASE_WATER_TARIFF_INR:
        raise ValueError("capacity_liters must be 3000, 6000, or 12000")

    profile = get_locality_profile(locality)
    source = get_source_for_locality(locality, water_type)
    target_lat = dest_lat if dest_lat is not None else profile.lat
    target_lon = dest_lon if dest_lon is not None else profile.lon

    distance_km = round(haversine_km(source.lat, source.lon, target_lat, target_lon), 2)
    slab_label, distance_fee = resolve_distance_slab(distance_km)
    base_tariff = BASE_WATER_TARIFF_INR[capacity_liters]
    potable_total = base_tariff + distance_fee

    if source.water_type == "stp":
        # Tertiary-treated STP greywater receives a regulated 48% circular-reuse discount
        total_fare = round(potable_total * 0.52)
        stp_discount = potable_total - total_fare
    else:
        total_fare = potable_total
        stp_discount = 0

    eta_mins = max(12, round(10 + distance_km * 5.5))

    return {
        "locality": profile.locality,
        "ward": profile.ward,
        "rwa_name": profile.rwa_name,
        "water_type": source.water_type,
        "capacity_liters": capacity_liters,
        "source_id": source.source_id,
        "source_name": source.name,
        "source_lat": source.lat,
        "source_lon": source.lon,
        "dest_lat": target_lat,
        "dest_lon": target_lon,
        "tds_ppm": source.tds_ppm,
        "distance_km": distance_km,
        "distance_slab": slab_label,
        "water_tariff_inr": base_tariff,
        "distance_slab_fee_inr": distance_fee,
        "stp_discount_inr": stp_discount,
        "total_fare_inr": total_fare,
        "estimated_eta_mins": eta_mins,
    }


def compute_proportional_pool_share(
    total_tanker_fare_inr: int,
    requested_liters: int,
    total_tanker_capacity_liters: int,
) -> int:
    """Compute proportional cost allocation Share_i = Fare_total * (q_i / sum(q_k))."""
    if total_tanker_capacity_liters <= 0:
        raise ValueError("total_tanker_capacity_liters must be positive")
    return round(total_tanker_fare_inr * (requested_liters / total_tanker_capacity_liters))


def find_split_tanker_matches(
    req_lat: float,
    req_lon: float,
    water_type: str,
    requested_liters: int,
    candidate_trips: List[Dict[str, Any]],
    radius_meters: float = SPLIT_TANKER_RADIUS_METERS,
) -> List[Dict[str, Any]]:
    """Find open partial-load tanker trips within 500m Haversine radius in the same quality tier."""
    normalized_type = water_type.strip().lower()
    matches: List[Dict[str, Any]] = []

    for trip in candidate_trips:
        if not trip.get("is_pool_open"):
            continue
        if trip.get("water_type", "").lower() != normalized_type:
            continue
        remaining = int(trip.get("remaining_pool_liters") or 0)
        if remaining < requested_liters:
            continue

        dist_m = haversine_meters(req_lat, req_lon, float(trip["lat"]), float(trip["lon"]))
        if dist_m <= radius_meters:
            tanker_cap = int(trip.get("tanker_capacity_liters") or trip.get("capacity_liters") or 6000)
            full_fare = int(trip.get("full_tanker_fare_inr") or trip.get("fare_inr") or 850)
            share_inr = compute_proportional_pool_share(
                total_tanker_fare_inr=full_fare,
                requested_liters=requested_liters,
                total_tanker_capacity_liters=tanker_cap,
            )
            solo_mini = BASE_WATER_TARIFF_INR.get(requested_liters, full_fare) + 150
            savings_inr = max(0, solo_mini - share_inr)
            matches.append(
                {
                    "booking_id": trip["id"],
                    "pool_id": trip.get("pool_id") or trip["id"],
                    "locality": trip["locality"],
                    "lead_rwa": trip["rwa_name"],
                    "vehicle_no": trip["vehicle_no"],
                    "driver_name": trip["driver_name"],
                    "water_type": trip["water_type"],
                    "tds_ppm": trip["tds_ppm"],
                    "tanker_capacity_liters": tanker_cap,
                    "remaining_pool_liters": remaining,
                    "requested_liters": requested_liters,
                    "distance_meters": round(dist_m, 1),
                    "your_share_inr": share_inr,
                    "estimated_savings_inr": savings_inr,
                    "eta_mins": trip["eta_mins"],
                    "source_name": trip["source_name"],
                }
            )

    matches.sort(key=lambda item: item["distance_meters"])
    return matches


# Wide-road (>= 4.5m / 15ft) arterial waypoints per Bengaluru locality for 12t / 2.5m HGV tankers
HGV_CORRIDOR_WAYPOINTS: Dict[str, Dict[str, Any]] = {
    "Bellandur": {
        "corridor_label": "Sarjapur Main Rd → Outer Ring Rd Service Lane → Gate 2",
        "waypoints": [
            (12.9125, 77.6688),
            (12.9206, 77.6745),
            (12.9255, 77.6758),
        ],
    },
    "Whitefield": {
        "corridor_label": "ITPL Main Rd → Hoodi Arterial → Whitefield Main Rd",
        "waypoints": [
            (12.9845, 77.7310),
            (12.9772, 77.7412),
            (12.9720, 77.7470),
        ],
    },
    "Indiranagar": {
        "corridor_label": "Old Airport Rd → 100 Feet Rd → CMH Arterial",
        "waypoints": [
            (12.9675, 77.6365),
            (12.9728, 77.6410),
        ],
    },
    "RR Nagar": {
        "corridor_label": "Kenchenahalli Main Rd → RR Nagar Arch → Ideal Homes Arterial",
        "waypoints": [
            (12.9262, 77.5065),
            (12.9205, 77.5135),
        ],
    },
}

GEOFENCE_STATES = (
    "EN_ROUTE_TO_SOURCE",
    "INSIDE_VERIFIED_STATION",
    "SOURCE_VERIFIED_EXIT",
    "ARRIVED_AT_RESIDENCE",
    "DELIVERED",
)


def get_all_verified_stations() -> List[Dict[str, Any]]:
    """Return all verified Bengaluru borewell/Cauvery/STP stations with 50m geofence metadata."""
    return [
        {
            "station_id": s.source_id,
            "name": s.name,
            "locality": s.locality,
            "station_type": s.station_type,
            "water_type": s.water_type,
            "lat": s.lat,
            "lon": s.lon,
            "tds_ppm": s.tds_ppm,
            "daily_cap_kl": s.daily_cap_kl,
            "geofence_radius_m": SOURCE_GEOFENCE_METERS,
            "verified": s.verified,
        }
        for s in WATER_SOURCES.values()
    ]


def build_google_maps_hgv_url(
    start_lat: float,
    start_lon: float,
    end_lat: float,
    end_lon: float,
    waypoints: List[Tuple[float, float]],
) -> str:
    """Build a Google Maps turn-by-turn navigation deep link with wide-road waypoints."""
    base = (
        f"https://www.google.com/maps/dir/?api=1"
        f"&origin={start_lat:.6f},{start_lon:.6f}"
        f"&destination={end_lat:.6f},{end_lon:.6f}"
        f"&travelmode=driving"
    )
    if waypoints:
        wp_str = "|".join(f"{lat:.6f},{lon:.6f}" for lat, lon in waypoints[:6])
        base += f"&waypoints={wp_str}"
    return base


def compute_hgv_fallback_route(
    start_lat: float,
    start_lon: float,
    end_lat: float,
    end_lon: float,
    locality: Optional[str] = None,
) -> Dict[str, Any]:
    """Build a road-width-safe Bengaluru arterial route when ORS live call is unavailable."""
    corridor = HGV_CORRIDOR_WAYPOINTS.get(locality or "", {})
    waypoints: List[Tuple[float, float]] = list(corridor.get("waypoints", []))
    if not waypoints:
        mid_lat = round((start_lat + end_lat) / 2.0, 6)
        mid_lon = round((start_lon + end_lon) / 2.0, 6)
        waypoints = [(mid_lat, mid_lon)]

    coords: List[List[float]] = [[start_lat, start_lon]]
    for wp_lat, wp_lon in waypoints:
        coords.append([wp_lat, wp_lon])
    coords.append([end_lat, end_lon])

    total_km = 0.0
    for i in range(len(coords) - 1):
        total_km += haversine_km(coords[i][0], coords[i][1], coords[i + 1][0], coords[i + 1][1])
    total_km = round(total_km * 1.18, 2)  # Urban Bengaluru road curvature factor
    duration_mins = max(10, round(total_km * 4.2))

    return {
        "coordinates": coords,
        "waypoints": [[lat, lon] for lat, lon in waypoints],
        "distance_km": total_km,
        "duration_mins": duration_mins,
        "advisory": corridor.get(
            "corridor_label",
            "Wide arterial road corridor (>= 4.5m / 15ft width, heavy-vehicle safe)",
        ),
        "google_maps_url": build_google_maps_hgv_url(
            start_lat, start_lon, end_lat, end_lon, waypoints
        ),
    }


def advance_geofence_state(
    current_state: str,
    dist_to_source_m: float,
    radius_m: float = SOURCE_GEOFENCE_METERS,
) -> str:
    """Advance the multi-stage filling-station & delivery geofence state machine."""
    normalized = (current_state or "EN_ROUTE_TO_SOURCE").strip().upper()
    inside = dist_to_source_m <= radius_m

    if normalized in ("ARRIVED_AT_RESIDENCE", "DELIVERED"):
        return normalized
    if normalized == "SOURCE_VERIFIED_EXIT":
        return "SOURCE_VERIFIED_EXIT"
    if normalized == "INSIDE_VERIFIED_STATION":
        return "INSIDE_VERIFIED_STATION" if inside else "SOURCE_VERIFIED_EXIT"
    return "INSIDE_VERIFIED_STATION" if inside else "EN_ROUTE_TO_SOURCE"
