"""TankTrack Phase 2 FastAPI backend powered by Supabase, Haversine geo, BWSSB tariffs, WebSockets, and Telegram."""

from __future__ import annotations

import json
import logging
import os
import random
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Dict, List, Optional, Set

import httpx
from dotenv import load_dotenv
from fastapi import Depends, FastAPI, HTTPException, Query, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse

from backend.auth import (
    authenticate_user,
    get_current_user,
    register_user,
    seed_demo_users,
)
from backend.db import get_supabase
from backend.geo import (
    DELIVERY_GEOFENCE_METERS,
    LOCALITIES,
    SOURCE_GEOFENCE_METERS,
    SPLIT_TANKER_RADIUS_METERS,
    WATER_SOURCES,
    build_google_maps_hgv_url,
    calculate_bwssb_tariff,
    compute_hgv_fallback_route,
    compute_proportional_pool_share,
    find_split_tanker_matches,
    get_all_verified_stations,
    get_locality_profile,
    haversine_km,
    haversine_meters,
    is_within_geofence,
)
from backend.models import (
    _AUTO_SCHEDULE_BY_LOCALITY,
    SUMP_AUTO_BOOK_THRESHOLD_PCT,
    AdminReserveDispatchRequest,
    BookingCreateRequest,
    DriverConfirmFillingRequest,
    DriverQuickMessageRequest,
    DriverRegisterRequest,
    DriverStatusUpdateRequest,
    DriverVerifyOtpRequest,
    GeofenceVerifyRequest,
    GpsTelemetryRequest,
    HgvRouteRequest,
    LoginRequest,
    PoolJoinRequest,
    ResidentLinkRequest,
    SignupRequest,
    SumpTelemetryRequest,
    UnifiedTelemetryRequest,
    claim_borewell_slot_record,
    compute_sump_24h_forecast,
    get_booking,
    get_sump_state,
    insert_booking,
    insert_driver_message,
    list_bookings,
    list_borewell_slots,
    list_driver_messages,
    list_drivers,
    list_filling_stations,
    list_security_alerts,
    list_ward_telemetry,
    record_geofence_log,
    record_sump_reading,
    seed_initial_data,
    update_booking,
    upsert_driver_telegram,
    upsert_resident_subscription,
    utc_now_iso,
)
from backend.telegram_bot import (
    confirm_filling_complete,
    handle_driver_status_action,
    notify_drivers_of_booking,
    process_gps_telemetry,
    start_telegram_bot,
    stop_telegram_bot,
    verify_delivery_otp,
)

load_dotenv()
logger = logging.getLogger("tanktrack.api")

WORKSPACE_ROOT = Path(__file__).resolve().parent.parent
HTML_PROTOTYPE_PATH = WORKSPACE_ROOT / "tanktrack_community_borewell_water_tanker_delivery.html"
INDEX_HTML_PATH = WORKSPACE_ROOT / "index.html"

FLEET_POOL = [
    ("Venkatesh R", "KA-03-MN-7741"),
    ("Suresh Gowda", "KA-05-AG-9104"),
    ("Ramesh Kumar", "KA-01-MJ-4821"),
    ("Manjunath K", "KA-51-AB-3319"),
    ("Prakash N", "KA-04-TR-6620"),
]

_supabase_startup_error: Optional[str] = None


class RoleConnectionManager:
    """Manage WebSocket connections grouped by role (resident, driver, admin, all)."""

    VALID_ROLES = {"resident", "driver", "admin", "all"}

    def __init__(self) -> None:
        self.channels: Dict[str, Set[WebSocket]] = {role: set() for role in self.VALID_ROLES}

    async def connect(self, websocket: WebSocket, role: str) -> str:
        normalized = role.lower().strip()
        if normalized not in self.VALID_ROLES:
            normalized = "all"
        await websocket.accept()
        self.channels[normalized].add(websocket)
        return normalized

    def disconnect(self, websocket: WebSocket, role: str) -> None:
        normalized = role.lower().strip()
        if normalized in self.channels:
            self.channels[normalized].discard(websocket)

    def connection_counts(self) -> Dict[str, int]:
        return {role: len(sockets) for role, sockets in self.channels.items()}

    async def broadcast_event(
        self,
        event_type: str,
        payload: Dict[str, Any],
        target_roles: Optional[List[str]] = None,
    ) -> None:
        roles = target_roles or ["resident", "driver", "admin", "all"]
        message = json.dumps(
            {
                "event": event_type,
                "timestamp": utc_now_iso(),
                "data": payload,
            }
        )
        dead_sockets: List[tuple[str, WebSocket]] = []

        for role in roles:
            for ws in list(self.channels.get(role, set())):
                try:
                    await ws.send_text(message)
                except Exception:
                    dead_sockets.append((role, ws))

        for role, ws in dead_sockets:
            self.disconnect(ws, role)


ws_manager = RoleConnectionManager()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    global _supabase_startup_error
    try:
        seed_demo_users()
        seed_initial_data()
        _supabase_startup_error = None
    except Exception as exc:
        _supabase_startup_error = str(exc)
        logger.error("Supabase startup seed failed: %s", exc)
    await start_telegram_bot(ws_manager.broadcast_event)
    try:
        yield
    finally:
        await stop_telegram_bot()


app = FastAPI(
    title="TankTrack Bengaluru API",
    description="Smart Community Borewell & Water Tanker Scheduling Backend (Supabase)",
    version="2.1.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


def build_admin_dashboard_payload() -> Dict[str, Any]:
    """Compute live BWSSB Civic Admin KPIs, security alerts, and ward telemetry from Supabase."""
    bookings = list_bookings()
    wards = list_ward_telemetry()
    alerts = list_security_alerts(limit=25)
    pooled_count = sum(1 for b in bookings if b.get("pool_id") or b.get("is_pooled"))
    total_liters = sum(int(b.get("capacity_liters", 0)) for b in bookings)
    active_count = sum(
        1 for b in bookings if b.get("status") not in ("Completed", "Cancelled", "DELIVERED")
    )

    return {
        "kpis": {
            "active_registered_tankers": 1428,
            "live_dispatches_count": active_count,
            "total_bookings_logged": len(bookings),
            "price_cap_compliance_pct": 100.0,
            "split_tanker_trips_pooled_today": 342 + pooled_count,
            "total_volume_dispatched_liters": total_liters,
            "ward_borewell_extraction_pct": 76.2,
            "sump_auto_book_threshold_pct": SUMP_AUTO_BOOK_THRESHOLD_PCT,
            "unverified_source_warnings_count": len(alerts),
        },
        "wards": wards,
        "security_alerts": alerts,
        "recent_bookings": bookings[:15],
    }


def _join_existing_pool(
    pool_booking_id: str,
    rwa_name: str,
    requested_liters: int,
    dest_lat: float,
    dest_lon: float,
) -> Dict[str, Any]:
    """Join an existing open Split-Tanker pool within 500m Haversine radius in Supabase."""
    existing = get_booking(pool_booking_id)
    if not existing:
        raise HTTPException(status_code=404, detail=f"Pool booking '{pool_booking_id}' not found")
    if not existing["is_pool_open"] or existing["remaining_pool_liters"] < requested_liters:
        raise HTTPException(
            status_code=400,
            detail=f"Pool '{pool_booking_id}' cannot accommodate {requested_liters}L",
        )

    dist_m = round(haversine_meters(dest_lat, dest_lon, existing["lat"], existing["lon"]), 1)
    if dist_m > SPLIT_TANKER_RADIUS_METERS:
        raise HTTPException(
            status_code=400,
            detail=f"Neighbor distance {dist_m}m exceeds {SPLIT_TANKER_RADIUS_METERS}m Split-Tanker radius",
        )

    tanker_cap = int(existing["tanker_capacity_liters"])
    full_fare = int(existing["full_tanker_fare_inr"])
    share_inr = compute_proportional_pool_share(full_fare, requested_liters, tanker_cap)
    new_remaining = int(existing["remaining_pool_liters"]) - requested_liters
    participants = list(existing.get("pool_participants", []))
    participants.append(
        {
            "rwa_name": rwa_name,
            "liters": requested_liters,
            "share_inr": share_inr,
            "distance_meters": dist_m,
        }
    )

    new_total_liters = int(existing["capacity_liters"]) + requested_liters
    new_status = "Pooled Trip" if new_remaining == 0 else f"Pool Open ({new_remaining:,}L Left)"
    now = utc_now_iso()

    updated = update_booking(
        pool_booking_id,
        {
            "volume_liters": new_total_liters,
            "fare_inr": full_fare,
            "is_pooled": True,
            "status": new_status,
        },
        is_pool_open=new_remaining > 0,
        remaining_pool_liters=new_remaining,
        pool_participants=participants,
        updated_at=now,
    )
    updated["matched_distance_meters"] = dist_m
    updated["joined_share_inr"] = share_inr

    insert_driver_message(
        pool_booking_id,
        "bot",
        f"🤝 Split-Tanker Pool Matched ({dist_m}m): {rwa_name} joined for {requested_liters:,}L (Share ₹{share_inr}).",
    )
    return updated


# ---------------------------------------------------------------------------
# Root & Health Endpoints
# ---------------------------------------------------------------------------

@app.get("/", include_in_schema=False)
async def serve_frontend():
    """Serve index.html or the TankTrack prototype HTML if present."""
    if INDEX_HTML_PATH.exists():
        return FileResponse(INDEX_HTML_PATH)
    if HTML_PROTOTYPE_PATH.exists():
        return FileResponse(HTML_PROTOTYPE_PATH)
    return JSONResponse({"service": "TankTrack API", "status": "running"})


@app.get("/health")
async def health_check() -> Dict[str, Any]:
    """Return runtime health, Supabase status, threshold config, and WS connections."""
    bookings_count = 0
    supabase_status = "ok"
    if _supabase_startup_error:
        supabase_status = f"error: {_supabase_startup_error}"
    else:
        try:
            sb = get_supabase()
            res = sb.table("bookings").select("id").execute()
            bookings_count = len(res.data or [])
        except Exception as exc:
            supabase_status = f"error: {exc}"

    return {
        "status": "ok" if supabase_status == "ok" else "degraded",
        "python_version": f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}",
        "database": "supabase",
        "supabase_status": supabase_status,
        "bookings_count": bookings_count,
        "sump_auto_book_threshold_pct": SUMP_AUTO_BOOK_THRESHOLD_PCT,
        "split_tanker_radius_meters": SPLIT_TANKER_RADIUS_METERS,
        "ws_connections": ws_manager.connection_counts(),
        "env_configured": {
            "TELEGRAM_BOT_TOKEN": bool(os.getenv("TELEGRAM_BOT_TOKEN")),
            "ORS_API_KEY": bool(os.getenv("ORS_API_KEY")),
            "SUPABASE_URL": bool(os.getenv("SUPABASE_URL")),
            "SUPABASE_SERVICE_ROLE_KEY": bool(os.getenv("SUPABASE_SERVICE_ROLE_KEY")),
        },
    }


# ---------------------------------------------------------------------------
# Role-Based Authentication Endpoints
# ---------------------------------------------------------------------------

@app.post("/api/auth/signup")
async def auth_signup(req: SignupRequest) -> Dict[str, Any]:
    """Create a role-specific Resident, Driver, or BWSSB Admin account in Supabase and issue a JWT."""
    return register_user(req)


@app.post("/api/auth/login")
async def auth_login(req: LoginRequest) -> Dict[str, Any]:
    """Verify credentials against Supabase users store and issue a signed JWT."""
    return authenticate_user(req.email_or_phone, req.password)


@app.get("/api/auth/me")
async def auth_me(current_user: Dict[str, Any] = Depends(get_current_user)) -> Dict[str, Any]:
    """Return the currently authenticated user profile from the Bearer JWT."""
    return {"user": current_user}


# ---------------------------------------------------------------------------
# Geospatial, Tariff & Split-Tanker Pool Endpoints
# ---------------------------------------------------------------------------

@app.get("/api/localities")
async def get_localities() -> Dict[str, Any]:
    """Return Bengaluru localities with coordinates, assigned sources, and Haversine distances."""
    items = []
    for loc, profile in LOCALITIES.items():
        potable = WATER_SOURCES[profile.potable_source_id]
        stp = WATER_SOURCES[profile.stp_source_id]
        items.append(
            {
                "locality": loc,
                "ward": profile.ward,
                "rwa_name": profile.rwa_name,
                "lat": profile.lat,
                "lon": profile.lon,
                "potable_source": {
                    "source_id": potable.source_id,
                    "name": potable.name,
                    "lat": potable.lat,
                    "lon": potable.lon,
                    "tds_ppm": potable.tds_ppm,
                    "distance_km": round(
                        haversine_km(potable.lat, potable.lon, profile.lat, profile.lon), 2
                    ),
                },
                "stp_source": {
                    "source_id": stp.source_id,
                    "name": stp.name,
                    "lat": stp.lat,
                    "lon": stp.lon,
                    "tds_ppm": stp.tds_ppm,
                    "distance_km": round(
                        haversine_km(stp.lat, stp.lon, profile.lat, profile.lon), 2
                    ),
                },
            }
        )
    return {"localities": items}


@app.get("/api/tariff")
async def get_dynamic_tariff(
    locality: str = Query(default="Bellandur"),
    capacity_liters: int = Query(default=6000),
    water_type: str = Query(default="potable"),
    lat: Optional[float] = Query(default=None),
    lon: Optional[float] = Query(default=None),
) -> Dict[str, Any]:
    """Compute dynamic BWSSB distance-slab tariff using real Haversine distance."""
    try:
        return calculate_bwssb_tariff(
            locality=locality,
            capacity_liters=capacity_liters,
            water_type=water_type,
            dest_lat=lat,
            dest_lon=lon,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/pool/matches")
async def get_pool_matches(
    locality: str = Query(default="Bellandur"),
    water_type: str = Query(default="potable"),
    requested_liters: int = Query(default=3000),
    lat: Optional[float] = Query(default=None),
    lon: Optional[float] = Query(default=None),
) -> Dict[str, Any]:
    """Find open Split-Tanker pools within 500m Haversine radius in the same quality tier."""
    try:
        profile = get_locality_profile(locality)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    req_lat = lat if lat is not None else profile.lat
    req_lon = lon if lon is not None else profile.lon
    candidates = list_bookings()
    matches = find_split_tanker_matches(
        req_lat=req_lat,
        req_lon=req_lon,
        water_type=water_type,
        requested_liters=requested_liters,
        candidate_trips=candidates,
        radius_meters=SPLIT_TANKER_RADIUS_METERS,
    )
    return {
        "locality": profile.locality,
        "radius_meters": SPLIT_TANKER_RADIUS_METERS,
        "requested_liters": requested_liters,
        "water_type": water_type,
        "matches_count": len(matches),
        "matches": matches,
    }


@app.post("/api/pool/join")
async def join_pool(req: PoolJoinRequest) -> Dict[str, Any]:
    """Join an existing 500m Split-Tanker pool and broadcast update to Resident, Driver, and Admin."""
    try:
        profile = get_locality_profile(req.locality)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    dest_lat = req.lat if req.lat is not None else profile.lat
    dest_lon = req.lon if req.lon is not None else profile.lon
    rwa_name = req.rwa_name or profile.rwa_name

    updated = _join_existing_pool(
        pool_booking_id=req.pool_booking_id,
        rwa_name=rwa_name,
        requested_liters=req.requested_liters,
        dest_lat=dest_lat,
        dest_lon=dest_lon,
    )

    await ws_manager.broadcast_event(
        "pool_matched",
        {
            "booking": updated,
            "admin_summary": build_admin_dashboard_payload()["kpis"],
        },
    )
    dispatches = await notify_drivers_of_booking(updated)
    return {"status": "pooled", "booking": updated, "driver_notifications": dispatches}


# ---------------------------------------------------------------------------
# Bookings & Dispatch Endpoints
# ---------------------------------------------------------------------------

@app.get("/api/bookings")
async def get_bookings(locality: Optional[str] = Query(default=None)) -> Dict[str, Any]:
    """Return persisted bookings from Supabase."""
    items = list_bookings(locality=locality)
    return {"count": len(items), "bookings": items}


@app.post("/api/bookings")
async def create_booking(req: BookingCreateRequest) -> Dict[str, Any]:
    """Create a regulated tanker booking in Supabase (or match a 500m Split-Tanker pool)."""
    try:
        profile = get_locality_profile(req.locality)
        tariff = calculate_bwssb_tariff(
            locality=req.locality,
            capacity_liters=req.capacity_liters,
            water_type=req.water_type,
            dest_lat=req.lat,
            dest_lon=req.lon,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    rwa_name = req.rwa_name or profile.rwa_name
    dest_lat = tariff["dest_lat"]
    dest_lon = tariff["dest_lon"]

    if req.allow_pool and req.capacity_liters == 3000:
        matches = find_split_tanker_matches(
            req_lat=dest_lat,
            req_lon=dest_lon,
            water_type=req.water_type,
            requested_liters=req.capacity_liters,
            candidate_trips=list_bookings(),
            radius_meters=SPLIT_TANKER_RADIUS_METERS,
        )
        if matches:
            best_match = matches[0]
            updated = _join_existing_pool(
                pool_booking_id=best_match["booking_id"],
                rwa_name=rwa_name,
                requested_liters=req.capacity_liters,
                dest_lat=dest_lat,
                dest_lon=dest_lon,
            )
            await ws_manager.broadcast_event(
                "pool_matched",
                {
                    "booking": updated,
                    "match": best_match,
                    "admin_summary": build_admin_dashboard_payload()["kpis"],
                },
            )
            dispatches = await notify_drivers_of_booking(updated)
            return {
                "status": "pool_matched",
                "pool_matched": True,
                "match_distance_meters": best_match["distance_meters"],
                "booking": updated,
                "driver_notifications": dispatches,
            }

    booking_id = f"TRP-{random.randint(1000, 9999)}"
    driver_name, vehicle_no = random.choice(FLEET_POOL)
    drivers = list_drivers()
    driver_uuid = drivers[0]["id"] if drivers else None

    is_partial_pool = req.capacity_liters == 3000 and req.open_new_pool
    tanker_capacity = 6000 if is_partial_pool else req.capacity_liters
    full_tariff = (
        calculate_bwssb_tariff(req.locality, 6000, req.water_type, dest_lat, dest_lon)
        if is_partial_pool
        else tariff
    )
    fare_inr = (
        compute_proportional_pool_share(full_tariff["total_fare_inr"], 3000, 6000)
        if is_partial_pool
        else tariff["total_fare_inr"]
    )
    pool_id = f"POOL-{random.randint(400, 999)}" if is_partial_pool else None
    remaining_pool = 3000 if is_partial_pool else 0
    status = "Pool Open (3,000L Left)" if is_partial_pool else "Dispatched"
    otp_code = f"{random.randint(1000, 9999)}"
    participants = [{"rwa_name": rwa_name, "liters": req.capacity_liters, "share_inr": fare_inr}]

    booking = insert_booking(
        {
            "id": booking_id,
            "resident_id": req.resident_id,
            "driver_id": driver_uuid,
            "rwa_name": rwa_name,
            "locality": profile.locality,
            "water_type": tariff["water_type"],
            "volume_liters": req.capacity_liters,
            "fare_inr": fare_inr,
            "distance_km": tariff["distance_km"],
            "is_pooled": is_partial_pool,
            "station_id": tariff["source_id"],
            "status": status,
            "geofence_state": "EN_ROUTE_TO_SOURCE",
            "delivery_otp": otp_code,
        },
        lat=dest_lat,
        lon=dest_lon,
        tanker_capacity_liters=tanker_capacity,
        full_tanker_fare_inr=full_tariff["total_fare_inr"],
        driver_name=driver_name,
        vehicle_no=vehicle_no,
        eta_mins=tariff["estimated_eta_mins"],
        pool_id=pool_id,
        is_pool_open=is_partial_pool,
        remaining_pool_liters=remaining_pool,
        pool_participants=participants,
    )

    insert_driver_message(
        booking_id,
        "bot",
        f"ನಮಸ್ಕಾರ {driver_name}! ಹೊಸ ಟ್ಯಾಂಕರ್ ಬುಕಿಂಗ್ #{booking_id}: {rwa_name} ({req.capacity_liters:,}L, {tariff['distance_km']} km). ದರ: ₹{fare_inr}.",
    )

    await ws_manager.broadcast_event(
        "booking_created",
        {
            "booking": booking,
            "admin_summary": build_admin_dashboard_payload()["kpis"],
        },
    )
    dispatches = await notify_drivers_of_booking(booking)
    return {
        "status": "created",
        "pool_matched": False,
        "booking": booking,
        "driver_notifications": dispatches,
    }


@app.patch("/api/bookings/{booking_id}/status")
async def update_booking_status(booking_id: str, req: DriverStatusUpdateRequest) -> Dict[str, Any]:
    """Update booking status in Supabase and broadcast to Resident and Admin views."""
    existing = get_booking(booking_id)
    if not existing:
        raise HTTPException(status_code=404, detail=f"Booking '{booking_id}' not found")

    delivery_verified = existing["delivery_geofence_verified"]
    if req.driver_lat is not None and req.driver_lon is not None:
        in_fence, _dist = is_within_geofence(
            req.driver_lat,
            req.driver_lon,
            existing["lat"],
            existing["lon"],
            DELIVERY_GEOFENCE_METERS,
        )
        delivery_verified = delivery_verified or in_fence

    now = utc_now_iso()
    eta_mins = 0 if req.status in ("Completed", "Arrived at Sump", "DELIVERED") else existing["eta_mins"]
    fields: Dict[str, Any] = {"status": req.status}
    if req.status in ("Completed", "DELIVERED"):
        fields["delivered_at"] = now

    updated = update_booking(
        booking_id,
        fields,
        eta_mins=eta_mins,
        delivery_geofence_verified=delivery_verified,
        is_pool_open=False,
        updated_at=now,
    )

    if req.message:
        insert_driver_message(booking_id, "driver", req.message)
    elif req.status in ("Completed", "DELIVERED"):
        insert_driver_message(
            booking_id,
            "driver",
            f"ನೀರು ಅನ್‌ಲೋಡ್ ಆಗಿದೆ - Delivery #{booking_id} Completed (₹{updated['fare_inr']} UPI Paid)",
        )

    await ws_manager.broadcast_event(
        "booking_updated",
        {
            "booking": updated,
            "admin_summary": build_admin_dashboard_payload()["kpis"],
        },
    )
    return {"status": "updated", "booking": updated}


@app.post("/api/geofence/verify")
async def verify_geofence(req: GeofenceVerifyRequest) -> Dict[str, Any]:
    """Verify 50m borewell source geofence or 30m RWA sump delivery geofence and log in Supabase."""
    existing = get_booking(req.booking_id)
    if not existing:
        raise HTTPException(status_code=404, detail=f"Booking '{req.booking_id}' not found")

    if req.checkpoint == "source":
        center_lat, center_lon = existing["source_lat"], existing["source_lon"]
        radius = SOURCE_GEOFENCE_METERS
    else:
        center_lat, center_lon = existing["lat"], existing["lon"]
        radius = DELIVERY_GEOFENCE_METERS

    inside, dist_m = is_within_geofence(req.lat, req.lon, center_lat, center_lon, radius)
    now = utc_now_iso()
    if inside:
        if req.checkpoint == "source":
            update_booking(
                req.booking_id,
                {"source_verified_at": now, "geofence_state": "SOURCE_VERIFIED_EXIT"},
                updated_at=now,
            )
        else:
            update_booking(
                req.booking_id,
                {"delivered_at": now},
                delivery_geofence_verified=True,
                upi_escrow_unlocked=True,
                updated_at=now,
            )

    record_geofence_log(
        booking_id=req.booking_id,
        station_id=existing["source_id"],
        event_type=f"VERIFY_{req.checkpoint.upper()}",
        lat=req.lat,
        lon=req.lon,
        distance_meters=dist_m,
        verified=inside,
    )

    updated = get_booking(req.booking_id)
    await ws_manager.broadcast_event(
        "geofence_verified",
        {
            "booking_id": req.booking_id,
            "checkpoint": req.checkpoint,
            "verified": inside,
            "distance_meters": dist_m,
            "radius_meters": radius,
            "booking": updated,
        },
    )
    return {
        "booking_id": req.booking_id,
        "checkpoint": req.checkpoint,
        "verified": inside,
        "distance_meters": dist_m,
        "radius_meters": radius,
    }


@app.get("/api/stations")
async def get_verified_stations(locality: Optional[str] = Query(default=None)) -> Dict[str, Any]:
    """Return verified Bengaluru borewell, Cauvery, and STP stations from Supabase filling_stations."""
    try:
        db_stations = list_filling_stations(locality=locality)
        stations = [
            {
                "station_id": s["id"],
                "name": s["name"],
                "locality": s["locality"],
                "station_type": "stp" if s["water_type"] == "stp" else ("cauvery" if "Cauvery" in s["name"] else "borewell"),
                "water_type": s["water_type"],
                "lat": s["lat"],
                "lon": s["lon"],
                "tds_ppm": s["tds_ppm"],
                "daily_cap_kl": s["daily_quota_kl"],
                "extracted_today_kl": s["extracted_today_kl"],
                "geofence_radius_m": SOURCE_GEOFENCE_METERS,
                "verified": bool(s.get("is_active", True)),
            }
            for s in db_stations
        ]
    except Exception:
        stations = get_all_verified_stations()
        if locality:
            stations = [s for s in stations if s["locality"].lower() == locality.strip().lower()]

    return {
        "geofence_radius_m": SOURCE_GEOFENCE_METERS,
        "count": len(stations),
        "stations": stations,
    }


@app.post("/api/route/hgv")
async def get_hgv_route(req: HgvRouteRequest) -> Dict[str, Any]:
    """Proxy OpenRouteService driving-hgv (12t, 2.5m width) with wide-road Bengaluru fallback."""
    ors_key = (os.getenv("ORS_API_KEY") or "").strip()
    use_ors = bool(ors_key and ors_key != "your_openrouteservice_api_key_here")
    end_lon = req.end_lon if req.end_lon is not None else req.start_lon

    if use_ors:
        ors_url = "https://api.openrouteservice.org/v2/directions/driving-hgv/geojson"
        body = {
            "coordinates": [[req.start_lon, req.start_lat], [end_lon, req.end_lat]],
            "options": {
                "vehicle_type": "hgv",
                "profile_params": {
                    "restrictions": {
                        "weight": req.vehicle_weight_tons,
                        "width": req.vehicle_width_m,
                        "height": 3.5,
                        "length": 8.0,
                    }
                },
            },
        }
        try:
            async with httpx.AsyncClient(timeout=8.0) as client:
                resp = await client.post(
                    ors_url,
                    json=body,
                    headers={"Authorization": ors_key, "Content-Type": "application/json"},
                )
                if resp.status_code == 200:
                    geojson = resp.json()
                    feat = geojson["features"][0]
                    raw_coords = feat["geometry"]["coordinates"]
                    coords = [[pt[1], pt[0]] for pt in raw_coords]
                    summary = feat["properties"]["summary"]
                    step_indices = [
                        max(1, len(coords) // 4),
                        max(1, len(coords) // 2),
                        max(1, (3 * len(coords)) // 4),
                    ]
                    waypoints = [
                        (coords[idx][0], coords[idx][1])
                        for idx in dict.fromkeys(step_indices)
                        if idx < len(coords) - 1
                    ]
                    return {
                        "route_source": "openrouteservice-hgv",
                        "constraints": {
                            "weight_tons": req.vehicle_weight_tons,
                            "width_meters": req.vehicle_width_m,
                        },
                        "coordinates": coords,
                        "waypoints": [[lat, lon] for lat, lon in waypoints],
                        "distance_km": round(summary["distance"] / 1000.0, 2),
                        "duration_mins": max(5, round(summary["duration"] / 60.0)),
                        "advisory": "ORS driving-hgv verified wide-road route (12t, 2.5m clearance)",
                        "google_maps_url": build_google_maps_hgv_url(
                            req.start_lat, req.start_lon, req.end_lat, end_lon, waypoints
                        ),
                    }
        except Exception:
            pass

    fallback = compute_hgv_fallback_route(
        req.start_lat, req.start_lon, req.end_lat, end_lon, locality=req.locality
    )
    return {
        "route_source": "bengaluru-hgv-arterial",
        "constraints": {
            "weight_tons": req.vehicle_weight_tons,
            "width_meters": req.vehicle_width_m,
        },
        **fallback,
    }


@app.post("/api/telemetry/gps")
async def ingest_gps_telemetry(req: GpsTelemetryRequest) -> Dict[str, Any]:
    """Evaluate tanker GPS against 50m/30m geofences, audit in Supabase, and broadcast live."""
    try:
        return await process_gps_telemetry(
            booking_id=req.booking_id,
            lat=req.lat,
            lon=req.lon,
            station_id=req.station_id,
            reset=req.reset,
        )
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


# ---------------------------------------------------------------------------
# Sump Telemetry (Supabase sump_telemetry + Strict 20% Threshold) & Borewell Queue
# ---------------------------------------------------------------------------

@app.get("/api/sump")
async def get_sump(locality: str = Query(default="Bellandur")) -> Dict[str, Any]:
    """Return latest sump telemetry state from Supabase and 24h forecast."""
    try:
        profile = get_locality_profile(locality)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    sump_state = get_sump_state(profile.locality)
    sump_state["forecast"] = compute_sump_24h_forecast(sump_state)
    return sump_state


async def _process_sump_telemetry_update(
    locality: str,
    sump_percent: int,
    auto_schedule_enabled: Optional[bool] = None,
    source: str = "manual_dipstick",
    sensor_id: Optional[str] = None,
    note: Optional[str] = None,
) -> Dict[str, Any]:
    """Shared handler persisting sump readings in Supabase and auto-dispatching at <= 20%."""
    try:
        profile = get_locality_profile(locality)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    current_sump = get_sump_state(profile.locality)
    flags = _AUTO_SCHEDULE_BY_LOCALITY.setdefault(
        profile.locality, {"auto_schedule_enabled": True, "auto_triggered": False}
    )
    auto_enabled = (
        auto_schedule_enabled
        if auto_schedule_enabled is not None
        else flags["auto_schedule_enabled"]
    )
    flags["auto_schedule_enabled"] = auto_enabled

    is_critical = sump_percent <= SUMP_AUTO_BOOK_THRESHOLD_PCT
    should_auto_dispatch = is_critical and auto_enabled and not flags["auto_triggered"]
    flags["auto_triggered"] = True if should_auto_dispatch else (flags["auto_triggered"] if is_critical else False)

    cap = int(current_sump.get("capacity_liters", 10000))
    liters = round((sump_percent / 100.0) * cap)
    source_mode_map = {
        "esp32_mqtt": "esp32_ultrasonic",
        "manual_dipstick": "manual_dipstick",
        "slider": "demo_slider",
    }
    sump_state = record_sump_reading(
        locality=profile.locality,
        level_percent=sump_percent,
        volume_liters=liters,
        source_mode=source_mode_map.get(source, source),
    )
    forecast = compute_sump_24h_forecast(sump_state)
    sump_state["forecast"] = forecast
    auto_booking: Optional[Dict[str, Any]] = None

    if should_auto_dispatch:
        tariff = calculate_bwssb_tariff(profile.locality, 6000, "potable")
        auto_id = f"AUTO-{random.randint(100, 999)}"
        driver_name, vehicle_no = ("Suresh Gowda (ML Auto)", "KA-05-AG-9104")
        participants = [
            {
                "rwa_name": profile.rwa_name,
                "liters": 6000,
                "share_inr": tariff["total_fare_inr"],
            }
        ]
        auto_booking = insert_booking(
            {
                "id": auto_id,
                "rwa_name": profile.rwa_name,
                "locality": profile.locality,
                "water_type": "potable",
                "volume_liters": 6000,
                "fare_inr": tariff["total_fare_inr"],
                "distance_km": tariff["distance_km"],
                "is_pooled": False,
                "station_id": tariff["source_id"],
                "status": "Auto-Dispatched",
                "geofence_state": "EN_ROUTE_TO_SOURCE",
                "delivery_otp": f"{random.randint(1000, 9999)}",
            },
            lat=tariff["dest_lat"],
            lon=tariff["dest_lon"],
            driver_name=driver_name,
            vehicle_no=vehicle_no,
            eta_mins=tariff["estimated_eta_mins"],
            pool_participants=participants,
        )
        insert_driver_message(
            auto_id,
            "bot",
            f"⚡ ML Auto-Dispatch #{auto_id}: {profile.rwa_name} sump <= {SUMP_AUTO_BOOK_THRESHOLD_PCT}% ({source}). 6,000L assigned at ₹{tariff['total_fare_inr']}.",
        )
        await ws_manager.broadcast_event(
            "booking_created",
            {
                "booking": auto_booking,
                "reason": f"sump_below_{SUMP_AUTO_BOOK_THRESHOLD_PCT}_pct",
                "admin_summary": build_admin_dashboard_payload()["kpis"],
            },
        )
        await notify_drivers_of_booking(auto_booking)

    telemetry_log = {
        "id": sump_state.get("id"),
        "locality": profile.locality,
        "source": source,
        "sump_percent": sump_percent,
        "liters": liters,
        "recorded_at": sump_state.get("updated_at"),
    }
    await ws_manager.broadcast_event(
        "sump_updated",
        {"sump": sump_state, "forecast": forecast, "source": source, "telemetry_log": telemetry_log},
    )
    return {
        "sump": sump_state,
        "forecast": forecast,
        "source": source,
        "telemetry_log": telemetry_log,
        "auto_dispatched": auto_booking is not None,
        "auto_booking": auto_booking,
    }


@app.post("/api/sump/telemetry")
async def update_sump_telemetry(req: SumpTelemetryRequest) -> Dict[str, Any]:
    """Update sump level in Supabase; auto-dispatch 6,000L tanker at <= 20%."""
    return await _process_sump_telemetry_update(
        locality=req.locality,
        sump_percent=req.sump_percent,
        auto_schedule_enabled=req.auto_schedule_enabled,
        source="slider",
    )


@app.post("/api/telemetry")
async def ingest_unified_telemetry(req: UnifiedTelemetryRequest) -> Dict[str, Any]:
    """Ingest ESP32 MQTT stream or Manual Dipstick Log into Supabase sump_telemetry."""
    current_sump = get_sump_state(req.locality)
    cap = max(1, int(current_sump.get("capacity_liters", 10000)))
    if req.sump_percent is not None:
        pct = req.sump_percent
    elif req.liters is not None:
        pct = max(0, min(100, round((req.liters / cap) * 100)))
    else:
        raise HTTPException(status_code=400, detail="Provide either sump_percent or liters")

    return await _process_sump_telemetry_update(
        locality=req.locality,
        sump_percent=pct,
        auto_schedule_enabled=req.auto_schedule_enabled,
        source=req.source,
        sensor_id=req.sensor_id,
        note=req.note,
    )


@app.get("/api/telemetry/forecast")
async def get_telemetry_forecast(locality: str = Query(default="Bellandur")) -> Dict[str, Any]:
    """Return 24-hour lagged vs predicted sump depletion curve from Supabase telemetry."""
    try:
        profile = get_locality_profile(locality)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    sump_state = get_sump_state(profile.locality)
    return compute_sump_24h_forecast(sump_state)


@app.get("/api/borewell/slots")
async def get_borewell_slots() -> Dict[str, Any]:
    return {"slots": list_borewell_slots()}


@app.post("/api/borewell/slots/{slot_id}/claim")
async def claim_borewell_slot(
    slot_id: int, holder: str = Query(default="Prestige Lakeside RWA (Active)")
) -> Dict[str, Any]:
    try:
        updated = claim_borewell_slot_record(slot_id, holder)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not updated:
        raise HTTPException(status_code=404, detail="Borewell slot not found")

    await ws_manager.broadcast_event("borewell_slot_claimed", {"slot": updated})
    return {"status": "claimed", "slot": updated}


# ---------------------------------------------------------------------------
# Driver & BWSSB Civic Admin View Endpoints
# ---------------------------------------------------------------------------

@app.get("/api/driver/trips")
async def get_driver_trips() -> Dict[str, Any]:
    bookings = list_bookings()
    messages = list_driver_messages()
    return {"count": len(bookings), "trips": bookings, "messages": messages}


@app.post("/api/driver/messages")
async def post_driver_message(req: DriverQuickMessageRequest) -> Dict[str, Any]:
    msg = insert_driver_message(req.trip_id, req.sender, req.message)
    await ws_manager.broadcast_event("driver_message", {"message": msg})
    return {"status": "sent", "message": msg}


@app.get("/api/driver/list")
async def get_registered_drivers() -> Dict[str, Any]:
    drivers = list_drivers()
    return {"count": len(drivers), "drivers": drivers}


@app.post("/api/driver/register")
async def register_driver_language(req: DriverRegisterRequest) -> Dict[str, Any]:
    driver = upsert_driver_telegram(
        chat_id=req.chat_id,
        name=req.name,
        lang_code=req.lang_code,
        vehicle_no=req.vehicle_no,
    )
    return {"status": "registered", "driver": driver}


@app.post("/api/driver/confirm-filling")
async def driver_confirm_filling(req: DriverConfirmFillingRequest) -> Dict[str, Any]:
    """Confirm filling complete only if tanker is within 50m of a verified station."""
    res = await confirm_filling_complete(
        booking_id=req.booking_id,
        lat=req.lat,
        lon=req.lon,
        driver_chat_id=req.driver_chat_id,
    )
    if res.get("blocked"):
        return JSONResponse(status_code=403, content=res)
    if not res.get("ok"):
        raise HTTPException(status_code=404, detail=res.get("error", "Booking not found"))
    return res


@app.post("/api/driver/action/{booking_id}/{action}")
async def driver_quick_action(
    booking_id: str,
    action: str,
    driver_chat_id: Optional[str] = Query(default=None),
) -> Dict[str, Any]:
    """Trigger one-tap driver status action (delay, gate, unload) synced over WebSocket."""
    res = await handle_driver_status_action(booking_id, action, driver_chat_id=driver_chat_id)
    if res.get("error"):
        raise HTTPException(status_code=400, detail=res["error"])
    return res


@app.post("/api/driver/verify-otp")
async def driver_verify_otp(req: DriverVerifyOtpRequest) -> Dict[str, Any]:
    """4-digit security OTP fallback to complete unload and release UPI escrow."""
    res = await verify_delivery_otp(req.booking_id, req.otp, driver_chat_id=req.driver_chat_id)
    if not res.get("ok"):
        raise HTTPException(status_code=400, detail=res.get("error", "Invalid OTP"))
    return res


@app.post("/api/resident/link-telegram")
async def link_resident_telegram(req: ResidentLinkRequest) -> Dict[str, Any]:
    """Optional resident Telegram subscription for verified-source alerts."""
    try:
        profile = get_locality_profile(req.locality)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    sub = upsert_resident_subscription(
        chat_id=req.chat_id,
        locality=profile.locality,
        rwa_name=req.rwa_name or profile.rwa_name,
    )
    return {"status": "linked", "subscription": sub}


@app.get("/api/admin/dashboard")
async def get_admin_dashboard() -> Dict[str, Any]:
    return build_admin_dashboard_payload()


@app.post("/api/admin/reserve-dispatch")
async def dispatch_admin_reserve(req: AdminReserveDispatchRequest) -> Dict[str, Any]:
    payload = {
        "wards": req.wards,
        "tanker_count": req.tanker_count,
        "message": f"{req.tanker_count} Sanchari Cauvery reserve tankers allocated to {', '.join(req.wards)}.",
    }
    await ws_manager.broadcast_event("admin_reserve_dispatched", payload)
    return {"status": "dispatched", **payload}


# ---------------------------------------------------------------------------
# WebSocket Endpoints (Multi-Role Live Sync)
# ---------------------------------------------------------------------------

async def _handle_role_websocket(websocket: WebSocket, role: str) -> None:
    connected_role = await ws_manager.connect(websocket, role)
    try:
        try:
            bookings = list_bookings()
            sump = get_sump_state("Bellandur")
            admin = build_admin_dashboard_payload()
        except Exception:
            bookings = []
            sump = {"locality": "Bellandur", "current_percent": 38, "capacity_liters": 10000}
            admin = {"kpis": {}, "wards": [], "security_alerts": [], "recent_bookings": []}

        snapshot = {
            "event": "snapshot",
            "role": connected_role,
            "timestamp": utc_now_iso(),
            "data": {
                "bookings": bookings,
                "stations": get_all_verified_stations(),
                "sump": sump,
                "borewell_slots": list_borewell_slots(),
                "driver_messages": list_driver_messages(),
                "admin": admin,
            },
        }
        await websocket.send_text(json.dumps(snapshot))

        while True:
            raw = await websocket.receive_text()
            if raw.strip().lower() == "ping":
                await websocket.send_text(json.dumps({"event": "pong", "timestamp": utc_now_iso()}))
    except WebSocketDisconnect:
        ws_manager.disconnect(websocket, connected_role)
    except Exception:
        ws_manager.disconnect(websocket, connected_role)


@app.websocket("/ws/{role}")
async def websocket_role_endpoint(websocket: WebSocket, role: str) -> None:
    """Role-specific WebSocket stream (/ws/resident, /ws/driver, /ws/admin, /ws/all)."""
    await _handle_role_websocket(websocket, role)


@app.websocket("/ws")
async def websocket_default_endpoint(websocket: WebSocket) -> None:
    """Default WebSocket stream receiving all multi-role TankTrack updates."""
    await _handle_role_websocket(websocket, "all")
