"""Role-based authentication, PBKDF2-HMAC password hashing, HS256 JWT tokens, and Supabase user store."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import time
from typing import Any, Dict, Optional

from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from backend.db import get_supabase
from backend.geo import LOCALITIES
from backend.models import DEMO_EMAILS, SignupRequest

PBKDF2_ITERATIONS = 200_000
JWT_EXPIRY_SECONDS = 12 * 3600
_EPHEMERAL_DEV_SECRET = secrets.token_hex(32)
_bearer_scheme = HTTPBearer(auto_error=False)


def _get_jwt_secret() -> bytes:
    """Load JWT signing secret from environment (.env), falling back to ephemeral dev secret."""
    configured = (os.getenv("JWT_SECRET_KEY") or "").strip()
    if configured and configured != "your_jwt_secret_key_here":
        return configured.encode("utf-8")
    return _EPHEMERAL_DEV_SECRET.encode("utf-8")


def hash_password(password: str) -> str:
    """Hash a password using PBKDF2-HMAC-SHA256 with a random 16-byte salt."""
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt, PBKDF2_ITERATIONS
    )
    return f"pbkdf2_sha256${PBKDF2_ITERATIONS}${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored_hash: str) -> bool:
    """Verify a password against a stored PBKDF2-HMAC-SHA256 hash."""
    try:
        scheme, iter_str, salt_hex, hash_hex = stored_hash.split("$", 3)
        if scheme != "pbkdf2_sha256":
            return False
        iterations = int(iter_str)
        salt = bytes.fromhex(salt_hex)
        expected = bytes.fromhex(hash_hex)
    except Exception:
        return False

    computed = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt, iterations
    )
    return hmac.compare_digest(computed, expected)


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(segment: str) -> bytes:
    padding = "=" * (-len(segment) % 4)
    return base64.urlsafe_b64decode(segment + padding)


def create_access_token(user: Dict[str, Any], expires_seconds: int = JWT_EXPIRY_SECONDS) -> str:
    """Issue a signed HS256 JWT token for an authenticated user."""
    now_ts = int(time.time())
    header = {"alg": "HS256", "typ": "JWT"}
    payload = {
        "sub": str(user["id"]),
        "email": user["email_or_phone"],
        "role": user["role"],
        "is_demo": bool(user.get("is_demo", False)),
        "iat": now_ts,
        "exp": now_ts + expires_seconds,
    }
    header_b64 = _b64url_encode(json.dumps(header, separators=(",", ":")).encode("utf-8"))
    payload_b64 = _b64url_encode(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    signing_input = f"{header_b64}.{payload_b64}".encode("ascii")
    signature = hmac.new(_get_jwt_secret(), signing_input, hashlib.sha256).digest()
    return f"{header_b64}.{payload_b64}.{_b64url_encode(signature)}"


def decode_access_token(token: str) -> Dict[str, Any]:
    """Validate HS256 JWT signature and expiration."""
    try:
        header_b64, payload_b64, sig_b64 = token.split(".", 2)
        signing_input = f"{header_b64}.{payload_b64}".encode("ascii")
        expected_sig = hmac.new(_get_jwt_secret(), signing_input, hashlib.sha256).digest()
        provided_sig = _b64url_decode(sig_b64)
        if not hmac.compare_digest(expected_sig, provided_sig):
            raise ValueError("Invalid token signature")
        payload = json.loads(_b64url_decode(payload_b64).decode("utf-8"))
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or malformed authentication token",
        ) from exc

    if int(payload.get("exp", 0)) < int(time.time()):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication token has expired",
        )
    return payload


def sanitize_user_row(row: Dict[str, Any]) -> Dict[str, Any]:
    """Map a Supabase users row into a safe API profile without password_hash."""
    email = (row.get("email") or "").strip()
    role = row.get("role") or "resident"
    return {
        "id": str(row["id"]),
        "email_or_phone": email,
        "email": email,
        "role": role,
        "full_name": row.get("full_name") or "",
        "rwa_name": row.get("rwa_name"),
        "locality": row.get("locality") if role != "bwssb" else None,
        "vehicle_no": row.get("vehicle_number"),
        "tanker_capacity": row.get("tanker_capacity"),
        "bot_language": row.get("preferred_lang") or "en",
        "telegram_chat_id": row.get("telegram_chat_id"),
        "officer_id": row.get("officer_id"),
        "assigned_ward": row.get("locality") if role == "bwssb" else None,
        "is_demo": email.lower() in DEMO_EMAILS,
        "created_at": row.get("created_at"),
    }


def get_user_by_id(user_id: str) -> Optional[Dict[str, Any]]:
    sb = get_supabase()
    res = sb.table("users").select("*").eq("id", str(user_id)).limit(1).execute()
    return sanitize_user_row(res.data[0]) if res.data else None


def get_current_user(
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(_bearer_scheme),
) -> Dict[str, Any]:
    """FastAPI dependency returning the currently authenticated user from Bearer JWT."""
    if not credentials or not credentials.credentials:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authorization Bearer token required",
        )
    payload = decode_access_token(credentials.credentials)
    user = get_user_by_id(str(payload["sub"]))
    if not user:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authenticated user no longer exists",
        )
    return user


def seed_demo_users() -> None:
    """Ensure the 3 demo accounts exist in Supabase users table via upsert."""
    sb = get_supabase()
    demo_accounts = [
        {
            "email": "resident@tanktrack.in",
            "password_hash": hash_password("demo123"),
            "full_name": "Prestige Lakeside RWA",
            "role": "resident",
            "locality": "Bellandur",
            "rwa_name": "Prestige Lakeside RWA",
            "preferred_lang": "en",
        },
        {
            "email": "driver@tanktrack.in",
            "password_hash": hash_password("demo123"),
            "full_name": "Ramesh Kumar",
            "role": "driver",
            "vehicle_number": "KA-01-MJ-4821",
            "tanker_capacity": 6000,
            "preferred_lang": "kn",
        },
        {
            "email": "admin@bwssb.gov.in",
            "password_hash": hash_password("demo123"),
            "full_name": "Ward Inspector",
            "role": "bwssb",
            "locality": "Zone East",
            "officer_id": "BWSSB-ZE-104",
            "preferred_lang": "en",
        },
    ]

    try:
        sb.table("users").upsert(demo_accounts, on_conflict="email").execute()
    except Exception:
        # Fallback if users.email has no UNIQUE constraint in Supabase
        for acc in demo_accounts:
            res = sb.table("users").select("id").eq("email", acc["email"]).limit(1).execute()
            if res.data:
                sb.table("users").update(acc).eq("id", res.data[0]["id"]).execute()
            else:
                sb.table("users").insert(acc).execute()


def register_user(req: SignupRequest) -> Dict[str, Any]:
    """Validate role-specific fields, insert user into Supabase, and return JWT + profile."""
    identifier = req.email_or_phone.strip().lower()
    role = req.role

    if role == "resident":
        if not (req.rwa_name and req.rwa_name.strip()):
            raise HTTPException(status_code=400, detail="RWA / Apartment Name is required for Resident sign-up.")
        loc = (req.locality or "").strip()
        if loc not in LOCALITIES:
            raise HTTPException(
                status_code=400,
                detail=f"Bengaluru locality must be one of: {', '.join(LOCALITIES.keys())}",
            )
    elif role == "driver":
        if not (req.vehicle_no and req.vehicle_no.strip()):
            raise HTTPException(status_code=400, detail="Tanker Vehicle Registration Number is required for Driver sign-up.")
        if req.tanker_capacity not in (3000, 6000, 12000):
            raise HTTPException(status_code=400, detail="Tanker Capacity must be 3000, 6000, or 12000 liters.")
        if req.bot_language not in ("kn", "hi", "en", "te"):
            raise HTTPException(status_code=400, detail="Preferred Bot Language must be kn, hi, en, or te.")
    elif role == "bwssb":
        if "@" not in identifier:
            raise HTTPException(status_code=400, detail="Official email (e.g., name@bwssb.gov.in) is required for BWSSB Admin.")
        if not (req.officer_id and req.officer_id.strip()):
            raise HTTPException(status_code=400, detail="Officer ID is required for BWSSB Admin sign-up.")
        if not (req.assigned_ward and req.assigned_ward.strip()):
            raise HTTPException(status_code=400, detail="Assigned BBMP Ward is required for BWSSB Admin sign-up.")

    sb = get_supabase()
    dup = sb.table("users").select("id").ilike("email", identifier).limit(1).execute()
    if dup.data:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="An account with this email or phone already exists.",
        )

    record: Dict[str, Any] = {
        "email": identifier,
        "password_hash": hash_password(req.password),
        "full_name": req.full_name.strip(),
        "role": role,
        "preferred_lang": req.bot_language or "en",
    }
    if role == "resident":
        record["rwa_name"] = req.rwa_name.strip()
        record["locality"] = req.locality.strip()
    elif role == "driver":
        record["vehicle_number"] = req.vehicle_no.strip().upper()
        record["tanker_capacity"] = req.tanker_capacity
    elif role == "bwssb":
        record["officer_id"] = req.officer_id.strip()
        record["locality"] = req.assigned_ward.strip()

    ins = sb.table("users").insert(record).execute()
    user = sanitize_user_row(ins.data[0])
    token = create_access_token(user)
    return {"access_token": token, "token_type": "bearer", "user": user}


def authenticate_user(email_or_phone: str, password: str) -> Dict[str, Any]:
    """Authenticate credentials against Supabase users table and issue signed JWT."""
    identifier = email_or_phone.strip().lower()
    sb = get_supabase()
    res = sb.table("users").select("*").ilike("email", identifier).limit(1).execute()

    if not res.data or not verify_password(password, res.data[0]["password_hash"]):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid email/phone or password.",
        )

    user = sanitize_user_row(res.data[0])
    token = create_access_token(user)
    return {"access_token": token, "token_type": "bearer", "user": user}
