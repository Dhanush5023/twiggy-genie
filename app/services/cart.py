"""User-scoped cart service with deterministic Decimal totals and guardrail checks."""

from __future__ import annotations

import hashlib
import json
from decimal import Decimal
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import Cart, CartItem, Dish, OrderConfirmation, Restaurant, User
from app.security import new_id
from app.services.catalog import get_user_delivery_address
from app.services.errors import DomainError
from app.services.geo import calculate_eta_minutes
from app.services.guardrails import (
    requires_high_value_confirmation,
    to_money,
    validate_dish_for_user,
)

MAX_ITEM_QUANTITY = 50


def get_or_create_cart(db: Session, user: User) -> Cart:
    cart = db.execute(select(Cart).where(Cart.user_id == user.id)).scalar_one_or_none()
    if cart is None:
        cart = Cart(id=new_id("cart"), user_id=user.id, restaurant_id=None)
        db.add(cart)
        db.flush()
    return cart


def invalidate_pending_confirmations(db: Session, user_id: str) -> None:
    """Invalidate any unconsumed order confirmation when a user's cart changes."""
    db.execute(
        update(OrderConfirmation)
        .where(
            OrderConfirmation.user_id == user_id,
            OrderConfirmation.status == "PENDING",
        )
        .values(status="INVALIDATED")
        .execution_options(synchronize_session=False)
    )


def compute_cart_snapshot_hash(
    *,
    restaurant_id: str,
    delivery_address_id: str,
    items: list[tuple[str, int, Decimal]],
    subtotal: Decimal,
    delivery_fee: Decimal,
    total: Decimal,
) -> str:
    canonical = {
        "restaurant_id": restaurant_id,
        "delivery_address_id": delivery_address_id,
        "items": [
            {"dish_id": dish_id, "quantity": qty, "unit_price": str(to_money(price))}
            for dish_id, qty, price in sorted(items, key=lambda x: x[0])
        ],
        "subtotal": str(to_money(subtotal)),
        "delivery_fee": str(to_money(delivery_fee)),
        "total": str(to_money(total)),
    }
    encoded = json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def add_to_cart(
    db: Session,
    user: User,
    *,
    dish_id: str,
    quantity: int = 1,
    replace_cart: bool = False,
) -> dict[str, Any]:
    """Validate guardrails and add a dish to the authenticated user's cart."""
    if quantity < 1 or quantity > MAX_ITEM_QUANTITY:
        raise DomainError(
            "INVALID_QUANTITY",
            f"Quantity must be between 1 and {MAX_ITEM_QUANTITY}.",
            status_code=422,
        )

    dish = db.get(Dish, dish_id.strip().upper())
    if dish is None:
        dish = db.get(Dish, dish_id.strip())
    if dish is None:
        raise DomainError("DISH_NOT_FOUND", f"Dish {dish_id!r} was not found.", status_code=404)

    restaurant = db.get(Restaurant, dish.restaurant_id)
    if restaurant is None:
        raise DomainError(
            "RESTAURANT_NOT_FOUND",
            f"Restaurant {dish.restaurant_id!r} was not found.",
            status_code=404,
        )

    # Hard backend guardrail check — never bypassed by LLM or MCP client
    check = validate_dish_for_user(
        veg_type=dish.veg_type,
        jain_friendly=dish.jain_friendly,
        dish_allergens=dish.allergens,
        user_diet=user.diet,
        user_allergens=user.allergens,
        restaurant_is_open=restaurant.is_open,
        dish_is_available=dish.is_available,
    )
    if not check.allowed:
        raise DomainError(
            check.code or "GUARDRAIL_REJECTED",
            check.reason or "Dish violates user safety constraints.",
            status_code=400,
            details={
                "dish_id": dish.id,
                "dish_name": dish.name,
                "restaurant_id": restaurant.id,
                "restaurant_is_open": restaurant.is_open,
            },
        )

    cart = get_or_create_cart(db, user)
    existing_items = db.execute(select(CartItem).where(CartItem.cart_id == cart.id)).scalars().all()

    if existing_items and (
        replace_cart or (cart.restaurant_id and cart.restaurant_id != restaurant.id)
    ):
        if not replace_cart:
            raise DomainError(
                "DIFFERENT_RESTAURANT_IN_CART",
                (
                    f"Your cart currently holds items from {cart.restaurant_id}. "
                    "Clear your cart or pass replace_cart=true to switch restaurants."
                ),
                status_code=409,
                details={
                    "current_restaurant_id": cart.restaurant_id,
                    "requested_restaurant_id": restaurant.id,
                },
            )
        for row in existing_items:
            db.delete(row)
        db.flush()
        existing_items = []

    cart.restaurant_id = restaurant.id
    existing = next((item for item in existing_items if item.dish_id == dish.id), None)
    if existing is not None:
        new_qty = existing.quantity + quantity
        if new_qty > MAX_ITEM_QUANTITY:
            raise DomainError(
                "INVALID_QUANTITY",
                f"Maximum quantity per dish is {MAX_ITEM_QUANTITY}.",
                status_code=422,
            )
        existing.quantity = new_qty
    else:
        db.add(
            CartItem(
                id=new_id("ci"),
                cart_id=cart.id,
                dish_id=dish.id,
                quantity=quantity,
            )
        )

    invalidate_pending_confirmations(db, user.id)
    db.commit()
    return view_cart(db, user)


def update_cart_item(
    db: Session,
    user: User,
    *,
    dish_id: str,
    quantity: int,
) -> dict[str, Any]:
    """Set exact quantity for an item in the user's cart (0 removes it)."""
    if quantity < 0 or quantity > MAX_ITEM_QUANTITY:
        raise DomainError(
            "INVALID_QUANTITY",
            f"Quantity must be between 0 and {MAX_ITEM_QUANTITY}.",
            status_code=422,
        )
    cart = get_or_create_cart(db, user)
    item = db.execute(
        select(CartItem).where(
            CartItem.cart_id == cart.id,
            CartItem.dish_id == dish_id.strip().upper(),
        )
    ).scalar_one_or_none()
    if item is None:
        raise DomainError(
            "CART_ITEM_NOT_FOUND",
            f"Dish {dish_id!r} is not in your cart.",
            status_code=404,
        )

    if quantity == 0:
        db.delete(item)
        db.flush()
    else:
        dish = db.get(Dish, item.dish_id)
        restaurant = db.get(Restaurant, dish.restaurant_id) if dish else None
        if dish is None or restaurant is None:
            raise DomainError("DISH_NOT_FOUND", "Dish no longer exists.", status_code=404)
        check = validate_dish_for_user(
            veg_type=dish.veg_type,
            jain_friendly=dish.jain_friendly,
            dish_allergens=dish.allergens,
            user_diet=user.diet,
            user_allergens=user.allergens,
            restaurant_is_open=restaurant.is_open,
            dish_is_available=dish.is_available,
        )
        if not check.allowed:
            raise DomainError(
                check.code or "GUARDRAIL_REJECTED",
                check.reason or "Dish violates user safety constraints.",
                status_code=400,
            )
        item.quantity = quantity
        db.flush()

    remaining = db.execute(select(CartItem).where(CartItem.cart_id == cart.id)).scalars().all()
    if not remaining:
        cart.restaurant_id = None

    invalidate_pending_confirmations(db, user.id)
    db.commit()
    return view_cart(db, user)


def clear_cart(db: Session, user: User) -> dict[str, Any]:
    cart = get_or_create_cart(db, user)
    items = db.execute(select(CartItem).where(CartItem.cart_id == cart.id)).scalars().all()
    for item in items:
        db.delete(item)
    cart.restaurant_id = None
    invalidate_pending_confirmations(db, user.id)
    db.commit()
    return view_cart(db, user)


def view_cart(db: Session, user: User, *, address_id: str | None = None) -> dict[str, Any]:
    """Return the authenticated user's cart with exact Decimal totals and ETA."""
    settings = get_settings()
    cart = get_or_create_cart(db, user)
    rows = db.execute(
        select(CartItem, Dish)
        .join(Dish, CartItem.dish_id == Dish.id)
        .where(CartItem.cart_id == cart.id)
        .order_by(CartItem.created_at.asc())
    ).all()

    if not rows:
        return {
            "cart_id": cart.id,
            "user_id": user.id,
            "restaurant_id": None,
            "restaurant_name": None,
            "restaurant_is_open": None,
            "item_count": 0,
            "items": [],
            "subtotal": "0.00",
            "delivery_fee": "0.00",
            "total": "0.00",
            "eta_minutes": None,
            "distance_km": None,
            "exceeds_user_budget": False,
            "requires_high_value_confirmation": False,
            "profile_budget": str(to_money(user.default_budget))
            if user.default_budget is not None
            else None,
        }

    restaurant = db.get(Restaurant, rows[0][1].restaurant_id)
    assert restaurant is not None
    addr = get_user_delivery_address(db, user, address_id=address_id)

    subtotal = Decimal("0.00")
    max_prep = 0
    total_qty = 0
    items_payload: list[dict[str, Any]] = []
    for cart_item, dish in rows:
        unit_price = to_money(dish.price)
        line_total = to_money(unit_price * cart_item.quantity)
        subtotal = to_money(subtotal + line_total)
        max_prep = max(max_prep, dish.prep_minutes)
        total_qty += cart_item.quantity
        items_payload.append(
            {
                "dish_id": dish.id,
                "name": dish.name,
                "veg_type": dish.veg_type,
                "jain_friendly": dish.jain_friendly,
                "spice_level": dish.spice_level,
                "allergens": list(dish.allergens or []),
                "unit_price": str(unit_price),
                "quantity": cart_item.quantity,
                "line_total": str(line_total),
                "prep_minutes": dish.prep_minutes,
            }
        )

    delivery_fee = to_money(settings.delivery_fee)
    total = to_money(subtotal + delivery_fee)
    distance_km, travel_minutes, eta_minutes = calculate_eta_minutes(
        max_prep, restaurant.lat, restaurant.lng, addr.lat, addr.lng
    )
    budget_dec = to_money(user.default_budget) if user.default_budget is not None else None
    exceeds_budget = budget_dec is not None and total > budget_dec
    high_value = requires_high_value_confirmation(total, settings.high_value_threshold)

    return {
        "cart_id": cart.id,
        "user_id": user.id,
        "restaurant_id": restaurant.id,
        "restaurant_name": restaurant.name,
        "restaurant_is_open": restaurant.is_open,
        "delivery_address": {
            "id": addr.id,
            "label": addr.label,
            "address_line": addr.address_line,
            "city": addr.city,
        },
        "item_count": total_qty,
        "items": items_payload,
        "subtotal": str(subtotal),
        "delivery_fee": str(delivery_fee),
        "total": str(total),
        "distance_km": distance_km,
        "travel_minutes": travel_minutes,
        "eta_minutes": eta_minutes,
        "exceeds_user_budget": exceeds_budget,
        "requires_high_value_confirmation": high_value,
        "profile_budget": str(budget_dec) if budget_dec is not None else None,
    }
