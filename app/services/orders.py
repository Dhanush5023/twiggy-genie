"""Order preview, atomic confirmation consumption, placement, tracking, and cancellation."""

from __future__ import annotations

import secrets
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import (
    CartItem,
    DeliveryAddress,
    Dish,
    Order,
    OrderConfirmation,
    OrderItem,
    OrderStatusHistory,
    Restaurant,
    User,
    utcnow,
)
from app.security import ensure_aware_utc, new_id
from app.services.cart import (
    compute_cart_snapshot_hash,
    get_or_create_cart,
    invalidate_pending_confirmations,
)
from app.services.catalog import get_user_delivery_address
from app.services.errors import DomainError
from app.services.geo import calculate_eta_minutes
from app.services.guardrails import (
    requires_high_value_confirmation,
    to_money,
    validate_dish_for_user,
)

ORDER_LIFECYCLE = ("PLACED", "ACCEPTED", "PREPARING", "OUT_FOR_DELIVERY", "DELIVERED")
CANCELLABLE_STATUSES = frozenset({"PLACED", "ACCEPTED", "PREPARING"})
VALID_TRANSITIONS: dict[str, set[str]] = {
    "PLACED": {"ACCEPTED", "CANCELLED"},
    "ACCEPTED": {"PREPARING", "CANCELLED"},
    "PREPARING": {"OUT_FOR_DELIVERY", "CANCELLED"},
    "OUT_FOR_DELIVERY": {"DELIVERED"},
    "DELIVERED": set(),
    "CANCELLED": set(),
}


def _load_validated_cart_state(
    db: Session,
    user: User,
    *,
    address_id: str | None = None,
) -> tuple[
    Restaurant,
    DeliveryAddress,
    list[tuple[CartItem, Dish]],
    Decimal,
    Decimal,
    Decimal,
    int,
    float,
    str,
]:
    settings = get_settings()
    cart = get_or_create_cart(db, user)
    rows = db.execute(
        select(CartItem, Dish)
        .join(Dish, CartItem.dish_id == Dish.id)
        .where(CartItem.cart_id == cart.id)
        .order_by(CartItem.created_at.asc())
    ).all()
    if not rows:
        raise DomainError("EMPTY_CART", "Your cart is empty.", status_code=400)

    restaurant_ids = {dish.restaurant_id for _, dish in rows}
    if len(restaurant_ids) != 1:
        raise DomainError(
            "MULTIPLE_RESTAURANTS_IN_CART",
            "Cart must contain items from a single restaurant.",
            status_code=400,
        )
    restaurant = db.get(Restaurant, next(iter(restaurant_ids)))
    if restaurant is None:
        raise DomainError("RESTAURANT_NOT_FOUND", "Restaurant no longer exists.", status_code=404)

    if not restaurant.is_open:
        raise DomainError(
            "RESTAURANT_CLOSED",
            f"{restaurant.name} ({restaurant.id}) is currently closed and cannot accept orders.",
            status_code=400,
            details={"restaurant_id": restaurant.id},
        )

    for _, dish in rows:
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
                f"{dish.name} ({dish.id}): {check.reason}",
                status_code=400,
                details={"dish_id": dish.id, "dish_name": dish.name},
            )

    addr = get_user_delivery_address(db, user, address_id=address_id)
    subtotal = Decimal("0.00")
    max_prep = 0
    snapshot_items: list[tuple[str, int, Decimal]] = []
    for cart_item, dish in rows:
        unit_price = to_money(dish.price)
        line_total = to_money(unit_price * cart_item.quantity)
        subtotal = to_money(subtotal + line_total)
        max_prep = max(max_prep, dish.prep_minutes)
        snapshot_items.append((dish.id, cart_item.quantity, unit_price))

    delivery_fee = to_money(settings.delivery_fee)
    total = to_money(subtotal + delivery_fee)
    distance_km, _, eta_minutes = calculate_eta_minutes(
        max_prep, restaurant.lat, restaurant.lng, addr.lat, addr.lng
    )
    snap_hash = compute_cart_snapshot_hash(
        restaurant_id=restaurant.id,
        delivery_address_id=addr.id,
        items=snapshot_items,
        subtotal=subtotal,
        delivery_fee=delivery_fee,
        total=total,
    )
    return (
        restaurant,
        addr,
        rows,
        subtotal,
        delivery_fee,
        total,
        eta_minutes,
        distance_km,
        snap_hash,
    )


def preview_order(
    db: Session,
    user: User,
    *,
    address_id: str | None = None,
) -> dict[str, Any]:
    """Validate cart and issue a short-lived, user-scoped confirmation_id."""
    settings = get_settings()
    (
        restaurant,
        addr,
        rows,
        subtotal,
        delivery_fee,
        total,
        eta_minutes,
        distance_km,
        snap_hash,
    ) = _load_validated_cart_state(db, user, address_id=address_id)

    invalidate_pending_confirmations(db, user.id)

    high_value = requires_high_value_confirmation(total, settings.high_value_threshold)
    budget_dec = to_money(user.default_budget) if user.default_budget is not None else None
    exceeds_budget = budget_dec is not None and total > budget_dec

    now = utcnow()
    expires_at = now + timedelta(seconds=settings.confirmation_ttl_seconds)
    confirmation_id = f"CFM-{secrets.token_urlsafe(16)}"

    confirmation = OrderConfirmation(
        id=confirmation_id,
        user_id=user.id,
        restaurant_id=restaurant.id,
        delivery_address_id=addr.id,
        cart_snapshot_hash=snap_hash,
        subtotal=subtotal,
        delivery_fee=delivery_fee,
        total=total,
        eta_minutes=eta_minutes,
        requires_high_value_confirm=high_value,
        status="PENDING",
        expires_at=expires_at,
    )
    db.add(confirmation)
    db.commit()

    warnings: list[str] = []
    if exceeds_budget:
        warnings.append(
            f"Order total ₹{total} exceeds your default profile budget of ₹{budget_dec}."
        )
    if high_value:
        warnings.append(
            f"Order total ₹{total} exceeds ₹{to_money(settings.high_value_threshold)}. "
            "Explicit secondary confirmation (confirm_high_value=true) is required to place it."
        )

    return {
        "confirmation_id": confirmation.id,
        "status": "PENDING",
        "expires_at": ensure_aware_utc(confirmation.expires_at).isoformat(),
        "restaurant_id": restaurant.id,
        "restaurant_name": restaurant.name,
        "delivery_address": {
            "id": addr.id,
            "label": addr.label,
            "address_line": addr.address_line,
            "city": addr.city,
        },
        "items": [
            {
                "dish_id": dish.id,
                "name": dish.name,
                "veg_type": dish.veg_type,
                "jain_friendly": dish.jain_friendly,
                "allergens": list(dish.allergens or []),
                "unit_price": str(to_money(dish.price)),
                "quantity": cart_item.quantity,
                "line_total": str(to_money(to_money(dish.price) * cart_item.quantity)),
            }
            for cart_item, dish in rows
        ],
        "subtotal": str(subtotal),
        "delivery_fee": str(delivery_fee),
        "total": str(total),
        "distance_km": distance_km,
        "eta_minutes": eta_minutes,
        "profile_budget": str(budget_dec) if budget_dec is not None else None,
        "exceeds_user_budget": exceeds_budget,
        "requires_high_value_confirmation": high_value,
        "high_value_threshold": str(to_money(settings.high_value_threshold)),
        "warnings": warnings,
    }


def place_order(
    db: Session,
    user: User,
    *,
    confirmation_id: str,
    confirm_high_value: bool = False,
) -> dict[str, Any]:
    """Place an order only after atomically validating & consuming a confirmation_id."""
    if not confirmation_id or not confirmation_id.strip():
        raise DomainError(
            "CONFIRMATION_REQUIRED",
            "A valid confirmation_id from preview_order is required to place an order.",
            status_code=400,
        )

    cid = confirmation_id.strip()
    now = utcnow()
    settings = get_settings()

    # Strictly scoped to user_id so one user cannot even probe another user's confirmation_id
    confirmation = db.execute(
        select(OrderConfirmation).where(
            OrderConfirmation.id == cid,
            OrderConfirmation.user_id == user.id,
        )
    ).scalar_one_or_none()
    if confirmation is None:
        raise DomainError(
            "CONFIRMATION_NOT_FOUND",
            "Confirmation ID is invalid or does not belong to this user.",
            status_code=404,
        )

    if confirmation.status == "CONSUMED":
        raise DomainError(
            "CONFIRMATION_ALREADY_USED",
            "This confirmation ID has already been used.",
            status_code=409,
        )
    if confirmation.status == "INVALIDATED":
        raise DomainError(
            "CONFIRMATION_INVALIDATED",
            "This confirmation ID is no longer valid. Please call preview_order again.",
            status_code=409,
        )
    if confirmation.status == "EXPIRED" or ensure_aware_utc(confirmation.expires_at) <= now:
        if confirmation.status == "PENDING":
            confirmation.status = "EXPIRED"
            db.commit()
        raise DomainError(
            "CONFIRMATION_EXPIRED",
            "This confirmation ID has expired. Please call preview_order again.",
            status_code=409,
        )

    if confirmation.requires_high_value_confirm and not confirm_high_value:
        raise DomainError(
            "HIGH_VALUE_CONFIRMATION_REQUIRED",
            (
                f"Order total ₹{to_money(confirmation.total)} exceeds "
                f"₹{to_money(settings.high_value_threshold)}. Ask the user again and pass "
                "confirm_high_value=true."
            ),
            status_code=400,
            details={
                "total": str(to_money(confirmation.total)),
                "threshold": str(to_money(settings.high_value_threshold)),
            },
        )

    # Full revalidation right before atomic consume
    try:
        (
            restaurant,
            addr,
            rows,
            subtotal,
            delivery_fee,
            total,
            eta_minutes,
            _,
            snap_hash,
        ) = _load_validated_cart_state(db, user, address_id=confirmation.delivery_address_id)
    except DomainError:
        # Conditional UPDATE so a losing concurrent thread never overwrites CONSUMED
        db.execute(
            update(OrderConfirmation)
            .where(
                OrderConfirmation.id == cid,
                OrderConfirmation.user_id == user.id,
                OrderConfirmation.status == "PENDING",
            )
            .values(status="INVALIDATED")
            .execution_options(synchronize_session=False)
        )
        db.commit()
        raise

    if (
        restaurant.id != confirmation.restaurant_id
        or snap_hash != confirmation.cart_snapshot_hash
    ):
        db.execute(
            update(OrderConfirmation)
            .where(
                OrderConfirmation.id == cid,
                OrderConfirmation.user_id == user.id,
                OrderConfirmation.status == "PENDING",
            )
            .values(status="INVALIDATED")
            .execution_options(synchronize_session=False)
        )
        db.commit()
        raise DomainError(
            "CART_CHANGED_AFTER_PREVIEW",
            "Your cart or delivery details changed after preview_order. Please preview again.",
            status_code=409,
        )

    if requires_high_value_confirmation(total, settings.high_value_threshold) and (
        not confirm_high_value
    ):
        raise DomainError(
            "HIGH_VALUE_CONFIRMATION_REQUIRED",
            (
                f"Order total ₹{total} exceeds ₹{to_money(settings.high_value_threshold)}. "
                "Explicit secondary confirmation is required."
            ),
            status_code=400,
        )

    # Atomic conditional UPDATE prevents double placement under concurrent requests
    consume_res = db.execute(
        update(OrderConfirmation)
        .where(
            OrderConfirmation.id == cid,
            OrderConfirmation.user_id == user.id,
            OrderConfirmation.status == "PENDING",
            OrderConfirmation.expires_at > now,
        )
        .values(status="CONSUMED", consumed_at=now)
        .execution_options(synchronize_session=False)
    )
    if consume_res.rowcount != 1:
        db.rollback()
        raise DomainError(
            "CONFIRMATION_ALREADY_USED",
            "Confirmation ID was already consumed or expired.",
            status_code=409,
        )

    order = Order(
        id=new_id("ORD"),
        user_id=user.id,
        restaurant_id=restaurant.id,
        confirmation_id=cid,
        delivery_address_snapshot=addr.address_line,
        delivery_city=addr.city,
        delivery_lat=addr.lat,
        delivery_lng=addr.lng,
        status="PLACED",
        subtotal=subtotal,
        delivery_fee=delivery_fee,
        total=total,
        eta_minutes=eta_minutes,
        high_value_confirmed=bool(
            requires_high_value_confirmation(total, settings.high_value_threshold)
            and confirm_high_value
        ),
        placed_at=now,
    )
    db.add(order)
    db.flush()

    for cart_item, dish in rows:
        unit_price = to_money(dish.price)
        db.add(
            OrderItem(
                id=new_id("oi"),
                order_id=order.id,
                dish_id=dish.id,
                dish_name=dish.name,
                veg_type=dish.veg_type,
                jain_friendly=dish.jain_friendly,
                allergens=list(dish.allergens or []),
                unit_price=unit_price,
                quantity=cart_item.quantity,
                line_total=to_money(unit_price * cart_item.quantity),
            )
        )

    db.add(
        OrderStatusHistory(
            id=new_id("osh"),
            order_id=order.id,
            from_status=None,
            to_status="PLACED",
            note="Order placed after explicit confirmation.",
            created_at=now,
        )
    )

    cart = get_or_create_cart(db, user)
    for cart_item, _ in rows:
        db.delete(cart_item)
    cart.restaurant_id = None

    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise DomainError(
            "CONFIRMATION_ALREADY_USED",
            "Duplicate order placement rejected.",
            status_code=409,
        ) from exc

    db.refresh(order)
    return serialize_order(db, order)


def sync_order_status(db: Session, order: Order, *, now: datetime | None = None) -> bool:
    """Deterministically advance order status based on elapsed time since placement."""
    if order.status in ("DELIVERED", "CANCELLED"):
        return False
    step_seconds = get_settings().order_step_seconds
    if step_seconds <= 0:
        return False

    current_time = ensure_aware_utc(now or utcnow())
    placed_at = ensure_aware_utc(order.placed_at)
    elapsed = max(0.0, (current_time - placed_at).total_seconds())
    target_idx = min(len(ORDER_LIFECYCLE) - 1, int(elapsed // step_seconds))
    current_idx = ORDER_LIFECYCLE.index(order.status)
    if target_idx <= current_idx:
        return False

    for next_idx in range(current_idx + 1, target_idx + 1):
        prev_status = ORDER_LIFECYCLE[next_idx - 1]
        next_status = ORDER_LIFECYCLE[next_idx]
        step_time = placed_at + timedelta(seconds=next_idx * step_seconds)
        order.status = next_status
        db.add(
            OrderStatusHistory(
                id=new_id("osh"),
                order_id=order.id,
                from_status=prev_status,
                to_status=next_status,
                note="Simulated lifecycle transition.",
                created_at=step_time,
            )
        )
    db.commit()
    db.refresh(order)
    return True


def _get_user_order(db: Session, user: User, order_id: str) -> Order:
    order = db.execute(
        select(Order).where(Order.id == order_id.strip(), Order.user_id == user.id)
    ).scalar_one_or_none()
    if order is None:
        raise DomainError("ORDER_NOT_FOUND", "Order not found for this user.", status_code=404)
    return order


def serialize_order(db: Session, order: Order) -> dict[str, Any]:
    restaurant = db.get(Restaurant, order.restaurant_id)
    items = db.execute(
        select(OrderItem).where(OrderItem.order_id == order.id)
    ).scalars().all()
    history = db.execute(
        select(OrderStatusHistory)
        .where(OrderStatusHistory.order_id == order.id)
        .order_by(OrderStatusHistory.created_at.asc())
    ).scalars().all()

    remaining_eta = order.eta_minutes
    if order.status == "DELIVERED" or order.status == "CANCELLED":
        remaining_eta = 0
    elif order.status == "OUT_FOR_DELIVERY":
        remaining_eta = max(3, order.eta_minutes // 3)
    elif order.status == "PREPARING":
        remaining_eta = max(5, (order.eta_minutes * 2) // 3)

    return {
        "order_id": order.id,
        "user_id": order.user_id,
        "restaurant_id": order.restaurant_id,
        "restaurant_name": restaurant.name if restaurant else order.restaurant_id,
        "status": order.status,
        "subtotal": str(to_money(order.subtotal)),
        "delivery_fee": str(to_money(order.delivery_fee)),
        "total": str(to_money(order.total)),
        "eta_minutes": remaining_eta,
        "original_eta_minutes": order.eta_minutes,
        "delivery_address": order.delivery_address_snapshot,
        "delivery_city": order.delivery_city,
        "high_value_confirmed": order.high_value_confirmed,
        "cancellation_reason": order.cancellation_reason,
        "placed_at": ensure_aware_utc(order.placed_at).isoformat(),
        "items": [
            {
                "dish_id": item.dish_id,
                "name": item.dish_name,
                "veg_type": item.veg_type,
                "jain_friendly": item.jain_friendly,
                "allergens": list(item.allergens or []),
                "unit_price": str(to_money(item.unit_price)),
                "quantity": item.quantity,
                "line_total": str(to_money(item.line_total)),
            }
            for item in items
        ],
        "status_history": [
            {
                "from_status": entry.from_status,
                "to_status": entry.to_status,
                "note": entry.note,
                "timestamp": ensure_aware_utc(entry.created_at).isoformat(),
            }
            for entry in history
        ],
    }


def list_orders(db: Session, user: User) -> list[dict[str, Any]]:
    orders = db.execute(
        select(Order).where(Order.user_id == user.id).order_by(Order.placed_at.desc())
    ).scalars().all()
    for order in orders:
        sync_order_status(db, order)
    return [serialize_order(db, order) for order in orders]


def track_order(db: Session, user: User, *, order_id: str) -> dict[str, Any]:
    order = _get_user_order(db, user, order_id)
    sync_order_status(db, order)
    return serialize_order(db, order)


def advance_order_status(db: Session, user: User, *, order_id: str) -> dict[str, Any]:
    """Advance an order by one valid lifecycle step (deterministic simulator control)."""
    order = _get_user_order(db, user, order_id)
    if order.status in ("DELIVERED", "CANCELLED"):
        raise DomainError(
            "INVALID_STATUS_TRANSITION",
            f"Cannot advance order from terminal status '{order.status}'.",
            status_code=409,
        )
    idx = ORDER_LIFECYCLE.index(order.status)
    prev_status = order.status
    next_status = ORDER_LIFECYCLE[idx + 1]
    order.status = next_status
    db.add(
        OrderStatusHistory(
            id=new_id("osh"),
            order_id=order.id,
            from_status=prev_status,
            to_status=next_status,
            note="Manual simulator advancement.",
            created_at=utcnow(),
        )
    )
    db.commit()
    db.refresh(order)
    return serialize_order(db, order)


def transition_order_status(
    db: Session, user: User, *, order_id: str, target_status: str
) -> dict[str, Any]:
    """Strictly validate and apply an explicit lifecycle state transition."""
    order = _get_user_order(db, user, order_id)
    target = target_status.strip().upper()
    allowed = VALID_TRANSITIONS.get(order.status, set())
    if target not in allowed:
        raise DomainError(
            "INVALID_STATUS_TRANSITION",
            f"Invalid transition from '{order.status}' to '{target}'.",
            status_code=409,
            details={"current_status": order.status, "allowed_next": sorted(allowed)},
        )
    prev = order.status
    order.status = target
    db.add(
        OrderStatusHistory(
            id=new_id("osh"),
            order_id=order.id,
            from_status=prev,
            to_status=target,
            note=f"Transitioned from {prev} to {target}.",
            created_at=utcnow(),
        )
    )
    db.commit()
    db.refresh(order)
    return serialize_order(db, order)


def cancel_order(
    db: Session, user: User, *, order_id: str, reason: str | None = None
) -> dict[str, Any]:
    """Cancel an order only if it has not yet reached OUT_FOR_DELIVERY or DELIVERED."""
    order = _get_user_order(db, user, order_id)
    sync_order_status(db, order)
    if order.status not in CANCELLABLE_STATUSES:
        raise DomainError(
            "CANNOT_CANCEL_ORDER",
            f"Order cannot be cancelled while in status '{order.status}'.",
            status_code=409,
            details={"current_status": order.status},
        )
    prev_status = order.status
    order.status = "CANCELLED"
    order.cancellation_reason = (reason or "Cancelled by user").strip()[:255]
    db.add(
        OrderStatusHistory(
            id=new_id("osh"),
            order_id=order.id,
            from_status=prev_status,
            to_status="CANCELLED",
            note=order.cancellation_reason,
            created_at=utcnow(),
        )
    )
    db.commit()
    db.refresh(order)
    return serialize_order(db, order)
