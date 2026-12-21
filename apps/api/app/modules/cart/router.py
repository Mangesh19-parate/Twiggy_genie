import uuid

from fastapi import APIRouter, Depends

from app.modules.auth.deps import get_cart_service, require_session_user
from app.modules.cart.schemas import (
    AddToCartRequest,
    CartResponse,
    UpdateCartItemRequest,
)
from app.modules.cart.service import CartService

router = APIRouter(prefix="/api/cart", tags=["cart"])


@router.get("", response_model=CartResponse)
async def view_cart(
    user_id: uuid.UUID = Depends(require_session_user),
    carts: CartService = Depends(get_cart_service),
) -> CartResponse:
    return await carts.get_cart(user_id)


@router.post("/items", response_model=CartResponse)
async def add_to_cart(
    body: AddToCartRequest,
    user_id: uuid.UUID = Depends(require_session_user),
    carts: CartService = Depends(get_cart_service),
) -> CartResponse:
    return await carts.add_to_cart(
        user_id=user_id,
        dish_id=body.dish_id,
        quantity=body.quantity,
        extra_allergens=body.extra_allergens,
        replace_cart=body.replace_cart,
    )


@router.patch("/items/{dish_id}", response_model=CartResponse)
async def update_cart_item(
    dish_id: str,
    body: UpdateCartItemRequest,
    user_id: uuid.UUID = Depends(require_session_user),
    carts: CartService = Depends(get_cart_service),
) -> CartResponse:
    return await carts.update_cart_item(
        user_id=user_id,
        dish_id=dish_id,
        quantity=body.quantity,
    )
