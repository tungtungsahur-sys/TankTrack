"""Pydantic schemas and Supabase persistence layer for TankTrack."""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, Field

from backend.db import get_supabase
from backend.geo import (
    LOCALITIES,
    WATER_SOURCES,
    calculate_bwssb_tariff,
)

logger = logging.getLogger("tanktrack.models")

SUMP_AUTO_BOOK_THRESHOLD_PCT = 20
DEMO_EMAILS = {
    "resident@tanktrack.in",
    "driver@tanktrack.in",
    "admin@bwssb.gov.in",
}

# Transient in-memory state for live UI coordinates, borewell slots, and chat feed
_RUNTIME_BOOKING_EXTRAS: Dict[str, Dict[str, Any]] = {}
_AUTO_SCHEDULE_BY_LOCALITY: Dict[str, Dict[str, bool]] = {
    loc: {"auto_schedule_enabled": True, "auto_triggered": False} for loc in LOCALITIES
}
_BOREWELL_SLOTS: List[Dict[str, Any]] = [
    {"id": 1, "locality": "Bellandur", "time_slot": "07:00 AM - 07:45 AM", "holder": "Block A & B Sumps", "status": "Completed"},
    {"id": 2, "locality": "Bellandur", "time_slot": "11:00 AM - 11:45 AM", "holder": "Available Slot", "status": "Open"},
    {"id": 3, "locality": "Bellandur", "time_slot": "04:30 PM - 05:15 PM", "holder": "Greenview Wing", "status": "Booked"},
    {"id": 4, "locality": "Bellandur", "time_slot": "07:00 PM - 07:45 PM", "holder": "Available Slot", "status": "Open"},
]
_DRIVER_MESSAGES: List[Dict[str, Any]] = []
_RESIDENT_SUBSCRIPTIONS: Dict[str, Dict[str, Any]] = {}


# ---------------------------------------------------------------------------
# Pydantic Request / Response Schemas
# ---------------------------------------------------------------------------

class BookingCreateRequest(BaseModel):
    locality: str = Field(default="Bellandur", description="Bengaluru locality name")
    water_type: Literal["potable", "stp"] = Field(default="potable")
    capacity_liters: Literal[3000, 6000, 12000] = Field(default=6000)
    rwa_name: Optional[str] = Field(default=None)
    lat: Optional[float] = Field(default=None, ge=-90.0, le=90.0)
    lon: Optional[float] = Field(default=None, ge=-180.0, le=180.0)
    allow_pool: bool = Field(default=True, description="Auto-match 500m Split-Tanker pool for partial loads")
    open_new_pool: bool = Field(default=True, description="Allow neighbors within 500m to claim remaining tanker space on 3000L loads")
    resident_id: Optional[str] = Field(default=None)


class PoolJoinRequest(BaseModel):
    pool_booking_id: str = Field(..., description="Existing open pool booking ID (e.g., POOL-309)")
    locality: str = Field(default="Bellandur")
    rwa_name: Optional[str] = Field(default=None)
    requested_liters: Literal[3000, 6000] = Field(default=3000)
    lat: Optional[float] = Field(default=None, ge=-90.0, le=90.0)
    lon: Optional[float] = Field(default=None, ge=-180.0, le=180.0)


class SumpTelemetryRequest(BaseModel):
    locality: str = Field(default="Bellandur")
    sump_percent: int = Field(..., ge=0, le=100)
    auto_schedule_enabled: Optional[bool] = Field(default=None)


class DriverStatusUpdateRequest(BaseModel):
    status: Literal["En Route", "Arrived at Sump", "Completed", "Cancelled", "PENDING", "ACCEPTED", "EN_ROUTE", "DELIVERED"]
    driver_lat: Optional[float] = Field(default=None, ge=-90.0, le=90.0)
    driver_lon: Optional[float] = Field(default=None, ge=-180.0, le=180.0)
    message: Optional[str] = Field(default=None)


class DriverQuickMessageRequest(BaseModel):
    trip_id: str = Field(default="TRP-884")
    sender: Literal["driver", "bot", "system"] = Field(default="driver")
    message: str = Field(..., min_length=1, max_length=500)


class GeofenceVerifyRequest(BaseModel):
    booking_id: str
    checkpoint: Literal["source", "delivery"]
    lat: float = Field(..., ge=-90.0, le=90.0)
    lon: float = Field(..., ge=-180.0, le=180.0)


class AdminReserveDispatchRequest(BaseModel):
    wards: List[str] = Field(default_factory=lambda: ["Mahadevapura (Ward 82)", "Bellandur (Ward 150)"])
    tanker_count: int = Field(default=15, ge=1, le=100)


class HgvRouteRequest(BaseModel):
    start_lat: float = Field(..., ge=-90.0, le=90.0)
    start_lon: float = Field(..., ge=-180.0, le=180.0)
    end_lat: float = Field(..., ge=-90.0, le=90.0)
    end_lon: Optional[float] = Field(default=None)
    locality: Optional[str] = Field(default=None)
    booking_id: Optional[str] = Field(default=None)
    vehicle_weight_tons: float = Field(default=12.0, gt=0)
    vehicle_width_m: float = Field(default=2.5, gt=0)


class GpsTelemetryRequest(BaseModel):
    booking_id: str = Field(default="TRP-884")
    lat: float = Field(..., ge=-90.0, le=90.0)
    lon: float = Field(..., ge=-180.0, le=180.0)
    station_id: Optional[str] = Field(default=None)
    reset: bool = Field(default=False)


class DriverRegisterRequest(BaseModel):
    chat_id: str = Field(..., min_length=1)
    name: str = Field(..., min_length=1)
    lang_code: Literal["kn", "hi", "en", "te"] = Field(default="kn")
    vehicle_no: Optional[str] = Field(default=None)


class DriverConfirmFillingRequest(BaseModel):
    booking_id: str = Field(default="TRP-884")
    lat: Optional[float] = Field(default=None, ge=-90.0, le=90.0)
    lon: Optional[float] = Field(default=None, ge=-180.0, le=180.0)
    driver_chat_id: Optional[str] = Field(default=None)


class DriverVerifyOtpRequest(BaseModel):
    booking_id: str = Field(default="TRP-884")
    otp: str = Field(..., min_length=4, max_length=6)
    driver_chat_id: Optional[str] = Field(default=None)


class ResidentLinkRequest(BaseModel):
    chat_id: str = Field(..., min_length=1)
    locality: str = Field(default="Bellandur")
    rwa_name: Optional[str] = Field(default=None)


class UnifiedTelemetryRequest(BaseModel):
    locality: str = Field(default="Bellandur")
    sump_percent: Optional[int] = Field(default=None, ge=0, le=100)
    liters: Optional[int] = Field(default=None, ge=0, le=50000)
    source: Literal["esp32_mqtt", "manual_dipstick", "slider"] = Field(default="manual_dipstick")
    sensor_id: Optional[str] = Field(default=None)
    auto_schedule_enabled: Optional[bool] = Field(default=None)
    note: Optional[str] = Field(default=None, max_length=200)


class SignupRequest(BaseModel):
    role: Literal["resident", "driver", "bwssb"]
    email_or_phone: str = Field(..., min_length=3, max_length=120)
    password: str = Field(..., min_length=4, max_length=128)
    full_name: str = Field(..., min_length=2, max_length=100)
    rwa_name: Optional[str] = Field(default=None, max_length=120)
    locality: Optional[str] = Field(default=None, max_length=60)
    vehicle_no: Optional[str] = Field(default=None, max_length=32)
    tanker_capacity: Optional[int] = Field(default=None)
    bot_language: Optional[Literal["kn", "hi", "en", "te"]] = Field(default=None)
    officer_id: Optional[str] = Field(default=None, max_length=40)
    assigned_ward: Optional[str] = Field(default=None, max_length=100)


class LoginRequest(BaseModel):
    email_or_phone: str = Field(..., min_length=3, max_length=120)
    password: str = Field(..., min_length=1, max_length=128)
    role: Optional[Literal["resident", "driver", "bwssb"]] = Field(default=None)


# ---------------------------------------------------------------------------
# Helpers & Row Serializers
# ---------------------------------------------------------------------------

def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def set_booking_runtime_extra(booking_id: str, **kwargs: Any) -> Dict[str, Any]:
    extra = _RUNTIME_BOOKING_EXTRAS.setdefault(booking_id, {})
    extra.update(kwargs)
    return extra


def get_booking_runtime_extra(booking_id: str) -> Dict[str, Any]:
    return _RUNTIME_BOOKING_EXTRAS.get(booking_id, {})


def booking_row_to_api(row: Dict[str, Any], driver_lookup: Optional[Dict[str, Dict[str, Any]]] = None) -> Dict[str, Any]:
    """Enrich a Supabase bookings row into the full frontend/API contract."""
    bid = row["id"]
    locality = row.get("locality") or "Bellandur"
    profile = LOCALITIES.get(locality) or LOCALITIES["Bellandur"]
    station_id = row.get("station_id") or (
        profile.stp_source_id if row.get("water_type") == "stp" else profile.potable_source_id
    )
    station = WATER_SOURCES.get(station_id) or WATER_SOURCES["BLR-042"]
    extra = get_booking_runtime_extra(bid)

    dest_lat = float(extra.get("lat", profile.lat))
    dest_lon = float(extra.get("lon", profile.lon))
    volume = int(row.get("volume_liters") or 6000)
    fare_inr = int(row.get("fare_inr") or 850)
    is_pooled = bool(row.get("is_pooled", False))
    geofence_state = row.get("geofence_state") or "EN_ROUTE_TO_SOURCE"
    status = row.get("status") or "PENDING"
    delivered = (
        bool(row.get("delivered_at"))
        or status.lower() in ("completed", "delivered")
        or geofence_state == "DELIVERED"
    )
    source_verified = bool(row.get("source_verified_at")) or geofence_state in (
        "INSIDE_VERIFIED_STATION",
        "SOURCE_VERIFIED_EXIT",
        "ARRIVED_AT_RESIDENCE",
        "DELIVERED",
    )

    drv_info = (driver_lookup or {}).get(str(row.get("driver_id") or ""))
    driver_name = extra.get("driver_name") or (drv_info["full_name"] if drv_info else "Ramesh Kumar")
    vehicle_no = extra.get("vehicle_no") or (drv_info.get("vehicle_number") if drv_info else "KA-01-MJ-4821") or "KA-01-MJ-4821"

    return {
        "id": bid,
        "resident_id": row.get("resident_id"),
        "driver_id": row.get("driver_id"),
        "locality": locality,
        "rwa_name": row.get("rwa_name") or profile.rwa_name,
        "lat": dest_lat,
        "lon": dest_lon,
        "source_id": station.source_id,
        "source_name": station.name,
        "source_lat": station.lat,
        "source_lon": station.lon,
        "distance_km": float(row.get("distance_km") or 2.97),
        "water_type": row.get("water_type") or station.water_type,
        "tds_ppm": station.tds_ppm,
        "capacity_liters": volume,
        "volume_liters": volume,
        "tanker_capacity_liters": int(extra.get("tanker_capacity_liters") or (6000 if is_pooled else volume)),
        "fare_inr": fare_inr,
        "full_tanker_fare_inr": int(extra.get("full_tanker_fare_inr") or fare_inr),
        "status": status,
        "driver_name": driver_name,
        "vehicle_no": vehicle_no,
        "eta_mins": int(extra.get("eta_mins", 0 if delivered else 14)),
        "is_pooled": is_pooled,
        "pool_id": extra.get("pool_id") or (bid if is_pooled else None),
        "is_pool_open": bool(extra.get("is_pool_open", False)),
        "remaining_pool_liters": int(extra.get("remaining_pool_liters", 0)),
        "pool_participants": extra.get(
            "pool_participants",
            [{"rwa_name": row.get("rwa_name") or profile.rwa_name, "liters": volume, "share_inr": fare_inr}],
        ),
        "source_geofence_verified": source_verified,
        "delivery_geofence_verified": bool(extra.get("delivery_geofence_verified", delivered)),
        "upi_escrow_unlocked": bool(extra.get("upi_escrow_unlocked", delivered)),
        "geofence_state": geofence_state,
        "driver_lat": extra.get("driver_lat", station.lat - 0.0012),
        "driver_lon": extra.get("driver_lon", station.lon - 0.0010),
        "station_entry_at": extra.get("station_entry_at"),
        "source_verified_at": row.get("source_verified_at"),
        "delivered_at": row.get("delivered_at"),
        "delivery_otp": row.get("delivery_otp") or "4821",
        "accepted_driver_chat_id": extra.get("accepted_driver_chat_id"),
        "created_at": row.get("created_at"),
        "updated_at": extra.get("updated_at") or row.get("created_at"),
    }


def sump_row_to_api(row: Dict[str, Any]) -> Dict[str, Any]:
    """Serialize a Supabase sump_telemetry row with computed ETA and 20% threshold fields."""
    locality = row.get("locality") or "Bellandur"
    pct = int(row.get("level_percent") if row.get("level_percent") is not None else 38)
    cap = 10000
    liters = int(row.get("volume_liters") if row.get("volume_liters") is not None else round((pct / 100.0) * cap))
    daily = 3100
    eta_hours = max(2, round((liters / daily) * 24))
    flags = _AUTO_SCHEDULE_BY_LOCALITY.setdefault(
        locality, {"auto_schedule_enabled": True, "auto_triggered": False}
    )
    sensor_map = {
        "Bellandur": "#BLR-SMP-09",
        "Whitefield": "#WFD-SMP-14",
        "Indiranagar": "#IND-SMP-03",
        "RR Nagar": "#RRN-SMP-07",
    }
    return {
        "id": row.get("id"),
        "locality": locality,
        "rwa_name": row.get("rwa_name") or (LOCALITIES.get(locality) or LOCALITIES["Bellandur"]).rwa_name,
        "sensor_id": sensor_map.get(locality, "#SMP-01"),
        "capacity_liters": cap,
        "current_percent": pct,
        "level_percent": pct,
        "current_liters": liters,
        "volume_liters": liters,
        "daily_usage_liters": daily,
        "eta_hours": eta_hours,
        "threshold_percent": SUMP_AUTO_BOOK_THRESHOLD_PCT,
        "threshold_liters": round((SUMP_AUTO_BOOK_THRESHOLD_PCT / 100.0) * cap),
        "is_critical": pct <= SUMP_AUTO_BOOK_THRESHOLD_PCT,
        "auto_schedule_enabled": flags["auto_schedule_enabled"],
        "auto_triggered": flags["auto_triggered"],
        "source_mode": row.get("source_mode") or "esp32_ultrasonic",
        "updated_at": row.get("recorded_at") or utc_now_iso(),
    }


# ---------------------------------------------------------------------------
# Supabase Seed & Repository Operations
# ---------------------------------------------------------------------------

def seed_filling_stations() -> None:
    """Upsert all verified Bengaluru borewell/Cauvery/STP stations into Supabase filling_stations."""
    sb = get_supabase()
    rows = [
        {
            "id": s.source_id,
            "name": s.name,
            "locality": s.locality,
            "water_type": s.water_type,
            "tds_ppm": s.tds_ppm,
            "lat": s.lat,
            "lon": s.lon,
            "daily_quota_kl": s.daily_cap_kl,
            "extracted_today_kl": 64,
            "is_active": True,
        }
        for s in WATER_SOURCES.values()
    ]
    sb.table("filling_stations").upsert(rows, on_conflict="id").execute()


def list_filling_stations(locality: Optional[str] = None) -> List[Dict[str, Any]]:
    sb = get_supabase()
    query = sb.table("filling_stations").select("*").eq("is_active", True)
    if locality:
        query = query.eq("locality", locality)
    res = query.execute()
    return res.data or []


def increment_station_extraction(station_id: str, volume_liters: int) -> Optional[Dict[str, Any]]:
    sb = get_supabase()
    res = sb.table("filling_stations").select("*").eq("id", station_id).limit(1).execute()
    if not res.data:
        return None
    stn = res.data[0]
    add_kl = max(1, round(volume_liters / 1000))
    new_kl = int(stn.get("extracted_today_kl") or 0) + add_kl
    upd = (
        sb.table("filling_stations")
        .update({"extracted_today_kl": new_kl})
        .eq("id", station_id)
        .execute()
    )
    return upd.data[0] if upd.data else stn


def seed_initial_data() -> None:
    """Seed filling_stations, initial sump_telemetry, and initial active booking in Supabase."""
    sb = get_supabase()

    # 1. Seed verified filling stations
    seed_filling_stations()

    # 2. Seed initial sump_telemetry if empty
    sump_res = sb.table("sump_telemetry").select("id").limit(1).execute()
    if not sump_res.data:
        initial_sumps = [
            {"locality": "Bellandur", "rwa_name": "Prestige Lakeside RWA • Bellandur", "level_percent": 38, "volume_liters": 3800, "source_mode": "esp32_ultrasonic"},
            {"locality": "Whitefield", "rwa_name": "Brigade Cosmopolis RWA • Whitefield", "level_percent": 46, "volume_liters": 4600, "source_mode": "esp32_ultrasonic"},
            {"locality": "Indiranagar", "rwa_name": "Defence Colony RWA • Indiranagar", "level_percent": 54, "volume_liters": 5400, "source_mode": "esp32_ultrasonic"},
            {"locality": "RR Nagar", "rwa_name": "Ideal Homes RWA • RR Nagar", "level_percent": 34, "volume_liters": 3400, "source_mode": "esp32_ultrasonic"},
        ]
        sb.table("sump_telemetry").insert(initial_sumps).execute()

    # 3. Seed initial bookings if empty (using resident@tanktrack.in & driver@tanktrack.in UUIDs)
    existing_bookings = sb.table("bookings").select("id").limit(1).execute()
    if not existing_bookings.data:
        res_user = sb.table("users").select("id").eq("email", "resident@tanktrack.in").limit(1).execute()
        drv_user = sb.table("users").select("id").eq("email", "driver@tanktrack.in").limit(1).execute()
        resident_uuid = res_user.data[0]["id"] if res_user.data else None
        driver_uuid = drv_user.data[0]["id"] if drv_user.data else None

        bellandur_tariff = calculate_bwssb_tariff("Bellandur", 6000, "potable")
        greenview_lat, greenview_lon = 12.9298, 77.6788
        greenview_tariff = calculate_bwssb_tariff(
            "Bellandur", 6000, "potable", dest_lat=greenview_lat, dest_lon=greenview_lon
        )

        sb.table("bookings").insert(
            [
                {
                    "id": "TRP-884",
                    "resident_id": resident_uuid,
                    "driver_id": driver_uuid,
                    "rwa_name": bellandur_tariff["rwa_name"],
                    "locality": "Bellandur",
                    "water_type": "potable",
                    "volume_liters": 6000,
                    "fare_inr": bellandur_tariff["total_fare_inr"],
                    "distance_km": bellandur_tariff["distance_km"],
                    "is_pooled": False,
                    "station_id": "BLR-042",
                    "status": "En Route",
                    "geofence_state": "EN_ROUTE_TO_SOURCE",
                    "delivery_otp": "4821",
                },
                {
                    "id": "POOL-309",
                    "resident_id": resident_uuid,
                    "driver_id": driver_uuid,
                    "rwa_name": "Greenview Residency",
                    "locality": "Bellandur",
                    "water_type": "potable",
                    "volume_liters": 3000,
                    "fare_inr": 425,
                    "distance_km": greenview_tariff["distance_km"],
                    "is_pooled": True,
                    "station_id": "BLR-042",
                    "status": "Pool Open (3,000L Left)",
                    "geofence_state": "SOURCE_VERIFIED_EXIT",
                    "delivery_otp": "3319",
                },
            ]
        ).execute()

        set_booking_runtime_extra(
            "TRP-884",
            lat=bellandur_tariff["dest_lat"],
            lon=bellandur_tariff["dest_lon"],
            driver_lat=12.9044,
            driver_lon=77.6602,
            eta_mins=14,
        )
        set_booking_runtime_extra(
            "POOL-309",
            lat=greenview_lat,
            lon=greenview_lon,
            tanker_capacity_liters=6000,
            full_tanker_fare_inr=greenview_tariff["total_fare_inr"],
            pool_id="POOL-309",
            is_pool_open=True,
            remaining_pool_liters=3000,
            driver_name="Manjunath K (Shared Load)",
            vehicle_no="KA-51-AB-3319",
            eta_mins=22,
            pool_participants=[{"rwa_name": "Greenview Residency", "liters": 3000, "share_inr": 425}],
        )

    # 4. Seed initial bilingual driver messages in runtime feed if empty
    if not _DRIVER_MESSAGES:
        now = utc_now_iso()
        _DRIVER_MESSAGES.extend(
            [
                {
                    "id": 1,
                    "trip_id": "TRP-884",
                    "sender": "bot",
                    "message": "ನಮಸ್ಕಾರ ರಮೇಶ್! (Hello Ramesh!) ಹೊಸ ಟ್ಯಾಂಕರ್ ಬುಕಿಂಗ್: Prestige Lakeside (6,000L). ದರ: ₹850.",
                    "created_at": now,
                },
                {
                    "id": 2,
                    "trip_id": "TRP-884",
                    "sender": "driver",
                    "message": "✅ ಬೋರ್‌ವೆಲ್ #BLR-042 ತುಂಬಿಸಲಾಗಿದೆ (Filled at Source)",
                    "created_at": now,
                },
            ]
        )


def list_bookings(locality: Optional[str] = None) -> List[Dict[str, Any]]:
    sb = get_supabase()
    query = sb.table("bookings").select("*").order("created_at", desc=True)
    if locality:
        query = query.eq("locality", locality)
    rows = query.execute().data or []

    drivers_res = sb.table("users").select("id, full_name, vehicle_number").eq("role", "driver").execute()
    driver_lookup = {str(d["id"]): d for d in (drivers_res.data or [])}
    return [booking_row_to_api(r, driver_lookup) for r in rows]


def get_booking(booking_id: str) -> Optional[Dict[str, Any]]:
    sb = get_supabase()
    res = sb.table("bookings").select("*").eq("id", booking_id).limit(1).execute()
    if not res.data:
        return None
    row = res.data[0]
    driver_lookup: Dict[str, Dict[str, Any]] = {}
    if row.get("driver_id"):
        dres = sb.table("users").select("id, full_name, vehicle_number").eq("id", row["driver_id"]).limit(1).execute()
        if dres.data:
            driver_lookup[str(row["driver_id"])] = dres.data[0]
    return booking_row_to_api(row, driver_lookup)


def insert_booking(booking_record: Dict[str, Any], **runtime_extras: Any) -> Dict[str, Any]:
    sb = get_supabase()
    res = sb.table("bookings").insert(booking_record).execute()
    inserted = res.data[0]
    if runtime_extras:
        set_booking_runtime_extra(inserted["id"], **runtime_extras)
    return get_booking(inserted["id"]) or booking_row_to_api(inserted)


def update_booking(booking_id: str, fields: Dict[str, Any], **runtime_extras: Any) -> Optional[Dict[str, Any]]:
    sb = get_supabase()
    if fields:
        sb.table("bookings").update(fields).eq("id", booking_id).execute()
    if runtime_extras:
        set_booking_runtime_extra(booking_id, **runtime_extras)
    return get_booking(booking_id)


def get_sump_state(locality: str = "Bellandur") -> Dict[str, Any]:
    sb = get_supabase()
    profile = LOCALITIES.get(locality) or LOCALITIES["Bellandur"]
    res = (
        sb.table("sump_telemetry")
        .select("*")
        .eq("locality", profile.locality)
        .order("recorded_at", desc=True)
        .limit(1)
        .execute()
    )
    if res.data:
        return sump_row_to_api(res.data[0])

    # Insert baseline reading if locality has none yet
    ins = (
        sb.table("sump_telemetry")
        .insert(
            {
                "locality": profile.locality,
                "rwa_name": profile.rwa_name,
                "level_percent": 38,
                "volume_liters": 3800,
                "source_mode": "esp32_ultrasonic",
            }
        )
        .execute()
    )
    return sump_row_to_api(ins.data[0])


def record_sump_reading(
    locality: str,
    level_percent: int,
    volume_liters: int,
    source_mode: str,
) -> Dict[str, Any]:
    sb = get_supabase()
    profile = LOCALITIES.get(locality) or LOCALITIES["Bellandur"]
    res = (
        sb.table("sump_telemetry")
        .insert(
            {
                "locality": profile.locality,
                "rwa_name": profile.rwa_name,
                "level_percent": level_percent,
                "volume_liters": volume_liters,
                "source_mode": source_mode,
            }
        )
        .execute()
    )
    return sump_row_to_api(res.data[0])


def list_telemetry_logs(locality: Optional[str] = None, limit: int = 5) -> List[Dict[str, Any]]:
    sb = get_supabase()
    query = sb.table("sump_telemetry").select("*").order("recorded_at", desc=True).limit(limit)
    if locality:
        query = query.eq("locality", locality)
    rows = query.execute().data or []
    return [
        {
            "id": r["id"],
            "locality": r["locality"],
            "source": r.get("source_mode", "esp32_ultrasonic"),
            "sump_percent": r["level_percent"],
            "liters": r["volume_liters"],
            "recorded_at": r["recorded_at"],
        }
        for r in rows
    ]


def compute_sump_24h_forecast(sump_dict: Dict[str, Any]) -> Dict[str, Any]:
    """Compute 24h sump depletion curve comparing lagged usage (t-24h, t-168h) vs predicted draw."""
    labels = ["Now", "+4h", "+8h", "+12h", "+16h", "+20h", "+24h"]
    cap = max(1, int(sump_dict.get("capacity_liters", 10000)))
    daily = max(500, int(sump_dict.get("daily_usage_liters", 3100)))
    current_pct = float(sump_dict.get("current_percent", 38))
    daily_drop_pct = (daily / cap) * 100.0

    pred_weights = [0.16, 0.20, 0.14, 0.12, 0.22, 0.16]
    lag24_weights = [0.14, 0.19, 0.15, 0.13, 0.21, 0.18]
    lag168_weights = [0.15, 0.17, 0.16, 0.14, 0.20, 0.18]

    predicted_pct = [round(current_pct, 1)]
    lag_t_24h_pct = [round(min(100.0, current_pct + 6.0), 1)]
    lag_t_168h_pct = [round(min(100.0, current_pct + 11.0), 1)]

    for i in range(6):
        predicted_pct.append(
            round(max(2.0, predicted_pct[-1] - daily_drop_pct * pred_weights[i]), 1)
        )
        lag_t_24h_pct.append(
            round(max(4.0, lag_t_24h_pct[-1] - (daily_drop_pct * 0.96) * lag24_weights[i]), 1)
        )
        lag_t_168h_pct.append(
            round(max(6.0, lag_t_168h_pct[-1] - (daily_drop_pct * 0.90) * lag168_weights[i]), 1)
        )

    hourly_drop = daily_drop_pct / 24.0
    hours_to_threshold = (
        0.0
        if current_pct <= SUMP_AUTO_BOOK_THRESHOLD_PCT
        else round((current_pct - SUMP_AUTO_BOOK_THRESHOLD_PCT) / max(0.1, hourly_drop), 1)
    )

    try:
        recent_logs = list_telemetry_logs(sump_dict["locality"], limit=5)
    except Exception:
        recent_logs = []

    return {
        "locality": sump_dict["locality"],
        "labels": labels,
        "predicted_pct": predicted_pct,
        "lag_t_24h_pct": lag_t_24h_pct,
        "lag_t_168h_pct": lag_t_168h_pct,
        "threshold_pct": [SUMP_AUTO_BOOK_THRESHOLD_PCT] * len(labels),
        "hours_to_threshold": hours_to_threshold,
        "recent_logs": recent_logs,
    }


# ---------------------------------------------------------------------------
# Geofence Audit Logs & Security Warnings (Supabase geofence_logs)
# ---------------------------------------------------------------------------

def record_geofence_log(
    booking_id: str,
    station_id: str,
    event_type: str,
    lat: Optional[float],
    lon: Optional[float],
    distance_meters: Optional[float],
    verified: bool,
) -> Dict[str, Any]:
    sb = get_supabase()
    res = (
        sb.table("geofence_logs")
        .insert(
            {
                "booking_id": booking_id,
                "station_id": station_id,
                "event_type": event_type,
                "lat": float(lat or 0.0),
                "lon": float(lon or 0.0),
                "distance_meters": float(distance_meters or 0.0),
                "verified": verified,
            }
        )
        .execute()
    )
    return res.data[0]


def list_security_alerts(limit: int = 25) -> List[Dict[str, Any]]:
    sb = get_supabase()
    rows = (
        sb.table("geofence_logs")
        .select("*")
        .eq("verified", False)
        .order("created_at", desc=True)
        .limit(limit)
        .execute()
        .data
        or []
    )
    return [
        {
            "id": r["id"],
            "booking_id": r["booking_id"],
            "alert_type": r["event_type"],
            "severity": "HIGH",
            "message": f"Unverified Source Warning: Trip #{r['booking_id']} outside 50m geofence ({round(float(r['distance_meters'] or 0), 1)}m away).",
            "lat": r["lat"],
            "lon": r["lon"],
            "distance_to_station_m": r["distance_meters"],
            "created_at": r["created_at"],
        }
        for r in rows
    ]


# ---------------------------------------------------------------------------
# Driver & Resident Telegram Registry (Supabase users table)
# ---------------------------------------------------------------------------

def upsert_driver_telegram(
    chat_id: int | str,
    name: str,
    lang_code: str,
    vehicle_no: Optional[str] = None,
) -> Dict[str, Any]:
    """Register or update a Telegram driver's chat_id and language preference in Supabase users."""
    sb = get_supabase()
    chat_str = str(chat_id).strip()
    numeric_chat = int(chat_str) if chat_str.lstrip("-").isdigit() else None

    if numeric_chat is not None:
        existing = (
            sb.table("users")
            .select("*")
            .eq("telegram_chat_id", numeric_chat)
            .limit(1)
            .execute()
        )
        if existing.data:
            row = existing.data[0]
            upd = (
                sb.table("users")
                .update(
                    {
                        "full_name": name,
                        "preferred_lang": lang_code,
                        "vehicle_number": vehicle_no or row.get("vehicle_number") or "KA-01-MJ-4821",
                    }
                )
                .eq("id", row["id"])
                .execute()
            )
            return _driver_row_to_api(upd.data[0])

    # Fallback match by demo/name or create driver user record
    email_key = f"tg_{chat_str}@driver.tanktrack.in"
    existing_email = sb.table("users").select("*").eq("email", email_key).limit(1).execute()
    if existing_email.data:
        row = existing_email.data[0]
        upd = (
            sb.table("users")
            .update(
                {
                    "full_name": name,
                    "preferred_lang": lang_code,
                    "telegram_chat_id": numeric_chat,
                    "vehicle_number": vehicle_no or row.get("vehicle_number") or "KA-01-MJ-4821",
                }
            )
            .eq("id", row["id"])
            .execute()
        )
        return _driver_row_to_api(upd.data[0])

    ins = (
        sb.table("users")
        .insert(
            {
                "email": email_key,
                "password_hash": "telegram_bot_registered",
                "full_name": name,
                "role": "driver",
                "vehicle_number": vehicle_no or "KA-01-MJ-4821",
                "tanker_capacity": 6000,
                "preferred_lang": lang_code,
                "telegram_chat_id": numeric_chat,
            }
        )
        .execute()
    )
    return _driver_row_to_api(ins.data[0])


def _driver_row_to_api(row: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "id": row["id"],
        "chat_id": str(row.get("telegram_chat_id") or row["id"]),
        "name": row["full_name"],
        "lang_code": row.get("preferred_lang") or "en",
        "vehicle_no": row.get("vehicle_number") or "KA-01-MJ-4821",
        "registered_at": row.get("created_at"),
        "updated_at": row.get("created_at"),
    }


def get_driver_by_chat_id(chat_id: int | str) -> Optional[Dict[str, Any]]:
    sb = get_supabase()
    chat_str = str(chat_id).strip()
    if chat_str.lstrip("-").isdigit():
        res = (
            sb.table("users")
            .select("*")
            .eq("telegram_chat_id", int(chat_str))
            .limit(1)
            .execute()
        )
        if res.data:
            return _driver_row_to_api(res.data[0])
        return None
    try:
        uuid.UUID(chat_str)
    except ValueError:
        return None
    res = sb.table("users").select("*").eq("id", chat_str).limit(1).execute()
    return _driver_row_to_api(res.data[0]) if res.data else None


def list_drivers() -> List[Dict[str, Any]]:
    sb = get_supabase()
    res = sb.table("users").select("*").eq("role", "driver").order("created_at", desc=False).execute()
    return [_driver_row_to_api(r) for r in (res.data or [])]


def upsert_resident_subscription(chat_id: str, locality: str, rwa_name: str) -> Dict[str, Any]:
    sub = {"chat_id": str(chat_id), "locality": locality, "rwa_name": rwa_name, "linked_at": utc_now_iso()}
    _RESIDENT_SUBSCRIPTIONS[str(chat_id)] = sub
    return sub


def list_resident_subscriptions(locality: Optional[str] = None) -> List[Dict[str, Any]]:
    subs = list(_RESIDENT_SUBSCRIPTIONS.values())
    if locality:
        subs = [s for s in subs if s["locality"].lower() == locality.lower()]
    return subs


# ---------------------------------------------------------------------------
# Borewell Slots, Driver Messages & Ward Telemetry
# ---------------------------------------------------------------------------

def list_borewell_slots() -> List[Dict[str, Any]]:
    return list(_BOREWELL_SLOTS)


def claim_borewell_slot_record(slot_id: int, holder: str) -> Optional[Dict[str, Any]]:
    for slot in _BOREWELL_SLOTS:
        if slot["id"] == slot_id:
            if slot["status"] != "Open":
                raise ValueError(f"Slot {slot_id} is not Open")
            slot["status"] = "Your Token"
            slot["holder"] = holder
            return dict(slot)
    return None


def insert_driver_message(trip_id: str, sender: str, message: str) -> Dict[str, Any]:
    msg = {
        "id": len(_DRIVER_MESSAGES) + 1,
        "trip_id": trip_id,
        "sender": sender,
        "message": message,
        "created_at": utc_now_iso(),
    }
    _DRIVER_MESSAGES.append(msg)
    return msg


def list_driver_messages(trip_id: Optional[str] = None) -> List[Dict[str, Any]]:
    if trip_id:
        return [m for m in _DRIVER_MESSAGES if m["trip_id"] == trip_id]
    return list(_DRIVER_MESSAGES)


def list_ward_telemetry() -> List[Dict[str, Any]]:
    """Build live ward telemetry from Supabase filling_stations + baseline Bengaluru ward metrics."""
    stations = list_filling_stations()
    by_loc: Dict[str, List[Dict[str, Any]]] = {}
    for s in stations:
        by_loc.setdefault(s["locality"], []).append(s)

    base_wards = [
        ("Mahadevapura (Ward 82)", "Mahadevapura", "High Stress", "4.8 MLD", 42, 48, 920, 34),
        ("Bellandur (Ward 150)", "Bellandur", "High Stress", "5.2 MLD", 51, 55, 850, 41),
        ("Whitefield (Ward 84)", "Whitefield", "Moderate", "3.9 MLD", 38, 40, 880, 29),
        ("RR Nagar (Ward 160)", "RR Nagar", "Moderate", "2.7 MLD", 29, 30, 780, 22),
        ("Jayanagar (Ward 153)", "Jayanagar", "Stable", "1.9 MLD", 22, 22, 720, 18),
    ]
    result: List[Dict[str, Any]] = []
    for ward_name, loc, status, demand, active_bw, total_bw, avg_fare, stp_pct in base_wards:
        loc_stns = by_loc.get(loc, [])
        extracted_kl = sum(int(s.get("extracted_today_kl") or 0) for s in loc_stns)
        quota_kl = sum(int(s.get("daily_quota_kl") or 0) for s in loc_stns)
        result.append(
            {
                "ward_name": ward_name,
                "locality": loc,
                "scarcity_status": status,
                "demand_mld": demand,
                "active_borewells": active_bw,
                "total_borewells": total_bw,
                "avg_fare_inr": avg_fare,
                "stp_share_pct": stp_pct,
                "station_extracted_kl": extracted_kl,
                "station_quota_kl": quota_kl,
            }
        )
    return result
