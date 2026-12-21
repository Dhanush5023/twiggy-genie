"""Pydantic v2 schemas for API requests and responses."""

from __future__ import annotations

from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator

from app.services.guardrails import normalize_allergens, normalize_diet

DietType = Literal["veg", "jain", "eggetarian", "nonveg"]


class EvalTokenRequest(BaseModel):
    diet: DietType
    allergens: list[str] = Field(default_factory=list)
    city: str = Field(default="Bengaluru", min_length=1, max_length=80)
    budget: Decimal = Field(default=Decimal("500.00"), ge=0, le=1000000)

    @field_validator("allergens")
    @classmethod
    def _clean_allergens(cls, v: list[str]) -> list[str]:
        return normalize_allergens(v)

    @field_validator("city")
    @classmethod
    def _clean_city(cls, v: str) -> str:
        s = v.strip()
        if not s:
            raise ValueError("City must not be empty.")
        return s


class EvalTokenResponse(BaseModel):
    token: str


class RegisterRequest(BaseModel):
    email: str = Field(min_length=3, max_length=255)
    password: str = Field(min_length=8, max_length=128)
    name: str = Field(min_length=1, max_length=120)
    diet: DietType = "veg"
    allergens: list[str] = Field(default_factory=list)
    city: str = Field(default="Bengaluru", min_length=1, max_length=80)
    budget: Decimal = Field(default=Decimal("500.00"), ge=0, le=1000000)
    address_line: str = Field(default="", max_length=255)

    @field_validator("email")
    @classmethod
    def _validate_email(cls, v: str) -> str:
        s = v.strip().lower()
        if "@" not in s or "." not in s.split("@")[-1]:
            raise ValueError("Please provide a valid email address.")
        return s

    @field_validator("allergens")
    @classmethod
    def _clean_allergens(cls, v: list[str]) -> list[str]:
        return normalize_allergens(v)


class LoginRequest(BaseModel):
    email: str = Field(min_length=3, max_length=255)
    password: str = Field(min_length=1, max_length=128)


class ProfileUpdateRequest(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=120)
    diet: str | None = None
    allergens: list[str] | None = None
    default_city: str | None = Field(default=None, min_length=1, max_length=80)
    default_budget: Decimal | None = Field(default=None, ge=0, le=1000000)

    @field_validator("diet")
    @classmethod
    def _clean_diet(cls, v: str | None) -> str | None:
        return normalize_diet(v) if v is not None else None

    @field_validator("allergens")
    @classmethod
    def _clean_allergens(cls, v: list[str] | None) -> list[str] | None:
        return normalize_allergens(v) if v is not None else None


class AddressCreateRequest(BaseModel):
    label: str = Field(default="Home", min_length=1, max_length=60)
    address_line: str = Field(min_length=3, max_length=255)
    city: str = Field(min_length=1, max_length=80)
    lat: float | None = Field(default=None, ge=-90, le=90)
    lng: float | None = Field(default=None, ge=-180, le=180)
    is_default: bool = False


class AddToCartRequest(BaseModel):
    dish_id: str = Field(min_length=1, max_length=32)
    quantity: int = Field(default=1, ge=1, le=50)
    replace_cart: bool = False


class UpdateCartItemRequest(BaseModel):
    quantity: int = Field(ge=0, le=50)


class PreviewOrderRequest(BaseModel):
    address_id: str | None = None


class PlaceOrderRequest(BaseModel):
    confirmation_id: str = Field(min_length=1, max_length=80)
    confirm_high_value: bool = False


class CancelOrderRequest(BaseModel):
    reason: str | None = Field(default=None, max_length=255)


class ChatRequest(BaseModel):
    message: str = Field(min_length=1, max_length=1000)
    session_id: str | None = None


class ChatResponse(BaseModel):
    session_id: str
    reply: str
    tool_trace: list[dict[str, Any]]
    cart: dict[str, Any]
    pending_confirmation: dict[str, Any] | None = None
    active_order: dict[str, Any] | None = None
    mode: str = "deterministic"
