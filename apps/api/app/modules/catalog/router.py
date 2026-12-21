import uuid

from fastapi import APIRouter, Depends, Query

from app.modules.auth.deps import get_catalog_service, require_session_user
from app.modules.catalog.schemas import MenuResponse, SearchRestaurantsResponse
from app.modules.catalog.service import CatalogService

router = APIRouter(prefix="/api/restaurants", tags=["catalog"])


@router.get("", response_model=SearchRestaurantsResponse)
async def search_restaurants(
    query: str | None = None,
    cuisine: str | None = None,
    veg_only: bool | None = None,
    max_price: int | None = Query(default=None, gt=0),
    min_rating: float | None = Query(default=None, ge=0, le=5),
    max_eta_minutes: int | None = Query(default=None, gt=0),
    min_spice: int | None = Query(default=None, ge=0, le=5),
    limit: int = Query(default=5, ge=1, le=5),
    user_id: uuid.UUID = Depends(require_session_user),
    catalog: CatalogService = Depends(get_catalog_service),
) -> SearchRestaurantsResponse:
    return await catalog.search_restaurants(
        user_id=user_id,
        query=query,
        cuisine=cuisine,
        veg_only=veg_only,
        max_price=max_price,
        min_rating=min_rating,
        max_eta_minutes=max_eta_minutes,
        min_spice=min_spice,
        limit=limit,
    )


@router.get("/{restaurant_id}/menu", response_model=MenuResponse)
async def get_menu(
    restaurant_id: str,
    user_id: uuid.UUID = Depends(require_session_user),
    catalog: CatalogService = Depends(get_catalog_service),
) -> MenuResponse:
    return await catalog.get_menu(user_id=user_id, restaurant_id=restaurant_id)
