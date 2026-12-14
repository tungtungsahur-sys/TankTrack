---
trigger: always_on
description: Core architecture, tech stack, UI/UX, environment, threshold, and browser verification rules for TankTrack Phase 2.
---

# TankTrack Architecture & Engineering Rules

Follow these mandatory constraints for all code, configuration, and UI work in this workspace:

## 1. Frontend Aesthetic & Multi-Role UI Structure
- Preserve the existing **Tailwind CSS** visual aesthetic (slate/water color palette, `Inter` typography, `Lucide` icons, sticky `slate-900` header, `rounded-2xl` card layout, and non-blocking toast notifications) from `tanktrack_community_borewell_water_tanker_delivery.html` (referenced in brief as `tanktrack_community_borewell_water_tanker_delivery (1).html`).
- Preserve the three-role UI structure and switcher tabs:
  1. **Resident / RWA** (`#view-resident`)
  2. **Tanker Driver** (`#view-driver`)
  3. **BWSSB / Civic Admin** (`#view-admin`)

## 2. Backend, State & Driver Bot Stack
- **Backend & Real-Time API**: Use **Python 3.11**, **FastAPI**, and **WebSockets** for REST endpoints and live telemetry/dispatch updates.
- **Database / State**: Use **SQLite** for persistent application state (sump telemetry, bookings, split-tanker pools, borewell queues, driver trips, and ward logs).
- **Driver Bot**: Use **`python-telegram-bot` (v21+)** (async `Application` API) for the bilingual Kannada-English driver bot workflow.

## 3. Environment & Secrets Management
- Load all API keys and secrets strictly from `.env` (e.g., via `python-dotenv` or `pydantic-settings`).
- Never hardcode credentials or tokens in source files.
- Keep `.env.example` updated as the workspace template for required environment variables (`TELEGRAM_BOT_TOKEN`, `ORS_API_KEY`).

## 4. Sump Auto-Booking Threshold (20%)
- Synchronize the sump auto-booking safety threshold **strictly to `20%`** (i.e., `<= 20%` of sump capacity, e.g., `2,000 L` on a `10,000 L` sump) across **both backend logic and frontend UI/JS**.
- Any legacy `25%` thresholds or copy from the initial HTML prototype must be aligned to `20%` so ML/telemetry alerts, auto-dispatch triggers, and UI indicators stay consistent.

## 5. Browser Verification Requirement
- **Verify every frontend change in the built-in browser** before considering the task complete: confirm layout rendering, console/runtime cleanliness, role-tab switching, WebSocket/API updates, and interactive flows visually and functionally.
