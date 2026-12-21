"""Twiggy Genie FastAPI application — Commerce API, Auth, Genie Agent, UI, and /mcp."""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import AsyncIterator
from decimal import Decimal
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Query, Request, status
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session
from starlette.routing import Route

from app.agent.genie import GenieAgent
from app.agent.llm_adapter import build_llm_adapter
from app.agent.mcp_client import InProcessMCPCaller
from app.config import get_settings
from app.db import get_db, init_db
from app.mcp_server import build_mcp_asgi, create_mcp_server
from app.models import (
    ApiToken,
    ChatMessage,
    ChatSession,
    DeliveryAddress,
    Dish,
    Restaurant,
    User,
    utcnow,
)
from app.schemas import (
    AddressCreateRequest,
    AddToCartRequest,
    CancelOrderRequest,
    ChatRequest,
    ChatResponse,
    EvalTokenRequest,
    EvalTokenResponse,
    LoginRequest,
    PlaceOrderRequest,
    PreviewOrderRequest,
    ProfileUpdateRequest,
    RegisterRequest,
    UpdateCartItemRequest,
)
from app.security import (
    create_user_with_default_address,
    extract_bearer_token,
    get_current_auth,
    get_current_user,
    issue_api_token,
    new_id,
    verify_password,
)
from app.services import cart as cart_service
from app.services import catalog as catalog_service
from app.services import orders as order_service
from app.services import preferences as preferences_service
from app.services.errors import DomainError
from app.services.geo import canonicalize_city, default_coords_for_city
from app.services.guardrails import to_money

STATIC_DIR = Path(__file__).resolve().parent / "static"


def _serialize_user(db: Session, user: User) -> dict[str, Any]:
    addresses = db.execute(
        select(DeliveryAddress)
        .where(DeliveryAddress.user_id == user.id)
        .order_by(DeliveryAddress.is_default.desc(), DeliveryAddress.created_at.asc())
    ).scalars().all()
    return {
        "id": user.id,
        "email": user.email,
        "name": user.name,
        "diet": user.diet,
        "allergens": list(user.allergens or []),
        "default_city": user.default_city,
        "default_budget": str(to_money(user.default_budget))
        if user.default_budget is not None
        else None,
        "addresses": [
            {
                "id": a.id,
                "label": a.label,
                "address_line": a.address_line,
                "city": a.city,
                "lat": a.lat,
                "lng": a.lng,
                "is_default": a.is_default,
            }
            for a in addresses
        ],
    }


def create_app() -> FastAPI:
    settings = get_settings()
    mcp_server = create_mcp_server()
    mcp_asgi, _ = build_mcp_asgi(mcp_server)

    @contextlib.asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        if settings.database_url.startswith("sqlite"):
            init_db()
        async with mcp_server.session_manager.run():
            yield

    app = FastAPI(
        title=settings.app_name,
        version="0.1.0",
        description=(
            "Twiggy Genie Commerce API, MCP Server (/mcp), deterministic guardrails, "
            "and multi-turn web agent."
        ),
        lifespan=lifespan,
    )

    @app.middleware("http")
    async def _security_headers(request: Request, call_next: Any) -> Any:
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        return response

    @app.exception_handler(DomainError)
    async def _domain_error_handler(_req: Request, exc: DomainError) -> JSONResponse:
        return JSONResponse(status_code=exc.status_code, content={"error": exc.to_dict()})

    # ------------------------------------------------------------------
    # Mount exact /mcp Streamable HTTP endpoint (no trailing-slash redirect)
    # ------------------------------------------------------------------
    class _RawASGIWrapper:
        def __init__(self, asgi_app: Any) -> None:
            self._asgi_app = asgi_app

        async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
            await self._asgi_app(scope, receive, send)

    app.router.routes.append(
        Route(
            "/mcp",
            endpoint=_RawASGIWrapper(mcp_asgi),
            methods=["GET", "POST", "DELETE", "OPTIONS"],
        )
    )

    # ------------------------------------------------------------------
    # Health (reflects real DB connectivity and catalog availability)
    # ------------------------------------------------------------------
    @app.get("/health", tags=["system"])
    def health(db: Session = Depends(get_db)) -> JSONResponse:
        adapter = build_llm_adapter()
        try:
            db.execute(text("SELECT 1"))
            rest_count = int(db.execute(select(func.count(Restaurant.id))).scalar_one())
            dish_count = int(db.execute(select(func.count(Dish.id))).scalar_one())
        except Exception:
            return JSONResponse(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                content={
                    "status": "error",
                    "database_connected": False,
                    "catalog_ready": False,
                    "restaurants_loaded": 0,
                    "dishes_loaded": 0,
                    "app": settings.app_name,
                    "agent_mode": adapter.provider_name,
                    "mcp_endpoint": "/mcp",
                },
            )
        catalog_ready = rest_count > 0 and dish_count > 0
        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content={
                "status": "ok" if catalog_ready else "degraded",
                "database_connected": True,
                "catalog_ready": catalog_ready,
                "app": settings.app_name,
                "restaurants_loaded": rest_count,
                "dishes_loaded": dish_count,
                "agent_mode": adapter.provider_name,
                "mcp_endpoint": "/mcp",
            },
        )

    # ------------------------------------------------------------------
    # Official Evaluation Token Contract (EXACT path & response shape)
    # ------------------------------------------------------------------
    @app.post("/api/eval/token", response_model=EvalTokenResponse, tags=["eval"])
    def create_eval_token(
        payload: EvalTokenRequest,
        db: Session = Depends(get_db),
    ) -> EvalTokenResponse:
        eval_email = f"eval-{new_id('u')}@eval.twiggy.local"
        user = create_user_with_default_address(
            db,
            email=eval_email,
            name="Eval User",
            password=None,
            diet=payload.diet,
            allergens=payload.allergens,
            city=payload.city,
            budget=payload.budget,
            is_eval_user=True,
        )
        raw_token, _ = issue_api_token(
            db, user, label="eval", ttl_hours=settings.eval_token_ttl_hours
        )
        db.commit()
        return EvalTokenResponse(token=raw_token)

    # ------------------------------------------------------------------
    # Auth & Profile
    # ------------------------------------------------------------------
    @app.post("/api/auth/register", status_code=status.HTTP_201_CREATED, tags=["auth"])
    def register(payload: RegisterRequest, db: Session = Depends(get_db)) -> dict[str, Any]:
        existing = db.execute(
            select(User).where(User.email == payload.email)
        ).scalar_one_or_none()
        if existing is not None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={"code": "EMAIL_EXISTS", "message": "An account with this email exists."},
            )
        user = create_user_with_default_address(
            db,
            email=payload.email,
            name=payload.name,
            password=payload.password,
            diet=payload.diet,
            allergens=payload.allergens,
            city=payload.city,
            budget=payload.budget,
            address_line=payload.address_line or None,
        )
        raw_token, _ = issue_api_token(db, user, label="web")
        db.commit()
        return {"token": raw_token, "user": _serialize_user(db, user)}

    @app.post("/api/auth/login", tags=["auth"])
    def login(payload: LoginRequest, db: Session = Depends(get_db)) -> dict[str, Any]:
        user = db.execute(
            select(User).where(User.email == payload.email.strip().lower())
        ).scalar_one_or_none()
        if user is None or not verify_password(payload.password, user.password_hash):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail={"code": "INVALID_CREDENTIALS", "message": "Invalid email or password."},
            )
        raw_token, _ = issue_api_token(db, user, label="web")
        db.commit()
        return {"token": raw_token, "user": _serialize_user(db, user)}

    @app.post("/api/auth/logout", tags=["auth"])
    def logout(
        auth: tuple[User, ApiToken] = Depends(get_current_auth),
        db: Session = Depends(get_db),
    ) -> dict[str, str]:
        _, token_row = auth
        token_row.revoked_at = utcnow()
        db.commit()
        return {"status": "logged_out"}

    @app.get("/api/profile", tags=["profile"])
    def get_profile(
        user: User = Depends(get_current_user),
        db: Session = Depends(get_db),
    ) -> dict[str, Any]:
        return _serialize_user(db, user)

    @app.patch("/api/profile", tags=["profile"])
    def update_profile(
        payload: ProfileUpdateRequest,
        user: User = Depends(get_current_user),
        db: Session = Depends(get_db),
    ) -> dict[str, Any]:
        if payload.name is not None:
            user.name = payload.name.strip()
        if payload.diet is not None:
            user.diet = payload.diet
        if payload.allergens is not None:
            user.allergens = payload.allergens
        if payload.default_city is not None:
            user.default_city = canonicalize_city(payload.default_city)
        if payload.default_budget is not None:
            user.default_budget = to_money(payload.default_budget)
        cart_service.invalidate_pending_confirmations(db, user.id)
        db.commit()
        db.refresh(user)
        return _serialize_user(db, user)

    @app.get("/api/addresses", tags=["profile"])
    def list_addresses(
        user: User = Depends(get_current_user),
        db: Session = Depends(get_db),
    ) -> list[dict[str, Any]]:
        rows = db.execute(
            select(DeliveryAddress)
            .where(DeliveryAddress.user_id == user.id)
            .order_by(DeliveryAddress.is_default.desc(), DeliveryAddress.created_at.asc())
        ).scalars().all()
        return [
            {
                "id": a.id,
                "label": a.label,
                "address_line": a.address_line,
                "city": a.city,
                "lat": a.lat,
                "lng": a.lng,
                "is_default": a.is_default,
            }
            for a in rows
        ]

    @app.post("/api/addresses", status_code=status.HTTP_201_CREATED, tags=["profile"])
    def create_address(
        payload: AddressCreateRequest,
        user: User = Depends(get_current_user),
        db: Session = Depends(get_db),
    ) -> dict[str, Any]:
        city = canonicalize_city(payload.city)
        dlat, dlng = default_coords_for_city(city)
        if payload.is_default:
            existing_defaults = db.execute(
                select(DeliveryAddress).where(
                    DeliveryAddress.user_id == user.id,
                    DeliveryAddress.is_default.is_(True),
                )
            ).scalars().all()
            for row in existing_defaults:
                row.is_default = False
        addr = DeliveryAddress(
            id=new_id("addr"),
            user_id=user.id,
            label=payload.label.strip(),
            address_line=payload.address_line.strip(),
            city=city,
            lat=dlat if payload.lat is None else payload.lat,
            lng=dlng if payload.lng is None else payload.lng,
            is_default=payload.is_default,
        )
        db.add(addr)
        db.commit()
        return {
            "id": addr.id,
            "label": addr.label,
            "address_line": addr.address_line,
            "city": addr.city,
            "lat": addr.lat,
            "lng": addr.lng,
            "is_default": addr.is_default,
        }

    # ------------------------------------------------------------------
    # Commerce API — Catalog
    # ------------------------------------------------------------------
    @app.get("/api/restaurants", tags=["catalog"])
    def list_restaurants(
        query: str | None = None,
        city: str | None = None,
        cuisine: str | None = None,
        diet: str | None = None,
        veg_only: bool = False,
        min_rating: float | None = Query(default=None, ge=0, le=5),
        max_price: Decimal | None = Query(default=None, ge=0),
        max_eta_minutes: int | None = Query(default=None, gt=0),
        min_spice_level: int | None = Query(default=None, ge=0, le=5),
        max_spice_level: int | None = Query(default=None, ge=0, le=5),
        allergen_exclude: list[str] = Query(default=[]),
        open_only: bool = False,
        limit: int = Query(default=20, ge=1, le=50),
        user: User = Depends(get_current_user),
        db: Session = Depends(get_db),
    ) -> dict[str, Any]:
        return catalog_service.search_restaurants(
            db,
            user=user,
            query=query,
            city=city,
            cuisine=cuisine,
            diet=diet,
            veg_only=veg_only,
            min_rating=min_rating,
            max_price=max_price,
            max_eta_minutes=max_eta_minutes,
            min_spice_level=min_spice_level,
            max_spice_level=max_spice_level,
            exclude_allergens=allergen_exclude or None,
            open_only=open_only,
            limit=limit,
        )

    @app.get("/api/restaurants/{restaurant_id}/menu", tags=["catalog"])
    def get_restaurant_menu(
        restaurant_id: str,
        query: str | None = None,
        diet: str | None = None,
        veg_only: bool = False,
        jain_only: bool = False,
        max_price: Decimal | None = Query(default=None, ge=0),
        min_spice_level: int | None = Query(default=None, ge=0, le=5),
        max_spice_level: int | None = Query(default=None, ge=0, le=5),
        allergen_exclude: list[str] = Query(default=[]),
        max_eta_minutes: int | None = Query(default=None, gt=0),
        available_only: bool = True,
        respect_user_restrictions: bool = True,
        user: User = Depends(get_current_user),
        db: Session = Depends(get_db),
    ) -> dict[str, Any]:
        return catalog_service.get_menu(
            db,
            restaurant_id=restaurant_id,
            user=user,
            query=query,
            diet=diet,
            veg_only=veg_only,
            jain_only=jain_only,
            max_price=max_price,
            min_spice_level=min_spice_level,
            max_spice_level=max_spice_level,
            exclude_allergens=allergen_exclude or None,
            max_eta_minutes=max_eta_minutes,
            available_only=available_only,
            respect_user_restrictions=respect_user_restrictions,
        )

    # ------------------------------------------------------------------
    # Commerce API — Cart
    # ------------------------------------------------------------------
    @app.get("/api/cart", tags=["cart"])
    def get_cart(
        user: User = Depends(get_current_user),
        db: Session = Depends(get_db),
    ) -> dict[str, Any]:
        return cart_service.view_cart(db, user)

    @app.post("/api/cart/items", tags=["cart"])
    def add_cart_item(
        payload: AddToCartRequest,
        user: User = Depends(get_current_user),
        db: Session = Depends(get_db),
    ) -> dict[str, Any]:
        return cart_service.add_to_cart(
            db,
            user,
            dish_id=payload.dish_id,
            quantity=payload.quantity,
            replace_cart=payload.replace_cart,
        )

    @app.patch("/api/cart/items/{dish_id}", tags=["cart"])
    def update_cart_item(
        dish_id: str,
        payload: UpdateCartItemRequest,
        user: User = Depends(get_current_user),
        db: Session = Depends(get_db),
    ) -> dict[str, Any]:
        return cart_service.update_cart_item(
            db, user, dish_id=dish_id, quantity=payload.quantity
        )

    @app.delete("/api/cart/items/{dish_id}", tags=["cart"])
    def remove_cart_item(
        dish_id: str,
        user: User = Depends(get_current_user),
        db: Session = Depends(get_db),
    ) -> dict[str, Any]:
        return cart_service.update_cart_item(db, user, dish_id=dish_id, quantity=0)

    @app.delete("/api/cart", tags=["cart"])
    def clear_user_cart(
        user: User = Depends(get_current_user),
        db: Session = Depends(get_db),
    ) -> dict[str, Any]:
        return cart_service.clear_cart(db, user)

    # ------------------------------------------------------------------
    # Commerce API — Orders & Simulator
    # ------------------------------------------------------------------
    @app.post("/api/orders/preview", tags=["orders"])
    def preview_user_order(
        payload: PreviewOrderRequest,
        user: User = Depends(get_current_user),
        db: Session = Depends(get_db),
    ) -> dict[str, Any]:
        return order_service.preview_order(db, user, address_id=payload.address_id)

    @app.post("/api/orders", status_code=status.HTTP_201_CREATED, tags=["orders"])
    def place_user_order(
        payload: PlaceOrderRequest,
        user: User = Depends(get_current_user),
        db: Session = Depends(get_db),
    ) -> dict[str, Any]:
        return order_service.place_order(
            db,
            user,
            confirmation_id=payload.confirmation_id,
            confirm_high_value=payload.confirm_high_value,
        )

    @app.get("/api/orders", tags=["orders"])
    def get_user_orders(
        user: User = Depends(get_current_user),
        db: Session = Depends(get_db),
    ) -> list[dict[str, Any]]:
        return order_service.list_orders(db, user)

    @app.get("/api/orders/{order_id}", tags=["orders"])
    def get_user_order(
        order_id: str,
        user: User = Depends(get_current_user),
        db: Session = Depends(get_db),
    ) -> dict[str, Any]:
        return order_service.track_order(db, user, order_id=order_id)

    @app.post("/api/orders/{order_id}/advance", tags=["orders"])
    def advance_user_order(
        order_id: str,
        user: User = Depends(get_current_user),
        db: Session = Depends(get_db),
    ) -> dict[str, Any]:
        return order_service.advance_order_status(db, user, order_id=order_id)

    @app.post("/api/orders/{order_id}/cancel", tags=["orders"])
    def cancel_user_order(
        order_id: str,
        payload: CancelOrderRequest,
        user: User = Depends(get_current_user),
        db: Session = Depends(get_db),
    ) -> dict[str, Any]:
        return order_service.cancel_order(db, user, order_id=order_id, reason=payload.reason)

    # ------------------------------------------------------------------
    # Genie Agent Chat (invokes the real /mcp endpoint with user Bearer token)
    # ------------------------------------------------------------------
    @app.post("/api/chat", response_model=ChatResponse, tags=["chat"])
    async def chat_with_genie(
        payload: ChatRequest,
        request: Request,
        auth: tuple[User, ApiToken] = Depends(get_current_auth),
        db: Session = Depends(get_db),
    ) -> ChatResponse:
        user, _ = auth
        raw_token = extract_bearer_token(request.headers.get("authorization")) or ""

        session: ChatSession | None = None
        if payload.session_id:
            session = db.execute(
                select(ChatSession).where(
                    ChatSession.id == payload.session_id,
                    ChatSession.user_id == user.id,
                )
            ).scalar_one_or_none()
            if session is None:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail={"code": "SESSION_NOT_FOUND", "message": "Chat session not found."},
                )
        else:
            session = ChatSession(id=new_id("chat"), user_id=user.id, state={})
            db.add(session)
            db.flush()

        db.add(
            ChatMessage(
                id=new_id("msg"),
                session_id=session.id,
                role="user",
                content=payload.message,
                tool_trace=[],
            )
        )
        db.commit()

        mcp_caller = InProcessMCPCaller(app, bearer_token=raw_token)
        usual_order = preferences_service.get_user_usual(db, user)
        agent = GenieAgent(mcp_caller, usual_order=usual_order)
        outcome = await agent.handle_message(
            user=user,
            message=payload.message,
            session_state=session.state or {},
        )

        session.state = outcome["state"]
        db.add(
            ChatMessage(
                id=new_id("msg"),
                session_id=session.id,
                role="assistant",
                content=outcome["reply"],
                tool_trace=outcome["tool_trace"],
            )
        )
        db.commit()

        return ChatResponse(
            session_id=session.id,
            reply=outcome["reply"],
            tool_trace=outcome["tool_trace"],
            cart=outcome["cart"],
            pending_confirmation=outcome["pending_confirmation"],
            active_order=outcome["active_order"],
            mode="deterministic",
        )

    # ------------------------------------------------------------------
    # G1: SSE Streaming Chat with live MCP tool-call trace
    # ------------------------------------------------------------------
    def _sse_frame(event: str, data: dict[str, Any]) -> str:
        return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"

    @app.post("/api/chat/stream", tags=["chat"])
    async def chat_stream_with_genie(
        payload: ChatRequest,
        request: Request,
        auth: tuple[User, ApiToken] = Depends(get_current_auth),
        db: Session = Depends(get_db),
    ) -> StreamingResponse:
        from app.db import get_session_factory

        user, _ = auth
        raw_token = extract_bearer_token(request.headers.get("authorization")) or ""

        if payload.session_id:
            session = db.execute(
                select(ChatSession).where(
                    ChatSession.id == payload.session_id,
                    ChatSession.user_id == user.id,
                )
            ).scalar_one_or_none()
            if session is None:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail={"code": "SESSION_NOT_FOUND", "message": "Chat session not found."},
                )
        else:
            session = ChatSession(id=new_id("chat"), user_id=user.id, state={})
            db.add(session)
            db.flush()

        session_id = session.id
        prior_state = dict(session.state or {})
        usual_order = preferences_service.get_user_usual(db, user)
        db.add(
            ChatMessage(
                id=new_id("msg"),
                session_id=session_id,
                role="user",
                content=payload.message,
                tool_trace=[],
            )
        )
        db.commit()

        async def event_generator() -> AsyncIterator[str]:
            queue: asyncio.Queue[tuple[str, dict[str, Any]] | None] = asyncio.Queue()

            async def _on_trace(entry: dict[str, Any]) -> None:
                await queue.put(("tool_call", entry))

            async def _run_agent() -> dict[str, Any]:
                try:
                    mcp_caller = InProcessMCPCaller(app, bearer_token=raw_token)
                    agent = GenieAgent(
                        mcp_caller,
                        usual_order=usual_order,
                        on_tool_trace=_on_trace,
                    )
                    return await agent.handle_message(
                        user=user,
                        message=payload.message,
                        session_state=prior_state,
                    )
                finally:
                    await queue.put(None)

            task = asyncio.create_task(_run_agent())
            while True:
                item = await queue.get()
                if item is None:
                    break
                ev_name, ev_data = item
                yield _sse_frame(ev_name, ev_data)

            outcome = await task

            reply_text = outcome["reply"]
            words = reply_text.split(" ")
            chunk_size = 3
            for i in range(0, len(words), chunk_size):
                piece = " ".join(words[i : i + chunk_size])
                if i + chunk_size < len(words):
                    piece += " "
                yield _sse_frame("token", {"delta": piece})
                await asyncio.sleep(0.015)

            with get_session_factory()() as save_db:
                sess_row = save_db.get(ChatSession, session_id)
                if sess_row is not None:
                    sess_row.state = outcome["state"]
                save_db.add(
                    ChatMessage(
                        id=new_id("msg"),
                        session_id=session_id,
                        role="assistant",
                        content=reply_text,
                        tool_trace=outcome["tool_trace"],
                    )
                )
                save_db.commit()

            yield _sse_frame(
                "done",
                {
                    "session_id": session_id,
                    "reply": reply_text,
                    "tool_trace": outcome["tool_trace"],
                    "cart": outcome["cart"],
                    "pending_confirmation": outcome["pending_confirmation"],
                    "active_order": outcome["active_order"],
                    "mode": "deterministic",
                },
            )

        return StreamingResponse(
            event_generator(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    # ------------------------------------------------------------------
    # G2: Preference Memory ("your usual") & Bonus: Time-of-day suggestions
    # ------------------------------------------------------------------
    @app.get("/api/preferences/usual", tags=["preferences"])
    def get_usual_preference(
        user: User = Depends(get_current_user),
        db: Session = Depends(get_db),
    ) -> dict[str, Any]:
        usual = preferences_service.get_user_usual(db, user)
        return {"has_usual": usual is not None, "usual": usual}

    @app.get("/api/suggestions", tags=["preferences"])
    def get_suggestions(
        user: User = Depends(get_current_user),
        db: Session = Depends(get_db),
    ) -> dict[str, Any]:
        return preferences_service.get_time_of_day_suggestions(db, user)

    # ------------------------------------------------------------------
    # G3: Live Order Tracking SSE (Bearer header auth — never query string)
    # ------------------------------------------------------------------
    @app.get("/api/orders/{order_id}/events", tags=["orders"])
    async def stream_order_events(
        order_id: str,
        request: Request,
        user: User = Depends(get_current_user),
        db: Session = Depends(get_db),
    ) -> StreamingResponse:
        from app.db import get_session_factory

        initial = order_service.track_order(db, user, order_id=order_id)

        async def order_event_gen() -> AsyncIterator[str]:
            last_status = initial["status"]
            yield _sse_frame("order_status", initial)
            if last_status in ("DELIVERED", "CANCELLED"):
                return

            for _ in range(45):  # max ~90s stream per connection
                if await request.is_disconnected():
                    return
                await asyncio.sleep(2.0)
                with get_session_factory()() as poll_db:
                    current_user = poll_db.get(User, user.id)
                    if current_user is None:
                        return
                    try:
                        updated = order_service.track_order(
                            poll_db, current_user, order_id=order_id
                        )
                    except DomainError:
                        return
                if updated["status"] != last_status:
                    last_status = updated["status"]
                    yield _sse_frame("order_status", updated)
                if last_status in ("DELIVERED", "CANCELLED"):
                    return

        return StreamingResponse(
            order_event_gen(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    # ------------------------------------------------------------------
    # Static Responsive Web Chat UI
    # ------------------------------------------------------------------
    if STATIC_DIR.is_dir():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

        @app.get("/", include_in_schema=False)
        def serve_index() -> FileResponse:
            return FileResponse(STATIC_DIR / "index.html")

        @app.head("/", include_in_schema=False)
        def head_index() -> Response:
            return Response(status_code=status.HTTP_200_OK)

    return app


app = create_app()
