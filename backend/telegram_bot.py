"""Async python-telegram-bot (v21+) driver workflow backed by Supabase and WebSockets."""

from __future__ import annotations

import json
import logging
import os
import random
import re
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional, Union

from telegram import ForceReply, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from backend.geo import (
    DELIVERY_GEOFENCE_METERS,
    SOURCE_GEOFENCE_METERS,
    WATER_SOURCES,
    advance_geofence_state,
    compute_hgv_fallback_route,
    get_locality_profile,
    haversine_meters,
)
from backend.models import (
    SUMP_AUTO_BOOK_THRESHOLD_PCT,
    _AUTO_SCHEDULE_BY_LOCALITY,
    compute_sump_24h_forecast,
    get_booking,
    get_driver_by_chat_id,
    get_sump_state,
    increment_station_extraction,
    insert_driver_message,
    list_bookings,
    list_drivers,
    list_resident_subscriptions,
    record_geofence_log,
    record_sump_reading,
    update_booking,
    upsert_driver_telegram,
    upsert_resident_subscription,
    utc_now_iso,
)

logger = logging.getLogger("tanktrack.telegram")

I18N_PATH = Path(__file__).resolve().parent / "i18n.json"
with I18N_PATH.open("r", encoding="utf-8") as _f:
    I18N_STRINGS: Dict[str, Dict[str, str]] = json.load(_f)

WsBroadcaster = Callable[[str, Dict[str, Any], Optional[List[str]]], Awaitable[None]]

_bot_app: Optional[Application] = None
_ws_broadcaster: Optional[WsBroadcaster] = None
_PENDING_OTP_TRIP_BY_CHAT: Dict[str, str] = {}


def set_ws_broadcaster(broadcaster: WsBroadcaster) -> None:
    """Register FastAPI WebSocket broadcast coroutine for real-time portal sync."""
    global _ws_broadcaster
    _ws_broadcaster = broadcaster


async def _broadcast(
    event_type: str,
    payload: Dict[str, Any],
    target_roles: Optional[List[str]] = None,
) -> None:
    if _ws_broadcaster is not None:
        await _ws_broadcaster(event_type, payload, target_roles)


def t(lang_code: str, key: str, **kwargs: Any) -> str:
    """Lookup localized string in kn/hi/en/te with English fallback."""
    lang = lang_code if lang_code in I18N_STRINGS else "en"
    template = I18N_STRINGS[lang].get(key) or I18N_STRINGS["en"].get(key, key)
    try:
        return template.format(**kwargs)
    except Exception:
        return template


def build_language_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("ಕನ್ನಡ (Kannada)", callback_data="lang:kn"),
                InlineKeyboardButton("हिन्दी (Hindi)", callback_data="lang:hi"),
            ],
            [
                InlineKeyboardButton("English", callback_data="lang:en"),
                InlineKeyboardButton("తెలుగు (Telugu)", callback_data="lang:te"),
            ],
        ]
    )


def build_trip_offer_keyboard(lang_code: str, booking_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    t(lang_code, "btn_accept_trip"), callback_data=f"trip_accept:{booking_id}"
                ),
                InlineKeyboardButton(
                    t(lang_code, "btn_reject_trip"), callback_data=f"trip_reject:{booking_id}"
                ),
            ]
        ]
    )


def build_station_confirm_keyboard(lang_code: str, booking_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    t(lang_code, "btn_confirm_filling"),
                    callback_data=f"fill_complete:{booking_id}",
                )
            ]
        ]
    )


def build_driver_status_keyboard(lang_code: str, booking_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    t(lang_code, "btn_traffic_delay"), callback_data=f"status_delay:{booking_id}"
                ),
                InlineKeyboardButton(
                    t(lang_code, "btn_reached_gate"), callback_data=f"status_gate:{booking_id}"
                ),
            ],
            [
                InlineKeyboardButton(
                    t(lang_code, "btn_confirm_unload"), callback_data=f"status_unload:{booking_id}"
                )
            ],
        ]
    )


def build_enter_otp_keyboard(lang_code: str, booking_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    t(lang_code, "btn_enter_otp"),
                    callback_data=f"prompt_otp:{booking_id}",
                )
            ]
        ]
    )


async def _send_telegram_message(
    chat_id: str,
    text: str,
    reply_markup: Optional[Union[InlineKeyboardMarkup, ForceReply]] = None,
) -> bool:
    """Send a Telegram message if the live bot is running and chat_id is numeric."""
    if _bot_app is None:
        return False
    if not str(chat_id).lstrip("-").isdigit():
        return False
    try:
        await _bot_app.bot.send_message(
            chat_id=int(chat_id),
            text=text,
            reply_markup=reply_markup,
        )
        return True
    except Exception as exc:
        logger.warning("Failed sending Telegram message to %s: %s", chat_id, exc)
        return False


def _find_driver_active_booking(driver_chat_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
    bookings = list_bookings()
    if driver_chat_id:
        for b in bookings:
            if (
                str(b.get("accepted_driver_chat_id") or "") == str(driver_chat_id)
                and b.get("status") not in ("Completed", "Cancelled", "DELIVERED")
            ):
                return b
    for b in bookings:
        if b.get("status") not in ("Completed", "Cancelled", "DELIVERED"):
            return b
    return bookings[0] if bookings else None


def _find_driver_otp_booking(driver_chat_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Prefer a trip awaiting OTP at ARRIVED_AT_RESIDENCE, then driver's active trip."""
    pending_trip_id = _PENDING_OTP_TRIP_BY_CHAT.get(str(driver_chat_id or ""))
    if pending_trip_id:
        b = get_booking(pending_trip_id)
        if b and b.get("status") not in ("Completed", "Cancelled", "DELIVERED"):
            return b

    bookings = list_bookings()
    for b in bookings:
        if (
            b.get("geofence_state") == "ARRIVED_AT_RESIDENCE"
            and b.get("status") not in ("Completed", "Cancelled", "DELIVERED")
        ):
            if not driver_chat_id or str(b.get("accepted_driver_chat_id") or "") == str(driver_chat_id):
                return b
    for b in bookings:
        if (
            b.get("geofence_state") == "ARRIVED_AT_RESIDENCE"
            and b.get("status") not in ("Completed", "Cancelled", "DELIVERED")
        ):
            return b
    return _find_driver_active_booking(driver_chat_id)


# ---------------------------------------------------------------------------
# Push Notifications & Shared Geofence State / Escrow Engine
# ---------------------------------------------------------------------------

async def notify_drivers_of_booking(booking: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Push localized new-booking dispatch notifications with HGV link and Accept/Reject buttons."""
    route = compute_hgv_fallback_route(
        booking["source_lat"],
        booking["source_lon"],
        booking["lat"],
        booking["lon"],
        locality=booking.get("locality"),
    )
    water_tier = (
        f"Potable Water (TDS {booking['tds_ppm']} ppm)"
        if booking["water_type"] == "potable"
        else f"Treated STP Greywater (TDS {booking['tds_ppm']} ppm)"
    )

    drivers = list_drivers()
    dispatches: List[Dict[str, Any]] = []

    for drv in drivers:
        lang = drv.get("lang_code", "en")
        msg_text = t(
            lang,
            "new_booking_alert",
            trip_id=booking["id"],
            station_name=booking["source_name"],
            rwa_name=booking["rwa_name"],
            water_tier=water_tier,
            volume=f"{int(booking['capacity_liters']):,}",
            fare_inr=booking["fare_inr"],
            nav_url=route["google_maps_url"],
        )
        kb = build_trip_offer_keyboard(lang, booking["id"])
        sent_live = await _send_telegram_message(drv["chat_id"], msg_text, reply_markup=kb)
        dispatches.append(
            {
                "chat_id": drv["chat_id"],
                "driver_name": drv["name"],
                "lang_code": lang,
                "sent_live": sent_live,
                "message": msg_text,
            }
        )

    if dispatches:
        msg_record = insert_driver_message(booking["id"], "bot", dispatches[0]["message"])
        await _broadcast("driver_message", {"message": msg_record}, None)

    return dispatches


async def notify_station_entry(booking: Dict[str, Any]) -> None:
    """Send localized 50m geofence entry confirmation with [Confirm Filling Complete] button."""
    target_chat = booking.get("accepted_driver_chat_id")
    drivers = [get_driver_by_chat_id(target_chat)] if target_chat else list_drivers()
    drivers = [d for d in drivers if d]

    for drv in drivers:
        lang = drv.get("lang_code", "en")
        prompt = t(
            lang,
            "entered_station_prompt",
            trip_id=booking["id"],
            station_name=booking["source_name"],
            tds_ppm=booking["tds_ppm"],
        )
        kb = build_station_confirm_keyboard(lang, booking["id"])
        await _send_telegram_message(drv["chat_id"], prompt, reply_markup=kb)

    default_lang = drivers[0]["lang_code"] if drivers else "kn"
    msg_record = insert_driver_message(
        booking["id"],
        "bot",
        t(
            default_lang,
            "entered_station_prompt",
            trip_id=booking["id"],
            station_name=booking["source_name"],
            tds_ppm=booking["tds_ppm"],
        ),
    )
    await _broadcast("driver_message", {"message": msg_record}, None)


async def notify_resident_source_verified(booking: Dict[str, Any]) -> Dict[str, Any]:
    """Broadcast high-priority WebSocket alert to Resident view + optional linked resident Telegram."""
    verified_at = booking.get("source_verified_at") or utc_now_iso()
    alert_payload = {
        "booking_id": booking["id"],
        "locality": booking["locality"],
        "rwa_name": booking["rwa_name"],
        "station_id": booking["source_id"],
        "station_name": booking["source_name"],
        "tds_ppm": booking["tds_ppm"],
        "source_verified_at": verified_at,
        "eta_mins": booking["eta_mins"],
        "message": t(
            "en",
            "resident_verified_alert",
            trip_id=booking["id"],
            station_name=f"{booking['source_name']} ({booking['source_id']})",
            tds_ppm=booking["tds_ppm"],
            verified_at=verified_at,
            eta_mins=booking["eta_mins"],
        ),
        "booking": booking,
    }
    await _broadcast("source_verified_alert", alert_payload, ["resident", "driver", "admin", "all"])

    for sub in list_resident_subscriptions(booking["locality"]):
        await _send_telegram_message(sub["chat_id"], alert_payload["message"])

    return alert_payload


async def confirm_filling_complete(
    booking_id: str,
    lat: Optional[float] = None,
    lon: Optional[float] = None,
    driver_chat_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Verify tanker is inside a 50m verified station before marking source & TDS verified."""
    existing = get_booking(booking_id)
    if not existing:
        return {"ok": False, "error": f"Booking '{booking_id}' not found"}

    eval_lat = lat if lat is not None else existing.get("driver_lat")
    eval_lon = lon if lon is not None else existing.get("driver_lon")

    drv = get_driver_by_chat_id(driver_chat_id) if driver_chat_id else None
    lang = drv.get("lang_code", "en") if drv else "en"

    if eval_lat is None or eval_lon is None:
        nearest_dist_m = 9999.0
        matched_station = None
    else:
        nearest_dist_m = float("inf")
        matched_station = None
        for stn in WATER_SOURCES.values():
            d_m = haversine_meters(eval_lat, eval_lon, stn.lat, stn.lon)
            if d_m < nearest_dist_m:
                nearest_dist_m = d_m
                matched_station = stn
        nearest_dist_m = round(nearest_dist_m, 1)

    if matched_station is None or nearest_dist_m > SOURCE_GEOFENCE_METERS:
        log_row = record_geofence_log(
            booking_id=booking_id,
            station_id=existing["source_id"],
            event_type="UNVERIFIED_SOURCE_WARNING",
            lat=eval_lat,
            lon=eval_lon,
            distance_meters=nearest_dist_m,
            verified=False,
        )
        alert = {
            "id": log_row["id"],
            "booking_id": booking_id,
            "alert_type": "UNVERIFIED_SOURCE_WARNING",
            "severity": "HIGH",
            "message": (
                f"Unverified Source Warning: Trip #{booking_id} attempted fill confirmation "
                f"{nearest_dist_m}m outside any 50m verified station geofence."
            ),
            "lat": eval_lat,
            "lon": eval_lon,
            "distance_to_station_m": nearest_dist_m,
            "created_at": log_row["created_at"],
        }
        await _broadcast(
            "unverified_source_warning",
            {"alert": alert, "booking_id": booking_id, "distance_to_station_m": nearest_dist_m},
            ["admin", "resident", "driver", "all"],
        )
        blocked_text = t(lang, "filling_blocked_outside", trip_id=booking_id, distance_m=nearest_dist_m)
        if driver_chat_id:
            await _send_telegram_message(driver_chat_id, blocked_text)
        msg_rec = insert_driver_message(booking_id, "bot", blocked_text)
        await _broadcast("driver_message", {"message": msg_rec}, None)
        return {
            "ok": False,
            "verified": False,
            "blocked": True,
            "distance_to_station_m": nearest_dist_m,
            "alert": alert,
            "message": blocked_text,
        }

    now = utc_now_iso()
    updated = update_booking(
        booking_id,
        {
            "station_id": matched_station.source_id,
            "geofence_state": "SOURCE_VERIFIED_EXIT",
            "source_verified_at": now,
        },
        station_entry_at=existing.get("station_entry_at") or now,
        updated_at=now,
    )
    record_geofence_log(
        booking_id=booking_id,
        station_id=matched_station.source_id,
        event_type="SOURCE_VERIFIED_CONFIRM",
        lat=eval_lat,
        lon=eval_lon,
        distance_meters=nearest_dist_m,
        verified=True,
    )
    increment_station_extraction(matched_station.source_id, updated["capacity_liters"])

    confirm_text = t(
        lang,
        "filling_confirmed_exit",
        trip_id=booking_id,
        station_name=matched_station.name,
        tds_ppm=matched_station.tds_ppm,
        rwa_name=updated["rwa_name"],
    )
    if driver_chat_id:
        await _send_telegram_message(
            driver_chat_id,
            confirm_text,
            reply_markup=build_driver_status_keyboard(lang, booking_id),
        )

    msg_rec = insert_driver_message(booking_id, "driver", confirm_text)
    await _broadcast("driver_message", {"message": msg_rec}, None)
    await _broadcast("booking_updated", {"booking": updated}, None)
    resident_alert = await notify_resident_source_verified(updated)

    return {
        "ok": True,
        "verified": True,
        "blocked": False,
        "distance_to_station_m": nearest_dist_m,
        "booking": updated,
        "resident_alert": resident_alert,
    }


async def process_gps_telemetry(
    booking_id: str,
    lat: float,
    lon: float,
    station_id: Optional[str] = None,
    reset: bool = False,
) -> Dict[str, Any]:
    """Evaluate GPS coordinates against 50m/30m geofences, audit in Supabase, and broadcast live."""
    existing = get_booking(booking_id)
    if not existing:
        raise ValueError(f"Booking '{booking_id}' not found")

    target_station_id = station_id or existing["source_id"]
    station = WATER_SOURCES.get(target_station_id)
    if station:
        src_lat, src_lon, src_name, src_tds = (
            station.lat,
            station.lon,
            station.name,
            station.tds_ppm,
        )
    else:
        src_lat, src_lon, src_name, src_tds = (
            existing["source_lat"],
            existing["source_lon"],
            existing["source_name"],
            existing["tds_ppm"],
        )

    dist_to_source_m = round(haversine_meters(lat, lon, src_lat, src_lon), 1)
    dist_to_delivery_m = round(haversine_meters(lat, lon, existing["lat"], existing["lon"]), 1)

    prev_state = (
        "EN_ROUTE_TO_SOURCE" if reset else existing.get("geofence_state", "EN_ROUTE_TO_SOURCE")
    )
    new_state = advance_geofence_state(prev_state, dist_to_source_m, SOURCE_GEOFENCE_METERS)
    now = utc_now_iso()

    station_entry_at = None if reset else existing.get("station_entry_at")
    source_verified_at = None if reset else existing.get("source_verified_at")
    if new_state == "INSIDE_VERIFIED_STATION" and not station_entry_at:
        station_entry_at = now
    if new_state == "SOURCE_VERIFIED_EXIT" and not source_verified_at:
        source_verified_at = now

    source_verified = (
        False
        if reset and new_state == "EN_ROUTE_TO_SOURCE"
        else (
            bool(existing.get("source_geofence_verified"))
            or new_state in ("INSIDE_VERIFIED_STATION", "SOURCE_VERIFIED_EXIT", "ARRIVED_AT_RESIDENCE", "DELIVERED")
        )
    )
    entered_delivery_30m = dist_to_delivery_m <= DELIVERY_GEOFENCE_METERS
    already_arrived_or_done = (
        prev_state in ("ARRIVED_AT_RESIDENCE", "DELIVERED")
        or existing.get("status") in ("DELIVERED", "Completed")
        or bool(existing.get("upi_escrow_unlocked"))
    )

    arrived_now = False
    arrival_otp: Optional[str] = None
    if not reset and entered_delivery_30m and source_verified and not already_arrived_or_done:
        new_state = "ARRIVED_AT_RESIDENCE"
        arrived_now = True
        arrival_otp = f"{random.randint(1000, 9999)}"

    delivery_verified = False if reset else (bool(existing.get("delivery_geofence_verified")) or entered_delivery_30m)
    upi_escrow_unlocked = False if reset else bool(existing.get("upi_escrow_unlocked"))

    eta_mins = 0 if (arrived_now or new_state in ("ARRIVED_AT_RESIDENCE", "DELIVERED")) else max(
        1, round((dist_to_delivery_m / 1000.0) * 4.2)
    )
    if reset:
        new_status = "En Route"
        delivered_at = None
    elif arrived_now:
        new_status = "Arrived at Sump"
        delivered_at = existing.get("delivered_at")
    else:
        new_status = existing["status"]
        delivered_at = existing.get("delivered_at")

    update_fields: Dict[str, Any] = {
        "geofence_state": new_state,
        "source_verified_at": source_verified_at,
        "delivered_at": delivered_at,
        "status": new_status,
    }
    if arrival_otp is not None:
        update_fields["delivery_otp"] = arrival_otp

    updated = update_booking(
        booking_id,
        update_fields,
        driver_lat=lat,
        driver_lon=lon,
        station_entry_at=station_entry_at,
        delivery_geofence_verified=delivery_verified,
        upi_escrow_unlocked=upi_escrow_unlocked,
        eta_mins=eta_mins,
        updated_at=now,
    )

    if prev_state != new_state:
        if new_state == "INSIDE_VERIFIED_STATION":
            record_geofence_log(
                booking_id=booking_id,
                station_id=target_station_id,
                event_type="STATION_ENTRY_50M",
                lat=lat,
                lon=lon,
                distance_meters=dist_to_source_m,
                verified=True,
            )
            await notify_station_entry(updated)
        elif new_state == "SOURCE_VERIFIED_EXIT":
            record_geofence_log(
                booking_id=booking_id,
                station_id=target_station_id,
                event_type="SOURCE_VERIFIED_EXIT",
                lat=lat,
                lon=lon,
                distance_meters=dist_to_source_m,
                verified=True,
            )
            increment_station_extraction(target_station_id, updated["capacity_liters"])
            exit_msg = insert_driver_message(
                booking_id,
                "driver",
                f"✅ {src_name} ತುಂಬಿಸಿ ಹೊರಟಿದ್ದೇನೆ (Source Verified • TDS {src_tds} ppm)",
            )
            await _broadcast("driver_message", {"message": exit_msg}, None)
            await notify_resident_source_verified(updated)

    if arrived_now:
        record_geofence_log(
            booking_id=booking_id,
            station_id=target_station_id,
            event_type="ARRIVED_AT_RESIDENCE",
            lat=lat,
            lon=lon,
            distance_meters=dist_to_delivery_m,
            verified=True,
        )
        target_chat = updated.get("accepted_driver_chat_id")
        drivers_to_notify = [get_driver_by_chat_id(target_chat)] if target_chat else list_drivers()
        drivers_to_notify = [d for d in drivers_to_notify if d]
        for drv in drivers_to_notify:
            lang = drv.get("lang_code", "en")
            chat_str = str(drv["chat_id"])
            _PENDING_OTP_TRIP_BY_CHAT[chat_str] = booking_id
            arrival_text = t(
                lang,
                "arrived_at_residence_otp",
                trip_id=booking_id,
                rwa_name=updated["rwa_name"],
                fare_inr=updated["fare_inr"],
            )
            await _send_telegram_message(
                chat_str,
                arrival_text,
                reply_markup=build_enter_otp_keyboard(lang, booking_id),
            )

        await _broadcast(
            "arrived_at_residence",
            {
                "booking_id": booking_id,
                "rwa_name": updated["rwa_name"],
                "delivery_otp": arrival_otp,
                "distance_to_delivery_m": dist_to_delivery_m,
                "booking": updated,
            },
            None,
        )

    state_labels = {
        "EN_ROUTE_TO_SOURCE": "En Route to Filling Station",
        "INSIDE_VERIFIED_STATION": "Filling at Verified Station...",
        "SOURCE_VERIFIED_EXIT": "Filled & En Route to RWA",
        "ARRIVED_AT_RESIDENCE": "Arrived at Residence • Awaiting OTP",
        "DELIVERED": "Delivered & Unloaded",
    }

    telemetry_payload = {
        "booking_id": booking_id,
        "lat": lat,
        "lon": lon,
        "station_id": target_station_id,
        "station_name": src_name,
        "tds_ppm": src_tds,
        "geofence_state": new_state,
        "state_label": state_labels.get(new_state, new_state),
        "source_geofence_verified": source_verified,
        "delivery_geofence_verified": delivery_verified,
        "upi_escrow_unlocked": upi_escrow_unlocked,
        "station_entry_at": station_entry_at,
        "source_verified_at": source_verified_at,
        "distance_to_source_m": dist_to_source_m,
        "distance_to_delivery_m": dist_to_delivery_m,
        "eta_mins": eta_mins,
        "delivery_otp": updated.get("delivery_otp"),
        "booking": updated,
    }
    await _broadcast("gps_telemetry", telemetry_payload, None)
    return telemetry_payload


async def handle_driver_status_action(
    booking_id: str,
    action: str,
    driver_chat_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Process one-tap driver status buttons (delay, gate, unload) with 30m geofence/OTP escrow gate."""
    existing = get_booking(booking_id)
    if not existing:
        return {"ok": False, "error": f"Booking '{booking_id}' not found"}

    drv = get_driver_by_chat_id(driver_chat_id) if driver_chat_id else None
    lang = drv.get("lang_code", "en") if drv else "en"
    now = utc_now_iso()

    if action == "delay":
        new_eta = int(existing["eta_mins"]) + 10
        updated = update_booking(booking_id, {}, eta_mins=new_eta, updated_at=now)
        text = t(lang, "status_traffic_delay", trip_id=booking_id)
        msg_rec = insert_driver_message(booking_id, "driver", text)
        await _broadcast("driver_message", {"message": msg_rec}, None)
        await _broadcast("booking_updated", {"booking": updated}, None)
        return {"ok": True, "booking": updated, "message": text}

    if action == "gate":
        updated = update_booking(booking_id, {"status": "Arrived at Sump"}, eta_mins=1, updated_at=now)
        text = t(lang, "status_reached_gate", trip_id=booking_id)
        msg_rec = insert_driver_message(booking_id, "driver", text)
        await _broadcast("driver_message", {"message": msg_rec}, None)
        await _broadcast("booking_updated", {"booking": updated}, None)
        return {"ok": True, "booking": updated, "message": text}

    if action == "unload":
        if not existing.get("upi_escrow_unlocked"):
            prompt = t(
                lang,
                "escrow_locked_prompt",
                trip_id=booking_id,
                fare_inr=existing["fare_inr"],
            )
            if driver_chat_id:
                _PENDING_OTP_TRIP_BY_CHAT[str(driver_chat_id)] = booking_id
                await _send_telegram_message(
                    str(driver_chat_id),
                    t(lang, "otp_prompt_reply", trip_id=booking_id, rwa_name=existing["rwa_name"]),
                    reply_markup=ForceReply(selective=True, input_field_placeholder="7392"),
                )
            msg_rec = insert_driver_message(booking_id, "bot", prompt)
            await _broadcast("driver_message", {"message": msg_rec}, None)
            return {
                "ok": False,
                "requires_otp": True,
                "booking": existing,
                "message": prompt,
            }

        updated = update_booking(
            booking_id,
            {"status": "DELIVERED", "geofence_state": "DELIVERED", "delivered_at": now},
            delivery_geofence_verified=True,
            upi_escrow_unlocked=True,
            eta_mins=0,
            is_pool_open=False,
            updated_at=now,
        )
        text = t(lang, "status_completed_escrow", trip_id=booking_id, fare_inr=updated["fare_inr"])
        msg_rec = insert_driver_message(booking_id, "driver", text)
        await _broadcast("driver_message", {"message": msg_rec}, None)
        await _broadcast("booking_updated", {"booking": updated}, None)
        await _broadcast(
            "escrow_unlocked",
            {
                "booking_id": booking_id,
                "method": "delivery_otp",
                "fare_inr": updated["fare_inr"],
                "booking": updated,
            },
            None,
        )
        return {"ok": True, "requires_otp": False, "booking": updated, "message": text}

    return {"ok": False, "error": f"Unknown driver action '{action}'"}


async def verify_delivery_otp(
    booking_id: str,
    otp: str,
    driver_chat_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Verify 4-digit security OTP, mark DELIVERED in Supabase, log DELIVERY_OTP_VERIFIED, increment sump, and unlock UPI escrow."""
    existing = get_booking(booking_id)
    if not existing:
        return {"ok": False, "error": f"Booking '{booking_id}' not found"}

    expected_otp = str(existing.get("delivery_otp") or "4821").strip()
    if otp.strip() != expected_otp:
        return {"ok": False, "error": "Invalid 4-digit security OTP"}

    drv = get_driver_by_chat_id(driver_chat_id) if driver_chat_id else None
    lang = drv.get("lang_code", "en") if drv else "en"
    now = utc_now_iso()

    updated = update_booking(
        booking_id,
        {
            "status": "DELIVERED",
            "geofence_state": "DELIVERED",
            "delivered_at": now,
        },
        delivery_geofence_verified=True,
        upi_escrow_unlocked=True,
        eta_mins=0,
        is_pool_open=False,
        updated_at=now,
    )
    record_geofence_log(
        booking_id=booking_id,
        station_id=existing["source_id"],
        event_type="DELIVERY_OTP_VERIFIED",
        lat=existing.get("driver_lat") or existing["lat"],
        lon=existing.get("driver_lon") or existing["lon"],
        distance_meters=0.0,
        verified=True,
    )

    # Increment Resident sump water level on tanker unload
    locality = existing.get("locality") or "Bellandur"
    current_sump = get_sump_state(locality)
    cap = max(1, int(current_sump.get("capacity_liters", 10000)))
    old_liters = int(current_sump.get("current_liters", 3800))
    delivered_liters = int(existing.get("capacity_liters") or 6000)
    new_liters = min(cap, old_liters + delivered_liters)
    new_pct = min(100, round((new_liters / cap) * 100))
    sump_state = record_sump_reading(
        locality=locality,
        level_percent=new_pct,
        volume_liters=new_liters,
        source_mode="tanker_unload",
    )
    flags = _AUTO_SCHEDULE_BY_LOCALITY.setdefault(
        locality, {"auto_schedule_enabled": True, "auto_triggered": False}
    )
    if new_pct > SUMP_AUTO_BOOK_THRESHOLD_PCT:
        flags["auto_triggered"] = False
    forecast = compute_sump_24h_forecast(sump_state)
    sump_state["forecast"] = forecast

    text = t(lang, "otp_verified_escrow", trip_id=booking_id, fare_inr=updated["fare_inr"])

    notified_chats: set[str] = set()
    for cid in [driver_chat_id, updated.get("accepted_driver_chat_id")]:
        if cid and str(cid) not in notified_chats:
            notified_chats.add(str(cid))
            _PENDING_OTP_TRIP_BY_CHAT.pop(str(cid), None)
            c_drv = get_driver_by_chat_id(cid)
            c_lang = c_drv.get("lang_code", lang) if c_drv else lang
            c_text = t(c_lang, "otp_verified_escrow", trip_id=booking_id, fare_inr=updated["fare_inr"])
            await _send_telegram_message(str(cid), c_text)

    if not notified_chats:
        for d in list_drivers():
            cid = str(d.get("chat_id") or "")
            if cid and cid.lstrip("-").isdigit() and cid not in notified_chats:
                notified_chats.add(cid)
                _PENDING_OTP_TRIP_BY_CHAT.pop(cid, None)
                d_text = t(d.get("lang_code", "en"), "otp_verified_escrow", trip_id=booking_id, fare_inr=updated["fare_inr"])
                await _send_telegram_message(cid, d_text)

    msg_rec = insert_driver_message(booking_id, "driver", text)
    await _broadcast("driver_message", {"message": msg_rec}, None)
    await _broadcast(
        "sump_updated",
        {"sump": sump_state, "forecast": forecast, "source": "tanker_unload"},
        None,
    )
    await _broadcast("booking_updated", {"booking": updated}, None)
    await _broadcast(
        "escrow_unlocked",
        {
            "booking_id": booking_id,
            "method": "delivery_otp",
            "fare_inr": updated["fare_inr"],
            "booking": updated,
            "sump": sump_state,
        },
        None,
    )
    await _broadcast(
        "delivery_completed",
        {
            "booking_id": booking_id,
            "status": "DELIVERED",
            "fare_inr": updated["fare_inr"],
            "booking": updated,
            "sump": sump_state,
            "message": text,
        },
        None,
    )
    return {"ok": True, "booking": updated, "sump": sump_state, "message": text}


# ---------------------------------------------------------------------------
# python-telegram-bot v21+ Async Handlers
# ---------------------------------------------------------------------------

async def cmd_start(update: Update, _context: ContextTypes.DEFAULT_TYPE) -> None:
    """Display 4-language inline keyboard for driver registration (/start)."""
    if not update.effective_message:
        return
    await update.effective_message.reply_text(
        I18N_STRINGS["en"]["choose_language"],
        reply_markup=build_language_keyboard(),
    )


async def cmd_resident(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Optional /resident <locality> command to link a resident chat_id for verified-source Telegram alerts."""
    if not update.effective_message or not update.effective_chat:
        return
    locality = " ".join(context.args).strip() if context.args else "Bellandur"
    try:
        profile = get_locality_profile(locality)
    except ValueError:
        profile = get_locality_profile("Bellandur")

    sub = upsert_resident_subscription(
        chat_id=str(update.effective_chat.id),
        locality=profile.locality,
        rwa_name=profile.rwa_name,
    )
    await update.effective_message.reply_text(
        f"✅ Linked resident alerts for {sub['rwa_name']} ({sub['locality']}). "
        f"You will receive instant Source & TDS verification alerts here."
    )


async def cmd_otp(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Verify 4-digit security OTP fallback: /otp <TRIP_ID> <4-DIGIT-OTP>."""
    if not update.effective_message or not update.effective_chat:
        return
    if len(context.args) < 2:
        await update.effective_message.reply_text("Usage: /otp <TRIP_ID> <4-DIGIT-OTP>")
        return
    trip_id, otp_code = context.args[0], context.args[1]
    res = await verify_delivery_otp(trip_id, otp_code, driver_chat_id=str(update.effective_chat.id))
    await update.effective_message.reply_text(res.get("message") or res.get("error", "OTP error"))


async def handle_callback(update: Update, _context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle language selection, trip accept/reject, station fill confirm, and status buttons."""
    query = update.callback_query
    if not query or not query.data:
        return
    await query.answer()

    chat_id = str(query.from_user.id)
    user_name = query.from_user.full_name or query.from_user.username or f"Driver-{chat_id}"
    data = query.data

    if data.startswith("lang:"):
        lang_code = data.split(":", 1)[1]
        if lang_code not in I18N_STRINGS:
            lang_code = "en"
        upsert_driver_telegram(chat_id=chat_id, name=user_name, lang_code=lang_code)
        await query.edit_message_text(t(lang_code, "language_saved"))
        return

    drv = get_driver_by_chat_id(chat_id)
    lang = drv.get("lang_code", "en") if drv else "en"

    if data.startswith("trip_accept:"):
        booking_id = data.split(":", 1)[1]
        existing = get_booking(booking_id)
        if not existing:
            await query.edit_message_text(f"Trip #{booking_id} not found.")
            return
        fields: Dict[str, Any] = {"status": "Accepted by Driver"}
        if drv and drv.get("id"):
            fields["driver_id"] = drv["id"]
        updated = update_booking(
            booking_id,
            fields,
            driver_name=user_name,
            accepted_driver_chat_id=chat_id,
            updated_at=utc_now_iso(),
        )
        msg_rec = insert_driver_message(booking_id, "driver", f"✅ {user_name} accepted Trip #{booking_id}")
        await _broadcast("driver_message", {"message": msg_rec}, None)
        await _broadcast("booking_updated", {"booking": updated}, None)
        await query.edit_message_text(
            t(lang, "trip_accepted", trip_id=booking_id, station_name=updated["source_name"]),
            reply_markup=build_driver_status_keyboard(lang, booking_id),
        )
        return

    if data.startswith("trip_reject:"):
        booking_id = data.split(":", 1)[1]
        msg_rec = insert_driver_message(booking_id, "driver", f"❌ {user_name} declined Trip #{booking_id}")
        await _broadcast("driver_message", {"message": msg_rec}, None)
        await query.edit_message_text(t(lang, "trip_rejected", trip_id=booking_id))
        return

    if data.startswith("fill_complete:"):
        booking_id = data.split(":", 1)[1]
        res = await confirm_filling_complete(booking_id, driver_chat_id=chat_id)
        if res.get("ok"):
            await query.edit_message_text(
                t(
                    lang,
                    "filling_confirmed_exit",
                    trip_id=booking_id,
                    station_name=res["booking"]["source_name"],
                    tds_ppm=res["booking"]["tds_ppm"],
                    rwa_name=res["booking"]["rwa_name"],
                ),
                reply_markup=build_driver_status_keyboard(lang, booking_id),
            )
        else:
            await query.message.reply_text(res.get("message", "Verification blocked."))
        return

    if data.startswith("status_delay:"):
        booking_id = data.split(":", 1)[1]
        res = await handle_driver_status_action(booking_id, "delay", driver_chat_id=chat_id)
        await query.message.reply_text(res.get("message", "Updated."))
        return

    if data.startswith("status_gate:"):
        booking_id = data.split(":", 1)[1]
        res = await handle_driver_status_action(booking_id, "gate", driver_chat_id=chat_id)
        await query.message.reply_text(res.get("message", "Updated."))
        return

    if data.startswith("status_unload:"):
        booking_id = data.split(":", 1)[1]
        res = await handle_driver_status_action(booking_id, "unload", driver_chat_id=chat_id)
        if not res.get("requires_otp"):
            await query.message.reply_text(res.get("message", "Updated."))
        return

    if data.startswith("prompt_otp:"):
        booking_id = data.split(":", 1)[1]
        existing = get_booking(booking_id)
        rwa_name = existing["rwa_name"] if existing else "Residence"
        _PENDING_OTP_TRIP_BY_CHAT[chat_id] = booking_id
        _context.user_data["pending_otp_trip_id"] = booking_id
        await query.message.reply_text(
            t(lang, "otp_prompt_reply", trip_id=booking_id, rwa_name=rwa_name),
            reply_markup=ForceReply(selective=True, input_field_placeholder="7392"),
        )
        return


async def handle_otp_text_reply(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Allow driver to reply directly with 4 digits (e.g., 7392) without needing /otp."""
    msg = update.effective_message
    if not msg or not msg.text or not update.effective_chat:
        return
    digits = msg.text.strip()
    if not re.fullmatch(r"\d{4}", digits):
        return

    chat_id = str(update.effective_chat.id)
    drv = get_driver_by_chat_id(chat_id)
    lang = drv.get("lang_code", "en") if drv else "en"

    target_trip_id = (
        (context.user_data or {}).get("pending_otp_trip_id")
        or _PENDING_OTP_TRIP_BY_CHAT.get(chat_id)
    )
    trip = get_booking(target_trip_id) if target_trip_id else _find_driver_otp_booking(chat_id)
    if not trip:
        await msg.reply_text("No active trip awaiting OTP verification.")
        return

    res = await verify_delivery_otp(trip["id"], digits, driver_chat_id=chat_id)
    if res.get("ok"):
        if context.user_data is not None:
            context.user_data.pop("pending_otp_trip_id", None)
        # Note: verify_delivery_otp already sent the localized confirmation to driver_chat_id
    else:
        await msg.reply_text(t(lang, "otp_invalid_retry", trip_id=trip["id"]))


async def handle_location(update: Update, _context: ContextTypes.DEFAULT_TYPE) -> None:
    """Ingest real Telegram Live Location / edited location updates into the 50m/30m geofence engine."""
    msg = update.effective_message
    if not msg or not msg.location or not update.effective_chat:
        return
    chat_id = str(update.effective_chat.id)
    trip = _find_driver_active_booking(chat_id)
    if not trip:
        return

    await process_gps_telemetry(
        booking_id=trip["id"],
        lat=msg.location.latitude,
        lon=msg.location.longitude,
    )


async def start_telegram_bot(ws_broadcaster: WsBroadcaster) -> bool:
    """Initialize and start python-telegram-bot v21+ polling inside FastAPI lifespan."""
    global _bot_app
    set_ws_broadcaster(ws_broadcaster)

    token = (os.getenv("TELEGRAM_BOT_TOKEN") or "").strip()
    if not token or token == "your_telegram_bot_token_here":
        logger.info(
            "TELEGRAM_BOT_TOKEN not configured; Telegram polling skipped (bot engine active in API/simulator mode)."
        )
        return False

    try:
        app = Application.builder().token(token).build()
        app.add_handler(CommandHandler("start", cmd_start))
        app.add_handler(CommandHandler("resident", cmd_resident))
        app.add_handler(CommandHandler("otp", cmd_otp))
        app.add_handler(CallbackQueryHandler(handle_callback))
        app.add_handler(MessageHandler(filters.LOCATION, handle_location))
        app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_otp_text_reply))

        await app.initialize()
        await app.start()
        if app.updater is not None:
            await app.updater.start_polling(drop_pending_updates=True)
        _bot_app = app
        logger.info("TankTrack Telegram Bot (python-telegram-bot v21+) started polling.")
        return True
    except Exception as exc:
        logger.warning(
            "Telegram bot failed to initialize polling (%s); continuing in API/simulator mode.",
            exc,
        )
        _bot_app = None
        return False


async def stop_telegram_bot() -> None:
    """Gracefully stop Telegram polling and shutdown Application on FastAPI exit."""
    global _bot_app
    if _bot_app is None:
        return
    try:
        if _bot_app.updater is not None and _bot_app.updater.running:
            await _bot_app.updater.stop()
        await _bot_app.stop()
        await _bot_app.shutdown()
    finally:
        _bot_app = None
