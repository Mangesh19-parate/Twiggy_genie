from typing import Any

from mcp.server.mcpserver import MCPServer
from sqlalchemy import text

from app.core.db import get_sessionmaker

mcp = MCPServer("twiggy-genie")


@mcp.tool()
async def search_restaurants(
    query: str | None = None,
    cuisine: str | None = None,
    veg_only: bool | None = None,
    max_price: int | None = None,
    min_rating: float | None = None,
    max_eta_minutes: int | None = None,
    min_spice: int | None = None,
    limit: int = 5,
) -> dict[str, Any]:
    """Search restaurants and matching dishes (Phase 0 skeleton; guardrails added in Phase 2)."""
    capped_limit = max(1, min(limit, 5))
    params: dict[str, Any] = {"limit": capped_limit}
    filters = ["1=1"]
    if cuisine:
        filters.append("lower(r.cuisine) = lower(:cuisine)")
        params["cuisine"] = cuisine
    if min_rating is not None:
        filters.append("r.rating >= :min_rating")
        params["min_rating"] = min_rating
    if query:
        filters.append("(r.name ilike :q or r.cuisine ilike :q)")
        params["q"] = f"%{query}%"

    sql = text(
        f"""
        select r.id, r.name, r.city, r.cuisine, r.rating, r.is_open, r.price_band
        from app.restaurants r
        where {' and '.join(filters)}
        order by r.rating desc nulls last, r.id
        limit :limit
        """
    )

    async with get_sessionmaker()() as session:
        rows = (await session.execute(sql, params)).mappings().all()

    return {
        "restaurants": [
            {
                "id": row["id"],
                "name": row["name"],
                "city": row["city"],
                "cuisine": row["cuisine"],
                "rating": float(row["rating"]) if row["rating"] is not None else None,
                "is_open": row["is_open"],
                "price_band": row["price_band"],
            }
            for row in rows
        ]
    }
