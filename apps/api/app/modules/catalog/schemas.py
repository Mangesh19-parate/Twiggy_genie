from pydantic import BaseModel, Field


class DishOut(BaseModel):
    id: str
    restaurant_id: str
    name: str
    veg_type: str
    jain_friendly: bool
    spice_level: int
    allergens: list[str]
    price: int
    prep_minutes: int
    rating: float | None = None
    allowed: bool = True
    blocked_reason: str | None = None
    recommendation_reason: str | None = None


class RestaurantOut(BaseModel):
    id: str
    name: str
    city: str
    cuisine: str
    rating: float | None = None
    open_hours: str
    is_open: bool
    price_band: int | None = None
    eta_minutes: int
    matching_dishes: list[DishOut] = Field(default_factory=list)


class SearchRestaurantsResponse(BaseModel):
    restaurants: list[RestaurantOut]
    hint: str | None = None


class MenuResponse(BaseModel):
    restaurant: RestaurantOut
    dishes: list[DishOut]
