"""Password hashing, opaque bearer token management, and FastAPI auth helpers."""

from __future__ import annotations

import hashlib
import secrets
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import bcrypt
from fastapi import Depends, Header, HTTPException, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db import get_db
from app.models import ApiToken, DeliveryAddress, User, utcnow
from app.services.geo import canonicalize_city, default_coords_for_city
from app.services.guardrails import normalize_allergens, normalize_diet, to_money


def new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:16]}"


def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")


def verify_password(password: str, password_hash: str | None) -> bool:
    if not password_hash:
        return False
    try:
        return bcrypt.checkpw(password.encode("utf-8"), password_hash.encode("utf-8"))
    except ValueError:
        return False


def generate_opaque_token() -> str:
    return f"twg_{secrets.token_urlsafe(32)}"


def hash_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def ensure_aware_utc(dt: datetime) -> datetime:
    """SQLite can return naive datetimes even for timezone=True columns."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def issue_api_token(
    db: Session,
    user: User,
    *,
    label: str = "api",
    ttl_hours: int | None = None,
) -> tuple[str, ApiToken]:
    """Create and persist a hashed opaque bearer token; return (raw_token, model)."""
    hours = ttl_hours if ttl_hours is not None else get_settings().token_ttl_hours
    raw_token = generate_opaque_token()
    token_row = ApiToken(
        id=new_id("tok"),
        user_id=user.id,
        token_hash=hash_token(raw_token),
        label=label,
        expires_at=utcnow() + timedelta(hours=hours),
    )
    db.add(token_row)
    db.flush()
    return raw_token, token_row


def create_user_with_default_address(
    db: Session,
    *,
    email: str,
    name: str,
    password: str | None,
    diet: str,
    allergens: list[str] | None,
    city: str,
    budget: Decimal | int | str | None,
    address_line: str | None = None,
    lat: float | None = None,
    lng: float | None = None,
    is_eval_user: bool = False,
) -> User:
    canonical_city = canonicalize_city(city)
    default_lat, default_lng = default_coords_for_city(canonical_city)
    user = User(
        id=new_id("usr"),
        email=email.strip().lower(),
        name=name.strip(),
        password_hash=hash_password(password) if password is not None else None,
        diet=normalize_diet(diet),
        allergens=normalize_allergens(allergens),
        default_city=canonical_city,
        default_budget=to_money(budget) if budget is not None else Decimal("500.00"),
        is_eval_user=is_eval_user,
    )
    db.add(user)
    db.flush()

    addr = DeliveryAddress(
        id=new_id("addr"),
        user_id=user.id,
        label="Default",
        address_line=address_line.strip()
        if address_line and address_line.strip()
        else f"Central {canonical_city}",
        city=canonical_city,
        lat=default_lat if lat is None else float(lat),
        lng=default_lng if lng is None else float(lng),
        is_default=True,
    )
    db.add(addr)
    db.flush()
    return user


def resolve_bearer_token(db: Session, raw_token: str) -> tuple[User, ApiToken] | None:
    """Validate an opaque bearer token against its stored SHA-256 hash."""
    if not raw_token or not raw_token.strip():
        return None
    digest = hash_token(raw_token.strip())
    stmt = select(ApiToken).where(ApiToken.token_hash == digest)
    token_row = db.execute(stmt).scalar_one_or_none()
    if token_row is None:
        return None
    if token_row.revoked_at is not None:
        return None
    if ensure_aware_utc(token_row.expires_at) <= utcnow():
        return None
    user = db.get(User, token_row.user_id)
    if user is None:
        return None
    return user, token_row


def extract_bearer_token(authorization: str | None) -> str | None:
    if not authorization:
        return None
    parts = authorization.strip().split(" ", 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return None
    token = parts[1].strip()
    return token or None


def get_current_auth(
    authorization: str | None = Header(default=None),
    db: Session = Depends(get_db),
) -> tuple[User, ApiToken]:
    raw_token = extract_bearer_token(authorization)
    if not raw_token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"code": "AUTH_REQUIRED", "message": "Missing or malformed Bearer token."},
            headers={"WWW-Authenticate": "Bearer"},
        )
    resolved = resolve_bearer_token(db, raw_token)
    if resolved is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"code": "INVALID_TOKEN", "message": "Token is invalid, revoked, or expired."},
            headers={"WWW-Authenticate": "Bearer"},
        )
    return resolved


def get_current_user(auth: tuple[User, ApiToken] = Depends(get_current_auth)) -> User:
    return auth[0]
