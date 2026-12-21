import re

from app.guardrails.vocabulary import ALLERGEN_ALIASES, ALLOWED_ALLERGENS

_YES_PHRASES = frozenset(
    {
        "yes",
        "y",
        "yep",
        "yeah",
        "yup",
        "haan",
        "han",
        "haanji",
        "hanji",
        "ji haan",
        "confirm",
        "confirmed",
        "ok",
        "okay",
        "ok yes",
        "yes please",
        "please confirm",
        "place it",
        "place order",
        "place the order",
        "go ahead",
        "do it",
        "proceed",
        "sure",
        "kar do",
        "kardo",
        "order kar do",
        "order kardo",
        "haan kar do",
        "haan kardo",
        "haan place order",
    }
)

_DISQUALIFIERS = re.compile(
    r"\b(no|nope|nah|nahi|mat|don't|dont|cancel|stop|wait|ruko|but|lekin|"
    r"change|make|instead|what about|add|remove|replace|actually|except)\b|\?",
    re.IGNORECASE,
)

_NO_PHRASES = re.compile(
    r"\b(no|nope|nah|nahi|mat|cancel|don't|dont|stop|never mind)\b",
    re.IGNORECASE,
)

_BUDGET_RE = re.compile(
    r"(?:under|below|within|max(?:imum)?(?:\s+total)?|budget(?:\s+of)?|up\s*to|less\s+than|"
    r"ke\s+andar|se\s+kam)\s*(?:₹|rs\.?|inr)?\s*([\d,]+)|"
    r"(?:(?:₹|rs\.?|inr)\s*)?([\d,]+)\s*(?:ke\s+andar|se\s+kam|max|budget)",
    re.IGNORECASE,
)

_ALLERGEN_TERMS = sorted(
    [*ALLOWED_ALLERGENS, *ALLERGEN_ALIASES.keys(), "tree nut", "tree nuts"],
    key=len,
    reverse=True,
)
_ALLERGEN_GROUP = "|".join(re.escape(t) for t in _ALLERGEN_TERMS)
_ALLERGEN_RE = re.compile(
    rf"(?:no|without|avoid|skip|bina|allergic\s+to|allergy\s+(?:to|from)?|"
    rf"don't\s+add|free\s+from)\s+({_ALLERGEN_GROUP})\b",
    re.IGNORECASE,
)


def is_clear_yes(text: str) -> bool:
    """Deterministic yes matcher: accepts clean confirmations, rejects edits/questions."""
    cleaned = re.sub(r"[.!]+$", "", text.strip().lower())
    cleaned = re.sub(r"\s+", " ", cleaned)
    if not cleaned:
        return False
    if _DISQUALIFIERS.search(cleaned):
        return False
    return cleaned in _YES_PHRASES


def is_clear_no(text: str) -> bool:
    cleaned = text.strip().lower()
    if not cleaned:
        return False
    return bool(_NO_PHRASES.search(cleaned)) and not is_clear_yes(cleaned)


def extract_max_total(text: str) -> int | None:
    match = _BUDGET_RE.search(text)
    if not match:
        return None
    raw = match.group(1) or match.group(2)
    if not raw:
        return None
    val = int(raw.replace(",", ""))
    return val if val > 0 else None


def extract_extra_allergens(text: str) -> list[str]:
    found: list[str] = []
    seen: set[str] = set()
    for match in _ALLERGEN_RE.finditer(text):
        key = match.group(1).strip().lower().replace(" ", "_")
        mapped = ALLERGEN_ALIASES.get(key, [key])
        for item in mapped:
            if item in ALLOWED_ALLERGENS and item not in seen:
                seen.add(item)
                found.append(item)
    return found
