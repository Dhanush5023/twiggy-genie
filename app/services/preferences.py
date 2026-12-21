"""G2 preference memory and time-of-day smart suggestions (IST, no external APIs)."""

from __future__ import annotations

from collections import Counter
from datetime import UTC, datetime, timedelta, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Order, OrderItem, Restaurant, User
from app.services import catalog as catalog_service

IST = timezone(timedelta(hours=5, minutes=30))


def get_user_usual(db: Session, user: User) -> dict[str, Any] | None:
    """Return the authenticated user's most-ordered (or latest non-cancelled) dish & restaurant."""
    orders = db.execute(
        select(Order)
        .where(Order.user_id == user.id, Order.status != "CANCELLED")
        .order_by(Order.placed_at.desc())
        .limit(25)
    ).scalars().all()
    if not orders:
        return None

    order_ids = [o.id for o in orders]
    items = db.execute(
        select(OrderItem).where(OrderItem.order_id.in_(order_ids))
    ).scalars().all()
    if not items:
        return None

    order_map = {o.id: o for o in orders}
    combo_counts: Counter[tuple[str, str, str]] = Counter()
    latest_qty: dict[tuple[str, str, str], int] = {}
    for item in items:
        ord_row = order_map.get(item.order_id)
        if ord_row is None:
            continue
        key = (ord_row.restaurant_id, item.dish_id, item.dish_name)
        combo_counts[key] += item.quantity
        if key not in latest_qty:
            latest_qty[key] = item.quantity

    (rest_id, dish_id, dish_name), total_ordered = combo_counts.most_common(1)[0]
    restaurant = db.get(Restaurant, rest_id)
    return {
        "restaurant_id": rest_id,
        "restaurant_name": restaurant.name if restaurant else rest_id,
        "restaurant_is_open": bool(restaurant.is_open) if restaurant else False,
        "dish_id": dish_id,
        "dish_name": dish_name,
        "suggested_quantity": max(1, min(10, latest_qty[(rest_id, dish_id, dish_name)])),
        "times_ordered": total_ordered,
        "prompt_text": (
            f"order my usual ({dish_name} from {restaurant.name if restaurant else rest_id})"
        ),
    }


def current_meal_slot(now_utc: datetime | None = None) -> dict[str, Any]:
    """Return the IST time-of-day meal slot and preferred cuisines/spice."""
    dt_ist = (now_utc or datetime.now(UTC)).astimezone(IST)
    hour = dt_ist.hour + dt_ist.minute / 60.0
    if 6.0 <= hour < 11.0:
        return {
            "slot": "breakfast",
            "label": "Breakfast",
            "ist_time": dt_ist.strftime("%H:%M IST"),
            "cuisines": ["South Indian", "Healthy"],
            "max_spice_level": 3,
        }
    if 11.0 <= hour < 16.0:
        return {
            "slot": "lunch",
            "label": "Lunch",
            "ist_time": dt_ist.strftime("%H:%M IST"),
            "cuisines": ["North Indian", "Biryani", "South Indian"],
            "max_spice_level": None,
        }
    if 16.0 <= hour < 19.5:
        return {
            "slot": "snacks",
            "label": "Evening Snacks",
            "ist_time": dt_ist.strftime("%H:%M IST"),
            "cuisines": ["Street Food", "Desserts"],
            "max_spice_level": None,
        }
    if 19.5 <= hour < 23.0:
        return {
            "slot": "dinner",
            "label": "Dinner",
            "ist_time": dt_ist.strftime("%H:%M IST"),
            "cuisines": ["North Indian", "Biryani", "Chinese", "South Indian"],
            "max_spice_level": None,
        }
    return {
        "slot": "late_night",
        "label": "Late Night",
        "ist_time": dt_ist.strftime("%H:%M IST"),
        "cuisines": ["North Indian", "Chinese", "Street Food"],
        "max_spice_level": None,
    }


def get_time_of_day_suggestions(
    db: Session,
    user: User,
    *,
    now_utc: datetime | None = None,
    limit: int = 3,
) -> dict[str, Any]:
    """Suggest safe open restaurants tailored to the current IST meal slot and user profile."""
    slot = current_meal_slot(now_utc)
    suggestions: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for cuisine in slot["cuisines"]:
        if len(suggestions) >= limit:
            break
        res = catalog_service.search_restaurants(
            db,
            user=user,
            cuisine=cuisine,
            max_spice_level=slot["max_spice_level"],
            open_only=True,
            limit=2,
        )
        for rest in res["restaurants"]:
            if rest["id"] in seen_ids:
                continue
            seen_ids.add(rest["id"])
            suggestions.append(rest)
            if len(suggestions) >= limit:
                break

    if not suggestions:
        res = catalog_service.search_restaurants(db, user=user, open_only=True, limit=limit)
        suggestions = res["restaurants"]

    return {
        "meal_slot": slot["slot"],
        "label": slot["label"],
        "ist_time": slot["ist_time"],
        "city": user.default_city,
        "diet": user.diet,
        "excluded_allergens": list(user.allergens or []),
        "restaurants": suggestions,
    }
