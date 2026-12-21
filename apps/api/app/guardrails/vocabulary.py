from app.core.errors import AppError

ALLOWED_DIETS = frozenset({"veg", "jain", "eggetarian", "nonveg"})

ALLOWED_ALLERGENS = frozenset(
    {
        "peanut",
        "tree_nut",
        "dairy",
        "soy",
        "gluten",
        "egg",
        "shellfish",
        "fish",
        "sesame",
        "mustard",
    }
)

ALLERGEN_ALIASES: dict[str, list[str]] = {
    "nuts": ["peanut", "tree_nut"],
    "peanuts": ["peanut"],
    "tree_nuts": ["tree_nut"],
    "milk": ["dairy"],
    "lactose": ["dairy"],
    "soya": ["soy"],
    "wheat": ["gluten"],
    "eggs": ["egg"],
}

CITY_CENTROIDS: dict[str, tuple[float, float]] = {
    "Bengaluru": (12.9716, 77.5946),
    "Mumbai": (19.0760, 72.8777),
    "Delhi": (28.6139, 77.2090),
    "Hyderabad": (17.3850, 78.4867),
    "Chennai": (13.0827, 80.2707),
    "Pune": (18.5204, 73.8567),
}


def normalize_diet(diet: str) -> str:
    val = diet.strip().lower()
    if val not in ALLOWED_DIETS:
        raise AppError(
            "VALIDATION_ERROR",
            f"Unsupported diet: {diet!r}",
            status_code=422,
        )
    return val


def normalize_allergens(allergens: list[str]) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for raw in allergens:
        key = raw.strip().lower().replace(" ", "_")
        mapped = ALLERGEN_ALIASES.get(key, [key])
        for item in mapped:
            if item not in ALLOWED_ALLERGENS:
                raise AppError(
                    "VALIDATION_ERROR",
                    f"Unknown allergen: {raw!r}",
                    status_code=422,
                )
            if item not in seen:
                seen.add(item)
                result.append(item)
    return result


def resolve_city(city: str) -> tuple[str, float, float]:
    for canonical, coords in CITY_CENTROIDS.items():
        if canonical.lower() == city.strip().lower():
            return canonical, coords[0], coords[1]
    raise AppError(
        "VALIDATION_ERROR",
        f"Unsupported city: {city!r}",
        status_code=422,
    )
