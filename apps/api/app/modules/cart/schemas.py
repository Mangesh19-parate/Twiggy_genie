import uuid

from pydantic import BaseModel, Field


class AddToCartRequest(BaseModel):
    dish_id: str
    quantity: int = Field(default=1, ge=1, le=50)
    extra_allergens: list[str] = Field(default_factory=list)
    replace_cart: bool = False


class UpdateCartItemRequest(BaseModel):
    quantity: int = Field(ge=0, le=50)


class CartItemOut(BaseModel):
    dish_id: str
    name: str
    quantity: int
    unit_price: int
    line_total: int
    prep_minutes: int
    veg_type: str
    allergens: list[str]


class CartResponse(BaseModel):
    cart_id: uuid.UUID | None = None
    restaurant_id: str | None = None
    restaurant_name: str | None = None
    extra_allergens: list[str] = Field(default_factory=list)
    version: int = 0
    items: list[CartItemOut] = Field(default_factory=list)
    total: int = 0
    eta_minutes: int | None = None
    warnings: list[str] = Field(default_factory=list)
