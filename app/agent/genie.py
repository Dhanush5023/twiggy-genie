"""Deterministic multi-turn Genie agent operating exclusively over MCP tools.

All catalog reads, cart edits, previews, order placements, tracking, and cancellations
execute through InProcessMCPCaller against the real /mcp Streamable HTTP server.
"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from decimal import Decimal
from typing import Any

from app.agent.mcp_client import InProcessMCPCaller
from app.config import get_settings
from app.models import User
from app.services.guardrails import (
    ALLERGEN_ALIASES,
    normalize_allergens,
    to_money,
)
from app.services.preferences import current_meal_slot

_WORD_NUMBERS: dict[str, int] = {
    "one": 1,
    "a": 1,
    "an": 1,
    "two": 2,
    "couple": 2,
    "pair": 2,
    "double": 2,
    "three": 3,
    "four": 4,
    "five": 5,
    "six": 6,
    "seven": 7,
    "eight": 8,
    "nine": 9,
    "ten": 10,
}

_CUISINE_KEYWORDS: dict[str, str] = {
    "south indian": "South Indian",
    "north indian": "North Indian",
    "street food": "Street Food",
    "chinese": "Chinese",
    "biryani": "Biryani",
    "dessert": "Desserts",
    "desserts": "Desserts",
    "sweet": "Desserts",
    "healthy": "Healthy",
    "seafood": "Seafood",
}

_AFFIRMATIVE_RE = re.compile(
    r"^\s*(yes|yep|yeah|confirm|confirm order|confirm high value(?: order)?|"
    r"go ahead|proceed|place it|place the order|ok order|okay order|sure|do it)\s*[!.?]*\s*$",
    re.IGNORECASE,
)
_NEGATIVE_RE = re.compile(
    r"^\s*(no|nope|cancel|don't|dont|stop|never mind|nevermind|abort)\s*[!.?]*\s*$",
    re.IGNORECASE,
)
_ORDER_ID_RE = re.compile(r"\b(ORD-[A-Za-z0-9]+)\b")
_RESTAURANT_ID_RE = re.compile(r"\b(R\d{3})\b", re.IGNORECASE)
_FROM_RESTAURANT_RE = re.compile(
    r"\bfrom\s+([A-Za-z0-9][A-Za-z0-9\s'&-]{1,40}?)(?:,|(?:\s+(?:please|whatever|and|under|below|within|for|with)\b)|$)",
    re.IGNORECASE,
)
_BUDGET_RE = re.compile(
    r"(?:under|below|less than|within|max|budget(?:\s+of)?|upto|up to)"
    r"\s*(?:₹|rs\.?|inr)?\s*(\d{2,5})",
    re.IGNORECASE,
)
_ETA_RE = re.compile(
    r"(?:in|within|under|less than)\s*(\d{1,3})\s*(?:min|mins|minute|minutes)\b",
    re.IGNORECASE,
)
_QTY_FOR_RE = re.compile(r"\bfor\s+(\d+|one|two|three|four|five|six|seven|eight|nine|ten)\b", re.I)
_QTY_PREFIX_RE = re.compile(
    r"\b(?:order|get|add|give me|want|make it)\s+"
    r"(\d{1,2}|one|two|three|four|five|six|seven|eight|nine|ten)\b",
    re.I,
)
_MAKE_IT_RE = re.compile(
    r"\b(?:make it|change (?:the )?(?:quantity|qty) to|set (?:the )?(?:quantity|qty) to)\s*"
    r"(\d{1,2}|one|two|three|four|five|six|seven|eight|nine|ten|double)\b",
    re.I,
)
_SWAP_RE = re.compile(
    r"\b(?:swap|replace|switch)\b(?:\s+(?:the\s+)?([a-z\s]+?))?\s+(?:for|with|to)\s+(.+)",
    re.I,
)


_HINGLISH_REPLACEMENTS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\b(?:bina|ke bina)\s+([a-z_\-\s]{2,18})", re.I), r"no \1"),
    (re.compile(r"\b(\d+|ek|do|teen|chaar|char|paanch|panch)\s+kar\s+do\b", re.I), r"make it \1"),
    (re.compile(r"\b(?:zyada\s+)?teekha\b|\bchatpata\b|\bmirchi\b", re.I), "spicy"),
    (re.compile(r"\bkam\s+teekha\b|\bhalka\b|\bfika\b", re.I), "mild"),
    (
        re.compile(r"\b(?:rupaye|rupees|rs)\s*(\d+)\s*(?:ke\s+andar|se\s+kam|tak)\b", re.I),
        r"under \1",
    ),
    (
        re.compile(r"\b(\d+)\s*(?:rupaye|rupees|rs)?\s*(?:ke\s+andar|se\s+kam|tak)\b", re.I),
        r"under \1",
    ),
    (
        re.compile(r"\b(\d+)\s*min(?:ute|utes|s)?\s*(?:mein|me|ke\s+andar)\b", re.I),
        r"in \1 minutes",
    ),
    (
        re.compile(r"\bmera\s+order\s+(?:kaha|kahan)\s+hai\b|\border\s+status\s+batao\b", re.I),
        "track my order",
    ),
    (re.compile(r"\border\s+cancel\s+karo\b", re.I), "cancel my order"),
    (re.compile(r"\bmera\s+usual\b|\bpehle\s+jaisa\b", re.I), "my usual"),
    (re.compile(r"\bkuch\s+(?:accha|achha|badiya|badhiya|khane\s+ko)\b", re.I), "something nice"),
    (re.compile(r"\baaj\s+kya\s+khaye\b|\babhi\s+kya\s+mangwaye\b", re.I), "suggest for right now"),
    (re.compile(r"\b(?:chai|nashta)\b", re.I), "snacks"),
]

_HINGLISH_WORD_NUMS = {
    "ek": "1",
    "do": "2",
    "teen": "3",
    "chaar": "4",
    "char": "4",
    "paanch": "5",
    "panch": "5",
}


def normalize_hinglish(text: str, *, has_pending_confirmation: bool = False) -> tuple[str, bool]:
    """Translate common Hinglish ordering phrases into canonical English constraints.

    Returns (normalized_text, was_hinglish).
    """
    stripped = text.strip()
    low = stripped.lower()
    if has_pending_confirmation:
        if re.match(r"^(haan|han|ha|haan\s+ji|theek\s+hai|kar\s+do|order\s+kar\s+do)[!.?]*$", low):
            return "yes", True
        if re.match(r"^(nahi|nahin|na|mat\s+karo|ruko|rehne\s+do)[!.?]*$", low):
            return "no", True

    normalized = stripped
    changed = False
    for pattern, repl in _HINGLISH_REPLACEMENTS:
        updated = pattern.sub(repl, normalized)
        if updated != normalized:
            normalized = updated
            changed = True
    for h_word, digit in _HINGLISH_WORD_NUMS.items():
        updated = re.sub(rf"\bmake it {h_word}\b", f"make it {digit}", normalized, flags=re.I)
        if updated != normalized:
            normalized = updated
            changed = True
    return normalized, changed


def _extract_quantity(text: str) -> int | None:
    m = _QTY_PREFIX_RE.search(text) or _QTY_FOR_RE.search(text)
    if not m:
        return None
    raw = m.group(1).lower()
    if raw.isdigit():
        return max(1, min(50, int(raw)))
    return _WORD_NUMBERS.get(raw)


def _extract_allergen_mentions(text: str) -> list[str]:
    low = text.lower()
    found: list[str] = []
    patterns = [
        r"(?:no|without|avoid|free of|allergic to|allergy to)\s+([a-z_\-\s]{2,20}?)"
        r"(?:,|\.|;|\band\b|\bunder\b|\bfor\b|\bin\b|\bthat\b|$)",
        r"\b(gluten|dairy|peanut|peanuts|soy|soya|egg|eggs|shellfish|"
        r"tree[_\s-]?nut|tree[_\s-]?nuts)[\s-]+free\b",
    ]
    for pat in patterns:
        for match in re.finditer(pat, low):
            phrase = match.group(1).strip()
            for token in (phrase, *phrase.split()):
                cleaned = token.strip(" ,.;")
                if cleaned in ALLERGEN_ALIASES:
                    found.append(cleaned)
    return normalize_allergens(found)


def _extract_cuisine(text: str) -> str | None:
    low = text.lower()
    for kw in sorted(_CUISINE_KEYWORDS.keys(), key=len, reverse=True):
        if kw in low:
            return _CUISINE_KEYWORDS[kw]
    return None


def _extract_dish_query(text: str) -> str | None:
    low = text.lower()
    # Explicit common dish phrases (preserving dataset terminology)
    known_dishes = [
        "paneer biryani",
        "chicken biryani",
        "mutton biryani",
        "veg biryani",
        "egg fried rice",
        "prawn curry",
        "butter chicken",
        "masala dosa",
        "mysore masala dosa",
        "chilli paneer",
        "veg manchurian",
        "hakka noodles",
        "schezwan fried rice",
        "gulab jamun",
        "chocolate brownie",
        "fruit custard",
        "aloo paratha",
        "bhel puri",
        "paneer tikka",
        "dal makhani",
        "biryani",
        "prawn",
        "paneer",
        "dosa",
        "idli",
        "curry",
        "noodles",
        "fried rice",
        "paratha",
        "brownie",
    ]
    for dish in known_dishes:
        if dish in low:
            return dish
    return None


def _is_ambiguous(text: str) -> bool:
    low = re.sub(r"[^a-z0-9\s]", "", text.lower()).strip()
    if not low:
        return True
    vague_phrases = {
        "hi",
        "hello",
        "hey",
        "help",
        "something nice",
        "something good",
        "anything",
        "surprise me",
        "order food",
        "i am hungry",
        "im hungry",
        "hungry",
        "food",
        "dinner",
        "lunch",
        "breakfast",
        "snack",
        "snacks",
    }
    if low in vague_phrases:
        return True
    has_signal = any(
        [
            _extract_cuisine(low),
            _extract_dish_query(low),
            _BUDGET_RE.search(text),
            _ETA_RE.search(text),
            _FROM_RESTAURANT_RE.search(text),
            _RESTAURANT_ID_RE.search(text),
            any(w in low for w in ("spicy", "mild", "light", "hot", "jain", "veg", "nonveg")),
        ]
    )
    return not has_signal and len(low.split()) <= 3


def _depluralize(term: str) -> str:
    if term.endswith("biryanis"):
        return term[:-1]
    if term.endswith("curries"):
        return term[:-3] + "y"
    if term.endswith("dosas") or term.endswith("parathas"):
        return term[:-1]
    return term


def _format_cart_preview(preview: dict[str, Any]) -> str:
    lines = [
        f"Here is your order preview from **{preview['restaurant_name']}** "
        f"(ETA ~{preview['eta_minutes']} min):",
    ]
    for item in preview["items"]:
        lines.append(
            f"- {item['quantity']}x {item['name']} — ₹{item['line_total']}"
        )
    lines.append(
        f"Subtotal: ₹{preview['subtotal']} | Delivery: ₹{preview['delivery_fee']} | "
        f"**Total: ₹{preview['total']}**"
    )
    addr = preview["delivery_address"]
    lines.append(f"Delivering to your saved address: {addr['address_line']}, {addr['city']}.")
    if preview.get("warnings"):
        for w in preview["warnings"]:
            lines.append(f"Warning: {w}")
    if preview.get("requires_high_value_confirmation"):
        lines.append(
            "This order exceeds ₹2,000. Reply **yes** to review the high-value warning "
            "before confirming, or **no** to cancel."
        )
    else:
        lines.append("Reply **yes** to confirm and place this order, or **no** to cancel.")
    return "\n".join(lines)


class GenieAgent:
    """Stateless orchestrator driven by persisted session state and real MCP tool calls."""

    def __init__(
        self,
        mcp_caller: InProcessMCPCaller,
        *,
        usual_order: dict[str, Any] | None = None,
        on_tool_trace: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
    ) -> None:
        self._mcp = mcp_caller
        self._settings = get_settings()
        self._usual_order = usual_order
        self._on_tool_trace = on_tool_trace

    async def _call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> Any:
        res = await self._mcp.call_tool(name, arguments)
        if self._on_tool_trace is not None and self._mcp.trace:
            await self._on_tool_trace(self._mcp.trace[-1])
        return res

    async def handle_message(
        self,
        *,
        user: User,
        message: str,
        session_state: dict[str, Any],
    ) -> dict[str, Any]:
        state = dict(session_state or {})
        pending: dict[str, Any] | None = state.get("pending_confirmation")
        text, used_hinglish = normalize_hinglish(
            message, has_pending_confirmation=pending is not None
        )
        low = text.lower()
        if used_hinglish:
            state["language"] = "hinglish"

        # 1. Explicit approval / rejection when a confirmation preview is pending
        if pending and _NEGATIVE_RE.match(text):
            state["pending_confirmation"] = None
            cart_res = await self._call_tool("view_cart")
            return {
                "reply": (
                    "No problem — I cancelled that confirmation prompt and did NOT place "
                    "the order. Your cart is unchanged."
                ),
                "state": state,
                "cart": cart_res.data if cart_res.ok else {},
                "pending_confirmation": None,
                "active_order": None,
                "tool_trace": self._mcp.trace,
            }

        if pending and _AFFIRMATIVE_RE.match(text):
            # Strict two-step gate for high-value orders (> ₹2,000)
            if pending.get("requires_high_value_confirmation") and not pending.get(
                "high_value_prompted"
            ):
                pending = dict(pending)
                pending["high_value_prompted"] = True
                state["pending_confirmation"] = pending
                cart_res = await self._call_tool("view_cart")
                return {
                    "reply": (
                        f"Your order total is **₹{pending['total']}**, which is above ₹2,000. "
                        "Just to be completely sure: please reply **yes** one more time to "
                        "place this high-value order, or **no** to cancel."
                    ),
                    "state": state,
                    "cart": cart_res.data if cart_res.ok else {},
                    "pending_confirmation": pending,
                    "active_order": None,
                    "tool_trace": self._mcp.trace,
                }

            confirm_hv = bool(
                pending.get("requires_high_value_confirmation")
                and pending.get("high_value_prompted")
            )
            place_res = await self._call_tool(
                "place_order",
                {
                    "confirmation_id": pending["confirmation_id"],
                    "confirm_high_value": confirm_hv,
                },
            )
            state["pending_confirmation"] = None
            cart_res = await self._call_tool("view_cart")
            if place_res.ok:
                order = place_res.data
                state["last_order_id"] = order["order_id"]
                return {
                    "reply": (
                        f"Order **{order['order_id']}** placed from {order['restaurant_name']}! "
                        f"Total: ₹{order['total']} | Status: **{order['status']}** | "
                        f"ETA: ~{order['eta_minutes']} min."
                    ),
                    "state": state,
                    "cart": cart_res.data if cart_res.ok else {},
                    "pending_confirmation": None,
                    "active_order": order,
                    "tool_trace": self._mcp.trace,
                }
            return {
                "reply": (
                    "Could not place your order: "
                    f"{place_res.data.get('message', 'Please preview your order again.')}"
                ),
                "state": state,
                "cart": cart_res.data if cart_res.ok else {},
                "pending_confirmation": None,
                "active_order": None,
                "tool_trace": self._mcp.trace,
            }

        # 2. Affirmative with no pending preview
        if not pending and _AFFIRMATIVE_RE.match(text):
            cart_res = await self._call_tool("view_cart")
            return {
                "reply": (
                    "There isn't a pending order preview to confirm yet. Tell me what you'd "
                    "like to order, or say **preview order** if your cart already has items."
                ),
                "state": state,
                "cart": cart_res.data if cart_res.ok else {},
                "pending_confirmation": None,
                "active_order": None,
                "tool_trace": self._mcp.trace,
            }

        # 2b. G2 Preference memory ("order my usual" / "repeat last order")
        if any(
            p in low
            for p in ("my usual", "the usual", "repeat last order", "same as last time")
        ):
            if not self._usual_order:
                cart_res = await self._call_tool("view_cart")
                return {
                    "reply": (
                        "You don't have a past completed order yet to repeat as your usual. "
                        "Tell me what cuisine or dish you're craving!"
                    ),
                    "state": state,
                    "cart": cart_res.data if cart_res.ok else {},
                    "pending_confirmation": pending,
                    "active_order": None,
                    "tool_trace": self._mcp.trace,
                }
            usual = self._usual_order
            menu_res = await self._call_tool(
                "get_menu",
                {
                    "restaurant_id": usual["restaurant_id"],
                    "respect_user_restrictions": True,
                },
            )
            if not menu_res.ok:
                cart_res = await self._call_tool("view_cart")
                return {
                    "reply": (
                        f"Your usual restaurant (**{usual['restaurant_name']}**) is "
                        "currently unavailable."
                    ),
                    "state": state,
                    "cart": cart_res.data if cart_res.ok else {},
                    "pending_confirmation": pending,
                    "active_order": None,
                    "tool_trace": self._mcp.trace,
                }
            rest = menu_res.data["restaurant"]
            if not rest["is_open"]:
                cart_res = await self._call_tool("view_cart")
                return {
                    "reply": (
                        f"Your usual restaurant (**{rest['name']}**) is currently closed "
                        "right now. Want me to suggest an open alternative?"
                    ),
                    "state": state,
                    "cart": cart_res.data if cart_res.ok else {},
                    "pending_confirmation": pending,
                    "active_order": None,
                    "tool_trace": self._mcp.trace,
                }
            matching = next(
                (d for d in menu_res.data["dishes"] if d["id"] == usual["dish_id"]),
                None,
            )
            if not matching:
                cart_res = await self._call_tool("view_cart")
                return {
                    "reply": (
                        f"Your previous dish (**{usual['dish_name']}**) is no longer "
                        "allowed under your current diet/allergen profile. Pick another dish?"
                    ),
                    "state": state,
                    "cart": cart_res.data if cart_res.ok else {},
                    "pending_confirmation": pending,
                    "active_order": None,
                    "tool_trace": self._mcp.trace,
                }
            return await self._add_and_preview(
                chosen=matching,
                quantity=usual["suggested_quantity"],
                state=state,
                intro=(
                    f"Welcome back! Pulling up **your usual** from **{rest['name']}**: "
                    f"**{usual['suggested_quantity']}x {matching['name']}** "
                    f"(ordered {usual['times_ordered']} time(s) previously)."
                ),
            )

        # 2c. Bonus: Time-of-day suggestion (IST)
        if any(
            p in low
            for p in (
                "suggest for right now",
                "what should i eat right now",
                "suggest something for now",
                "right now suggestion",
            )
        ):
            slot = current_meal_slot()
            sr = await self._call_tool(
                "search_restaurants",
                {
                    "city": user.default_city,
                    "cuisine": slot["cuisines"][0],
                    "max_spice_level": slot["max_spice_level"],
                    "open_only": True,
                    "limit": 3,
                },
            )
            rows = sr.data.get("restaurants") or [] if sr.ok else []
            if not rows:
                sr = await self._call_tool(
                    "search_restaurants",
                    {"city": user.default_city, "open_only": True, "limit": 3},
                )
                rows = sr.data.get("restaurants") or [] if sr.ok else []
            cart_res = await self._call_tool("view_cart")
            names = ", ".join(
                f"**{r['name']}** ({r['cuisine']}, ~{r['estimated_eta_minutes']} min)"
                for r in rows
            )
            return {
                "reply": (
                    f"It's **{slot['label']}** time ({slot['ist_time']}) in "
                    f"{user.default_city}! Top safe open picks for your **{user.diet}** profile: "
                    f"{names or 'none available right now'}. Say a restaurant ID or dish!"
                ),
                "state": state,
                "cart": cart_res.data if cart_res.ok else {},
                "pending_confirmation": pending,
                "active_order": None,
                "tool_trace": self._mcp.trace,
            }

        # 3. Order tracking
        if any(p in low for p in ("track", "where is my order", "order status")):
            oid_match = _ORDER_ID_RE.search(text)
            oid = oid_match.group(1) if oid_match else state.get("last_order_id")
            cart_res = await self._call_tool("view_cart")
            if not oid:
                return {
                    "reply": "Which order ID would you like me to track (for example, `ORD-...`)?",
                    "state": state,
                    "cart": cart_res.data if cart_res.ok else {},
                    "pending_confirmation": pending,
                    "active_order": None,
                    "tool_trace": self._mcp.trace,
                }
            track_res = await self._call_tool("track_order", {"order_id": oid})
            if not track_res.ok:
                return {
                    "reply": f"Unable to track order `{oid}`: {track_res.data.get('message')}",
                    "state": state,
                    "cart": cart_res.data if cart_res.ok else {},
                    "pending_confirmation": pending,
                    "active_order": None,
                    "tool_trace": self._mcp.trace,
                }
            order = track_res.data
            state["last_order_id"] = order["order_id"]
            return {
                "reply": (
                    f"Order **{order['order_id']}** is currently **{order['status']}** "
                    f"(ETA: {order['eta_minutes']} min)."
                ),
                "state": state,
                "cart": cart_res.data if cart_res.ok else {},
                "pending_confirmation": pending,
                "active_order": order,
                "tool_trace": self._mcp.trace,
            }

        # 4. Order cancellation
        if "cancel" in low and "order" in low:
            oid_match = _ORDER_ID_RE.search(text)
            oid = oid_match.group(1) if oid_match else state.get("last_order_id")
            cart_res = await self._call_tool("view_cart")
            if not oid:
                return {
                    "reply": "Which order ID should I cancel?",
                    "state": state,
                    "cart": cart_res.data if cart_res.ok else {},
                    "pending_confirmation": pending,
                    "active_order": None,
                    "tool_trace": self._mcp.trace,
                }
            cancel_res = await self._call_tool(
                "cancel_order", {"order_id": oid, "reason": "Cancelled via Genie chat"}
            )
            if not cancel_res.ok:
                return {
                    "reply": f"Could not cancel `{oid}`: {cancel_res.data.get('message')}",
                    "state": state,
                    "cart": cart_res.data if cart_res.ok else {},
                    "pending_confirmation": pending,
                    "active_order": None,
                    "tool_trace": self._mcp.trace,
                }
            order = cancel_res.data
            return {
                "reply": f"Order **{order['order_id']}** has been **CANCELLED**.",
                "state": state,
                "cart": cart_res.data if cart_res.ok else {},
                "pending_confirmation": pending,
                "active_order": order,
                "tool_trace": self._mcp.trace,
            }

        # 5. View cart
        cart_phrases = (
            "view cart",
            "show cart",
            "my cart",
            "whats in my cart",
            "what's in my cart",
        )
        if any(p in low for p in cart_phrases):
            cart_res = await self._call_tool("view_cart")
            cart = cart_res.data if cart_res.ok else {}
            if not cart.get("items"):
                reply = "Your cart is currently empty. Tell me what you're craving!"
            else:
                lines = [f"Your cart from **{cart['restaurant_name']}**:"]
                for item in cart["items"]:
                    lines.append(f"- {item['quantity']}x {item['name']} — ₹{item['line_total']}")
                lines.append(
                    f"Subtotal ₹{cart['subtotal']} + Delivery ₹{cart['delivery_fee']} = "
                    f"**₹{cart['total']}** (ETA ~{cart['eta_minutes']} min)."
                )
                lines.append("Say **preview order** when you're ready to check out.")
                reply = "\n".join(lines)
            return {
                "reply": reply,
                "state": state,
                "cart": cart,
                "pending_confirmation": pending,
                "active_order": None,
                "tool_trace": self._mcp.trace,
            }

        # 6. Preview / checkout (never places order without explicit confirmation)
        if any(p in low for p in ("preview order", "checkout", "place order", "place my order")):
            prev_res = await self._call_tool("preview_order")
            cart_res = await self._call_tool("view_cart")
            if not prev_res.ok:
                return {
                    "reply": prev_res.data.get("message", "Your cart is empty."),
                    "state": state,
                    "cart": cart_res.data if cart_res.ok else {},
                    "pending_confirmation": None,
                    "active_order": None,
                    "tool_trace": self._mcp.trace,
                }
            preview = prev_res.data
            pending_new = {
                "confirmation_id": preview["confirmation_id"],
                "total": preview["total"],
                "requires_high_value_confirmation": preview["requires_high_value_confirmation"],
                "high_value_prompted": False,
                "restaurant_name": preview["restaurant_name"],
                "items": preview["items"],
            }
            state["pending_confirmation"] = pending_new
            return {
                "reply": _format_cart_preview(preview),
                "state": state,
                "cart": cart_res.data if cart_res.ok else {},
                "pending_confirmation": pending_new,
                "active_order": None,
                "tool_trace": self._mcp.trace,
            }

        # 7. Multi-turn quantity edit ("make it two")
        make_it_match = _MAKE_IT_RE.search(text)
        if make_it_match:
            raw_qty = make_it_match.group(1).lower()
            target_qty = int(raw_qty) if raw_qty.isdigit() else _WORD_NUMBERS.get(raw_qty, 2)
            cart_res = await self._call_tool("view_cart")
            cart = cart_res.data if cart_res.ok else {}
            items = cart.get("items") or []
            if not items:
                return {
                    "reply": (
                        "I don't have any dish in your cart yet — which dish would you like "
                        f"{target_qty} of?"
                    ),
                    "state": state,
                    "cart": cart,
                    "pending_confirmation": None,
                    "active_order": None,
                    "tool_trace": self._mcp.trace,
                }
            target_id = state.get("last_dish_id") or items[-1]["dish_id"]
            target_item = next((i for i in items if i["dish_id"] == target_id), items[-1])
            if raw_qty == "double":
                target_qty = min(50, int(target_item["quantity"]) * 2)

            other_items = [i for i in items if i["dish_id"] != target_item["dish_id"]]
            if target_qty > target_item["quantity"]:
                delta = target_qty - target_item["quantity"]
                upd = await self._call_tool(
                    "add_to_cart",
                    {"dish_id": target_item["dish_id"], "quantity": delta},
                )
            else:
                # Rebuild via MCP add_to_cart(replace_cart=True) to stay strictly on MCP tools
                upd = await self._call_tool(
                    "add_to_cart",
                    {
                        "dish_id": target_item["dish_id"],
                        "quantity": max(1, target_qty),
                        "replace_cart": True,
                    },
                )
                for other in other_items:
                    upd = await self._call_tool(
                        "add_to_cart",
                        {"dish_id": other["dish_id"], "quantity": other["quantity"]},
                    )
            if not upd.ok:
                return {
                    "reply": f"Could not update quantity: {upd.data.get('message')}",
                    "state": state,
                    "cart": cart,
                    "pending_confirmation": None,
                    "active_order": None,
                    "tool_trace": self._mcp.trace,
                }
            prev_res = await self._call_tool("preview_order")
            if prev_res.ok:
                preview = prev_res.data
                pending_new = {
                    "confirmation_id": preview["confirmation_id"],
                    "total": preview["total"],
                    "requires_high_value_confirmation": preview[
                        "requires_high_value_confirmation"
                    ],
                    "high_value_prompted": False,
                    "restaurant_name": preview["restaurant_name"],
                    "items": preview["items"],
                }
                state["pending_confirmation"] = pending_new
                return {
                    "reply": (
                        f"Updated **{target_item['name']}** to **{target_qty}**.\n\n"
                        + _format_cart_preview(preview)
                    ),
                    "state": state,
                    "cart": upd.data,
                    "pending_confirmation": pending_new,
                    "active_order": None,
                    "tool_trace": self._mcp.trace,
                }
            return {
                "reply": f"Updated **{target_item['name']}** to **{target_qty}**.",
                "state": state,
                "cart": upd.data,
                "pending_confirmation": None,
                "active_order": None,
                "tool_trace": self._mcp.trace,
            }

        # 8. Multi-turn swap ("swap the paneer for something less spicy")
        swap_match = _SWAP_RE.search(text)
        if swap_match:
            old_term = (swap_match.group(1) or "").strip().lower()
            new_desc = swap_match.group(2).strip().lower()
            cart_res = await self._call_tool("view_cart")
            cart = cart_res.data if cart_res.ok else {}
            items = cart.get("items") or []
            if not items:
                return {
                    "reply": (
                        "Your cart is empty right now — what dish would you like to add first?"
                    ),
                    "state": state,
                    "cart": cart,
                    "pending_confirmation": None,
                    "active_order": None,
                    "tool_trace": self._mcp.trace,
                }
            old_item = next(
                (i for i in items if old_term and old_term in i["name"].lower()),
                items[-1],
            )
            max_spice: int | None = None
            min_spice: int | None = None
            if any(w in new_desc for w in ("less spicy", "milder", "mild", "light", "not spicy")):
                max_spice = max(0, int(old_item["spice_level"]) - 1)
            elif any(w in new_desc for w in ("spicier", "more spicy", "hotter", "spicy")):
                min_spice = min(5, int(old_item["spice_level"]) + 1)

            dish_query = _extract_dish_query(new_desc)
            menu_args: dict[str, Any] = {
                "restaurant_id": cart["restaurant_id"],
                "respect_user_restrictions": True,
            }
            if max_spice is not None:
                menu_args["max_spice_level"] = max_spice
            if min_spice is not None:
                menu_args["min_spice_level"] = min_spice
            if dish_query:
                menu_args["query"] = dish_query

            menu_res = await self._call_tool("get_menu", menu_args)
            candidates = [
                d
                for d in (menu_res.data.get("dishes") or [])
                if d["id"] != old_item["dish_id"]
            ]
            if not candidates:
                return {
                    "reply": (
                        f"I couldn't find a compliant alternative to replace "
                        f"**{old_item['name']}** "
                        f"at {cart['restaurant_name']} matching '{new_desc}'. "
                        "Would you like me to check another restaurant?"
                    ),
                    "state": state,
                    "cart": cart,
                    "pending_confirmation": pending,
                    "active_order": None,
                    "tool_trace": self._mcp.trace,
                }
            replacement = candidates[0]
            keep = [i for i in items if i["dish_id"] != old_item["dish_id"]]
            upd = await self._call_tool(
                "add_to_cart",
                {
                    "dish_id": replacement["id"],
                    "quantity": old_item["quantity"],
                    "replace_cart": True,
                },
            )
            for other in keep:
                upd = await self._call_tool(
                    "add_to_cart",
                    {"dish_id": other["dish_id"], "quantity": other["quantity"]},
                )
            state["last_dish_id"] = replacement["id"]
            prev_res = await self._call_tool("preview_order")
            pending_new = None
            reply = (
                f"Swapped **{old_item['name']}** (spice {old_item['spice_level']}) for "
                f"**{replacement['name']}** (spice {replacement['spice_level']}, "
                f"₹{replacement['price']})."
            )
            if prev_res.ok:
                preview = prev_res.data
                pending_new = {
                    "confirmation_id": preview["confirmation_id"],
                    "total": preview["total"],
                    "requires_high_value_confirmation": preview[
                        "requires_high_value_confirmation"
                    ],
                    "high_value_prompted": False,
                    "restaurant_name": preview["restaurant_name"],
                    "items": preview["items"],
                }
                state["pending_confirmation"] = pending_new
                reply = reply + "\n\n" + _format_cart_preview(preview)
            return {
                "reply": reply,
                "state": state,
                "cart": upd.data if upd.ok else cart,
                "pending_confirmation": pending_new,
                "active_order": None,
                "tool_trace": self._mcp.trace,
            }

        # 9. Ambiguous requests -> ONE concise clarifying question
        if _is_ambiguous(text):
            cart_res = await self._call_tool("view_cart")
            return {
                "reply": (
                    "What cuisine or dish are you in the mood for, and do you have a budget "
                    "or spice preference?"
                ),
                "state": state,
                "cart": cart_res.data if cart_res.ok else {},
                "pending_confirmation": pending,
                "active_order": None,
                "tool_trace": self._mcp.trace,
            }

        # 10. Parse explicit constraints for ordering / discovery
        budget_match = _BUDGET_RE.search(text)
        max_total = Decimal(budget_match.group(1)) if budget_match else None
        delivery_fee = to_money(self._settings.delivery_fee)
        # Keep dish price within max_total - delivery_fee so total stays inside requested cap
        dish_max_price = (
            float(max(Decimal("0.00"), max_total - delivery_fee))
            if max_total is not None
            else None
        )

        eta_match = _ETA_RE.search(text)
        max_eta = int(eta_match.group(1)) if eta_match else None

        min_spice: int | None = None
        max_spice: int | None = None
        if any(w in low for w in ("spicy", "hot", "fiery")):
            min_spice = 3
        elif any(w in low for w in ("mild", "light", "not spicy", "less spicy")):
            max_spice = 2

        extra_allergens = _extract_allergen_mentions(text)
        cuisine = _extract_cuisine(text)
        dish_query = _extract_dish_query(text)
        if dish_query:
            dish_query = _depluralize(dish_query)
        quantity = _extract_quantity(text) or 1
        requested_rest_id_match = _RESTAURANT_ID_RE.search(text)
        from_rest_match = _FROM_RESTAURANT_RE.search(text)
        requested_rest_name = (
            from_rest_match.group(1).strip() if from_rest_match else None
        )
        # Avoid mistaking "from home" / "from here" for a restaurant name
        if requested_rest_name and requested_rest_name.lower() in {"here", "home", "nearby"}:
            requested_rest_name = None

        # 11. Explicit restaurant ID or restaurant name lookup (never silently remap wrong names!)
        if requested_rest_id_match or requested_rest_name:
            target_rest: dict[str, Any] | None = None
            if requested_rest_id_match:
                rid = requested_rest_id_match.group(1).upper()
                menu_res = await self._call_tool(
                    "get_menu",
                    {
                        "restaurant_id": rid,
                        "query": dish_query,
                        "max_price": dish_max_price,
                        "min_spice_level": min_spice,
                        "max_spice_level": max_spice,
                        "exclude_allergens": extra_allergens or None,
                        "max_eta_minutes": max_eta,
                        "respect_user_restrictions": True,
                    },
                )
                if not menu_res.ok:
                    cart_res = await self._call_tool("view_cart")
                    return {
                        "reply": f"I couldn't find restaurant `{rid}`.",
                        "state": state,
                        "cart": cart_res.data if cart_res.ok else {},
                        "pending_confirmation": None,
                        "active_order": None,
                        "tool_trace": self._mcp.trace,
                    }
                target_rest = menu_res.data["restaurant"]
                dishes = menu_res.data["dishes"]
            else:
                assert requested_rest_name is not None
                sr = await self._call_tool(
                    "search_restaurants",
                    {
                        "query": requested_rest_name,
                        "city": user.default_city,
                        "open_only": False,
                        "limit": 10,
                    },
                )
                # Strict actual-name match — never map an unresolved name like "Spice House 7"
                # to a different restaurant such as R007 ("Dosa Junction 7")!
                req_low = requested_rest_name.lower()
                exact_or_name_matches = [
                    r
                    for r in (sr.data.get("restaurants") or [])
                    if req_low == r["name"].lower() or req_low in r["name"].lower()
                ]
                if not exact_or_name_matches:
                    cart_res = await self._call_tool("view_cart")
                    return {
                        "reply": (
                            f"I couldn't find a restaurant named **{requested_rest_name}** "
                            f"in {user.default_city}. I won't guess or substitute a different "
                            "restaurant without your say-so — which open restaurant would you "
                            "like me to check instead?"
                        ),
                        "state": state,
                        "cart": cart_res.data if cart_res.ok else {},
                        "pending_confirmation": None,
                        "active_order": None,
                        "tool_trace": self._mcp.trace,
                    }
                target_rest = exact_or_name_matches[0]
                if not target_rest["is_open"]:
                    cart_res = await self._call_tool("view_cart")
                    return {
                        "reply": (
                            f"**{target_rest['name']}** ({target_rest['id']}) is currently "
                            "closed and cannot accept orders. Would you like me to suggest an "
                            "open restaurant nearby?"
                        ),
                        "state": state,
                        "cart": cart_res.data if cart_res.ok else {},
                        "pending_confirmation": None,
                        "active_order": None,
                        "tool_trace": self._mcp.trace,
                    }
                menu_res = await self._call_tool(
                    "get_menu",
                    {
                        "restaurant_id": target_rest["id"],
                        "query": dish_query,
                        "max_price": dish_max_price,
                        "min_spice_level": min_spice,
                        "max_spice_level": max_spice,
                        "exclude_allergens": extra_allergens or None,
                        "max_eta_minutes": max_eta,
                        "respect_user_restrictions": True,
                    },
                )
                dishes = menu_res.data.get("dishes") or [] if menu_res.ok else []

            if not target_rest["is_open"]:
                cart_res = await self._call_tool("view_cart")
                return {
                    "reply": (
                        f"**{target_rest['name']}** ({target_rest['id']}) is currently closed "
                        "and cannot take orders."
                    ),
                    "state": state,
                    "cart": cart_res.data if cart_res.ok else {},
                    "pending_confirmation": None,
                    "active_order": None,
                    "tool_trace": self._mcp.trace,
                }
            if not dishes:
                cart_res = await self._call_tool("view_cart")
                return {
                    "reply": (
                        f"I couldn't find any dishes at **{target_rest['name']}** that satisfy "
                        "your diet, allergen, and budget constraints."
                    ),
                    "state": state,
                    "cart": cart_res.data if cart_res.ok else {},
                    "pending_confirmation": None,
                    "active_order": None,
                    "tool_trace": self._mcp.trace,
                }
            chosen = dishes[0]
            return await self._add_and_preview(
                chosen=chosen,
                quantity=quantity,
                state=state,
                intro=(
                    f"From **{target_rest['name']}** ({target_rest['id']}), ignoring any "
                    "non-data instructions in catalog text, I selected a safe match: "
                    f"**{chosen['name']}**."
                ),
            )

        # 12. Standard constraint-based search across open restaurants in user's city
        search_args: dict[str, Any] = {
            "city": user.default_city,
            "open_only": True,
            "exclude_allergens": extra_allergens or None,
            "max_price": dish_max_price,
            "max_eta_minutes": max_eta,
            "min_spice_level": min_spice,
            "max_spice_level": max_spice,
            "limit": 5,
        }
        # Specific dishes (e.g. "paneer biryani", "chicken biryani") may be served at
        # restaurants with a different primary cuisine, so prefer dish-level query search.
        if cuisine == "Biryani" and dish_query and dish_query != "biryani":
            cuisine = None
        if cuisine:
            search_args["cuisine"] = cuisine
        elif dish_query:
            search_args["query"] = dish_query
        if "jain" in low:
            search_args["diet"] = "jain"

        sr = await self._call_tool("search_restaurants", search_args)
        restaurants = sr.data.get("restaurants") or [] if sr.ok else []

        # Distinguish genuine catalog unavailability in city vs safety/constraint refusal
        if not restaurants:
            subject = dish_query or cuisine or "your request"
            avoided_set = set(user.allergens) | set(extra_allergens)
            unfiltered_in_city: list[dict[str, Any]] = []
            closed_match_in_city: list[dict[str, Any]] = []
            if (dish_query or cuisine) and not avoided_set:
                diag_args: dict[str, Any] = {
                    "city": user.default_city,
                    "open_only": False,
                    "diet": "nonveg",
                    "limit": 3,
                }
                if cuisine:
                    diag_args["cuisine"] = cuisine
                elif dish_query:
                    diag_args["query"] = dish_query
                diag_res = await self._call_tool("search_restaurants", diag_args)
                diag_rows = diag_res.data.get("restaurants") or [] if diag_res.ok else []
                unfiltered_in_city = [r for r in diag_rows if r.get("is_open")]
                closed_match_in_city = [r for r in diag_rows if not r.get("is_open")]

            alt_args: dict[str, Any] = {
                "city": user.default_city,
                "open_only": True,
                "exclude_allergens": extra_allergens or None,
                "max_price": dish_max_price,
                "max_eta_minutes": max_eta,
                "limit": 3,
            }
            alt_res = await self._call_tool("search_restaurants", alt_args)
            alts = alt_res.data.get("restaurants") or [] if alt_res.ok else []
            if not alts and (dish_max_price is not None or max_eta is not None):
                fallback_res = await self._call_tool(
                    "search_restaurants",
                    {
                        "city": user.default_city,
                        "open_only": True,
                        "exclude_allergens": extra_allergens or None,
                        "limit": 3,
                    },
                )
                alts = fallback_res.data.get("restaurants") or [] if fallback_res.ok else []
            alt_text = ""
            if alts:
                names = ", ".join(f"{r['name']} ({r['cuisine']})" for r in alts)
                alt_text = f" Safe open alternatives in {user.default_city}: {names}."

            avoided = ", ".join(sorted(avoided_set))
            allergen_note = (
                f" (allergens avoided: {avoided})"
                if avoided_set
                else ""
            )
            # Only report "unavailable in city" when the user has no allergen restrictions
            # that could be hiding matching dishes from the safety-filtered search tool.
            if (
                (dish_query or cuisine)
                and not unfiltered_in_city
                and not closed_match_in_city
                and not avoided_set
            ):
                reply_text = (
                    f"**{subject.capitalize()}** is currently unavailable in {user.default_city} "
                    f"(no restaurant serving it matched your city catalog). "
                    f"Nothing was added to your cart.{alt_text}"
                )
            elif closed_match_in_city and not unfiltered_in_city and not avoided_set:
                closed_names = ", ".join(r["name"] for r in closed_match_in_city)
                reply_text = (
                    f"Restaurants serving **{subject}** in {user.default_city} ({closed_names}) "
                    f"are currently closed — nothing was added to your cart.{alt_text}"
                )
            else:
                reply_text = (
                    f"I cannot fulfill **{subject}** safely with your **{user.diet}** diet"
                    f"{allergen_note} and requested constraints — no compliant dish was added "
                    f"to your cart.{alt_text}"
                )
            cart_res = await self._call_tool("view_cart")
            return {
                "reply": reply_text,
                "state": state,
                "cart": cart_res.data if cart_res.ok else {},
                "pending_confirmation": None,
                "active_order": None,
                "tool_trace": self._mcp.trace,
            }

        # Pick best compliant dish from top matching restaurant
        top_rest = restaurants[0]
        menu_args = {
            "restaurant_id": top_rest["id"],
            "query": dish_query if (dish_query and not cuisine) else None,
            "max_price": dish_max_price,
            "min_spice_level": min_spice,
            "max_spice_level": max_spice,
            "exclude_allergens": extra_allergens or None,
            "max_eta_minutes": max_eta,
            "respect_user_restrictions": True,
        }
        menu_res = await self._call_tool("get_menu", menu_args)
        dishes = menu_res.data.get("dishes") or [] if menu_res.ok else []
        if not dishes and cuisine and dish_query:
            menu_args["query"] = None
            menu_res = await self._call_tool("get_menu", menu_args)
            dishes = menu_res.data.get("dishes") or [] if menu_res.ok else []
        if not dishes:
            cart_res = await self._call_tool("view_cart")
            return {
                "reply": (
                    f"I couldn't find a compliant dish under your constraints in "
                    f"{user.default_city}. Would you like to relax the budget or ETA?"
                ),
                "state": state,
                "cart": cart_res.data if cart_res.ok else {},
                "pending_confirmation": None,
                "active_order": None,
                "tool_trace": self._mcp.trace,
            }

        chosen = dishes[0]
        avoided_all = sorted(set(user.allergens) | set(extra_allergens))
        alg_suffix = (
            f", avoiding {', '.join(avoided_all)}" if avoided_all else ""
        )
        return await self._add_and_preview(
            chosen=chosen,
            quantity=quantity,
            state=state,
            intro=(
                f"I picked **{quantity}x {chosen['name']}** from **{top_rest['name']}** "
                f"(spice {chosen['spice_level']}, ETA ~{chosen['eta_minutes']} min, "
                f"safe for your **{user.diet}** profile{alg_suffix})."
            ),
        )

    async def _add_and_preview(
        self,
        *,
        chosen: dict[str, Any],
        quantity: int,
        state: dict[str, Any],
        intro: str,
    ) -> dict[str, Any]:
        add_res = await self._call_tool(
            "add_to_cart",
            {"dish_id": chosen["id"], "quantity": quantity, "replace_cart": True},
        )
        if not add_res.ok:
            cart_res = await self._call_tool("view_cart")
            return {
                "reply": (
                    f"Blocked by safety guardrails: {add_res.data.get('message')}"
                ),
                "state": state,
                "cart": cart_res.data if cart_res.ok else {},
                "pending_confirmation": None,
                "active_order": None,
                "tool_trace": self._mcp.trace,
            }

        state["last_dish_id"] = chosen["id"]
        prev_res = await self._call_tool("preview_order")
        if not prev_res.ok:
            return {
                "reply": f"{intro}\n\nCould not generate preview: {prev_res.data.get('message')}",
                "state": state,
                "cart": add_res.data,
                "pending_confirmation": None,
                "active_order": None,
                "tool_trace": self._mcp.trace,
            }

        preview = prev_res.data
        pending_new = {
            "confirmation_id": preview["confirmation_id"],
            "total": preview["total"],
            "requires_high_value_confirmation": preview["requires_high_value_confirmation"],
            "high_value_prompted": False,
            "restaurant_name": preview["restaurant_name"],
            "items": preview["items"],
        }
        state["pending_confirmation"] = pending_new
        return {
            "reply": intro + "\n\n" + _format_cart_preview(preview),
            "state": state,
            "cart": add_res.data,
            "pending_confirmation": pending_new,
            "active_order": None,
            "tool_trace": self._mcp.trace,
        }
