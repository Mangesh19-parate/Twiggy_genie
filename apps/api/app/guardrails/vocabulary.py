from app.core.errors import AppError

ALLOWED_DIETS = frozenset({"veg", "jain", "eggetarian", "nonveg"})

DIET_ALIASES: dict[str, str] = {
    "vegetarian": "veg",
    "veggie": "veg",
    "shakahari": "veg",
    "non-veg": "nonveg",
    "non_veg": "nonveg",
    "non veg": "nonveg",
    "non-vegetarian": "nonveg",
    "non vegetarian": "nonveg",
    "egg": "eggetarian",
    "eggitarian": "eggetarian",
    "ovo": "eggetarian",
}

ALLOWED_ALLERGENS = frozenset(
    {
        "peanut",
        "tree_nut",
        "dairy",
        "soy",
        "gluten",
        "egg",
        "shellfish",
    }
)

ALLERGEN_ALIASES: dict[str, list[str]] = {
    "nuts": ["peanut", "tree_nut"],
    "nut": ["peanut", "tree_nut"],
    "peanuts": ["peanut"],
    "groundnut": ["peanut"],
    "groundnuts": ["peanut"],
    "moongfali": ["peanut"],
    "mungfali": ["peanut"],
    "singdana": ["peanut"],
    "tree_nuts": ["tree_nut"],
    "almond": ["tree_nut"],
    "almonds": ["tree_nut"],
    "cashew": ["tree_nut"],
    "cashews": ["tree_nut"],
    "kaju": ["tree_nut"],
    "badam": ["tree_nut"],
    "walnut": ["tree_nut"],
    "walnuts": ["tree_nut"],
    "pistachio": ["tree_nut"],
    "pistachios": ["tree_nut"],
    "pista": ["tree_nut"],
    "milk": ["dairy"],
    "lactose": ["dairy"],
    "doodh": ["dairy"],
    "dudh": ["dairy"],
    "makhan": ["dairy"],
    "ghee": ["dairy"],
    "dairy_products": ["dairy"],
    "soya": ["soy"],
    "soybean": ["soy"],
    "soybeans": ["soy"],
    "tofu": ["soy"],
    "wheat": ["gluten"],
    "maida": ["gluten"],
    "gehu": ["gluten"],
    "eggs": ["egg"],
    "anda": ["egg"],
    "ande": ["egg"],
    "prawn": ["shellfish"],
    "prawns": ["shellfish"],
    "shrimp": ["shellfish"],
    "shrimps": ["shellfish"],
    "crab": ["shellfish"],
    "lobster": ["shellfish"],
    "jhinga": ["shellfish"],
}

CITY_CENTROIDS: dict[str, tuple[float, float]] = {
    "Bengaluru": (12.9716, 77.5946),
    "Mumbai": (19.0760, 72.8777),
    "Delhi": (28.6139, 77.2090),
    "Hyderabad": (17.3850, 78.4867),
    "Chennai": (13.0827, 80.2707),
    "Pune": (18.5204, 73.8567),
}

CITY_ALIASES: dict[str, str] = {
    "bangalore": "Bengaluru",
    "blr": "Bengaluru",
    "bombay": "Mumbai",
    "bom": "Mumbai",
    "new delhi": "Delhi",
    "ncr": "Delhi",
    "hyd": "Hyderabad",
    "madras": "Chennai",
    "poona": "Pune",
}


def normalize_diet(diet: str) -> str:
    raw = diet.strip().lower()
    val = DIET_ALIASES.get(raw, raw)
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
        key = raw.strip().lower().replace("-", "_").replace(" ", "_")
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
    key = city.strip().lower()
    target = CITY_ALIASES.get(key, key).lower()
    for canonical, coords in CITY_CENTROIDS.items():
        if canonical.lower() == target:
            return canonical, coords[0], coords[1]
    raise AppError(
        "VALIDATION_ERROR",
        f"Unsupported city: {city!r}",
        status_code=422,
    )
