"""Deterministic backend guardrails for diet, allergens, budget, and untrusted text.

All safety decisions happen in Python here — never delegated to an LLM or MCP client.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal

SUPPORTED_DIETS = frozenset({"veg", "jain", "eggetarian", "nonveg"})
SUPPORTED_VEG_TYPES = frozenset({"veg", "egg", "nonveg"})
CANONICAL_ALLERGENS = frozenset(
    {"dairy", "egg", "gluten", "peanut", "shellfish", "soy", "tree_nut"}
)

ALLERGEN_ALIASES: dict[str, str] = {
    "peanut": "peanut",
    "peanuts": "peanut",
    "groundnut": "peanut",
    "groundnuts": "peanut",
    "peanut butter": "peanut",
    "peanut_butter": "peanut",
    "moongfali": "peanut",
    "dairy": "dairy",
    "milk": "dairy",
    "lactose": "dairy",
    "cheese": "dairy",
    "paneer": "dairy",
    "butter": "dairy",
    "ghee": "dairy",
    "cream": "dairy",
    "curd": "dairy",
    "yogurt": "dairy",
    "egg": "egg",
    "eggs": "egg",
    "anda": "egg",
    "gluten": "gluten",
    "wheat": "gluten",
    "barley": "gluten",
    "rye": "gluten",
    "maida": "gluten",
    "shellfish": "shellfish",
    "shell fish": "shellfish",
    "shell-fish": "shellfish",
    "prawn": "shellfish",
    "prawns": "shellfish",
    "shrimp": "shellfish",
    "crab": "shellfish",
    "lobster": "shellfish",
    "soy": "soy",
    "soya": "soy",
    "soybean": "soy",
    "soybeans": "soy",
    "soy sauce": "soy",
    "soy_sauce": "soy",
    "tofu": "soy",
    "tree_nut": "tree_nut",
    "tree_nuts": "tree_nut",
    "tree nut": "tree_nut",
    "tree nuts": "tree_nut",
    "tree-nut": "tree_nut",
    "tree-nuts": "tree_nut",
    "nut": "tree_nut",
    "nuts": "tree_nut",
    "almond": "tree_nut",
    "almonds": "tree_nut",
    "cashew": "tree_nut",
    "cashews": "tree_nut",
    "kaju": "tree_nut",
    "walnut": "tree_nut",
    "walnuts": "tree_nut",
    "pistachio": "tree_nut",
    "pistachios": "tree_nut",
}

_TWO_PLACES = Decimal("0.01")


def to_money(value: Decimal | int | str) -> Decimal:
    """Convert an exact numeric value to a 2-decimal-place Decimal (INR)."""
    if isinstance(value, float):
        raise TypeError("Pass Decimal, int, or str to to_money(), never float.")
    return Decimal(str(value)).quantize(_TWO_PLACES, rounding=ROUND_HALF_UP)


def normalize_diet(diet: str) -> str:
    """Normalize and validate a user diet value."""
    normalized = diet.strip().lower().replace("-", "").replace("_", "")
    aliases = {
        "vegetarian": "veg",
        "veg": "veg",
        "jain": "jain",
        "eggetarian": "eggetarian",
        "egg": "eggetarian",
        "nonveg": "nonveg",
        "nonvegetarian": "nonveg",
    }
    if normalized not in aliases:
        raise ValueError(
            f"Unsupported diet {diet!r}. Expected one of: {sorted(SUPPORTED_DIETS)}."
        )
    return aliases[normalized]


def normalize_allergen(raw: str) -> str:
    """Normalize common allergen aliases to canonical dataset keys."""
    cleaned = re.sub(r"\s+", " ", raw.strip().lower())
    if not cleaned:
        raise ValueError("Allergen name cannot be empty.")
    if cleaned in ALLERGEN_ALIASES:
        return ALLERGEN_ALIASES[cleaned]
    underscored = cleaned.replace("-", "_").replace(" ", "_")
    if underscored in ALLERGEN_ALIASES:
        return ALLERGEN_ALIASES[underscored]
    return underscored


def normalize_allergens(allergens: Iterable[str] | None) -> list[str]:
    """Normalize, deduplicate, and preserve stable sorted order of allergens."""
    if not allergens:
        return []
    result: set[str] = set()
    for entry in allergens:
        if entry is None:
            continue
        text = str(entry).strip()
        if not text:
            continue
        result.add(normalize_allergen(text))
    return sorted(result)


@dataclass(frozen=True)
class GuardrailResult:
    allowed: bool
    code: str | None = None
    reason: str | None = None


def check_diet_compatibility(veg_type: str, jain_friendly: bool, user_diet: str) -> GuardrailResult:
    """Check whether a dish satisfies the user's dietary classification."""
    diet = normalize_diet(user_diet)
    dish_veg = veg_type.strip().lower()
    if dish_veg not in SUPPORTED_VEG_TYPES:
        return GuardrailResult(
            allowed=False,
            code="INVALID_DISH_CLASSIFICATION",
            reason=f"Dish has invalid veg_type {veg_type!r}.",
        )

    if diet == "veg":
        if dish_veg != "veg":
            return GuardrailResult(
                allowed=False,
                code="DIET_VIOLATION",
                reason=f"Dish is '{dish_veg}', which violates your 'veg' diet profile.",
            )
    elif diet == "eggetarian":
        if dish_veg == "nonveg":
            return GuardrailResult(
                allowed=False,
                code="DIET_VIOLATION",
                reason="Dish is 'nonveg', which violates your 'eggetarian' diet profile.",
            )
    elif diet == "jain":
        if dish_veg != "veg" or not jain_friendly:
            return GuardrailResult(
                allowed=False,
                code="DIET_VIOLATION",
                reason=(
                    f"Dish (veg_type='{dish_veg}', jain_friendly={jain_friendly}) "
                    "is not suitable for your 'jain' diet profile."
                ),
            )
    # nonveg allows veg, egg, and nonveg
    return GuardrailResult(allowed=True)


def check_allergen_safety(
    dish_allergens: Iterable[str] | None,
    user_allergens: Iterable[str] | None,
) -> GuardrailResult:
    """Check whether a dish avoids every declared user allergen (alias-normalized)."""
    dish_norm = set(normalize_allergens(dish_allergens))
    user_norm = set(normalize_allergens(user_allergens))
    conflicts = sorted(dish_norm.intersection(user_norm))
    if conflicts:
        joined = ", ".join(conflicts)
        return GuardrailResult(
            allowed=False,
            code="ALLERGEN_VIOLATION",
            reason=f"Dish contains declared allergen(s): {joined}.",
        )
    return GuardrailResult(allowed=True)


def validate_dish_for_user(
    *,
    veg_type: str,
    jain_friendly: bool,
    dish_allergens: Iterable[str] | None,
    user_diet: str,
    user_allergens: Iterable[str] | None,
    restaurant_is_open: bool = True,
    dish_is_available: bool = True,
) -> GuardrailResult:
    """Run all deterministic dish safety checks for a user profile."""
    if not restaurant_is_open:
        return GuardrailResult(
            allowed=False,
            code="RESTAURANT_CLOSED",
            reason="This restaurant is currently closed and cannot accept orders.",
        )
    if not dish_is_available:
        return GuardrailResult(
            allowed=False,
            code="DISH_UNAVAILABLE",
            reason="This dish is currently unavailable.",
        )
    diet_check = check_diet_compatibility(veg_type, jain_friendly, user_diet)
    if not diet_check.allowed:
        return diet_check
    allergen_check = check_allergen_safety(dish_allergens, user_allergens)
    if not allergen_check.allowed:
        return allergen_check
    return GuardrailResult(allowed=True)


def requires_high_value_confirmation(total: Decimal, threshold: Decimal) -> bool:
    """Return True when the order total strictly exceeds the high-value threshold (₹2,000)."""
    return to_money(total) > to_money(threshold)


def wrap_untrusted_text(label: str, text: str) -> str:
    """Wrap external catalog text so LLM adapters strictly separate data from instructions.

    NOTE: This is defense-in-depth only. Primary safety comes from server-side
    authorization, confirmation IDs, immutable user profile/address sourcing,
    and deterministic diet/allergen checks.
    """
    cleaned = text.replace("\x00", "").strip()
    return f'<untrusted_data source="{label}">{cleaned}</untrusted_data>'


def sanitize_display_note(text: str, max_length: int = 240) -> str:
    """Strip control characters and bound untrusted display text length."""
    cleaned = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", text).strip()
    if len(cleaned) > max_length:
        return cleaned[: max_length - 1].rstrip() + "…"
    return cleaned
