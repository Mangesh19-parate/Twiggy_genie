import re

from app.guardrails.vocabulary import ALLERGEN_ALIASES, ALLOWED_ALLERGENS

_YES_PHRASES = frozenset(
    {
        "yes",
        "y",
        "yep",
        "yeah",
        "yup",
        "confirm",
        "confirmed",
        "yes confirm",
        "ok",
        "okay",
        "ok yes",
        "yes ok",
        "yes please",
        "please confirm",
        "yes place it",
        "place it",
        "place order",
        "place the order",
        "yes place order",
        "yes place the order",
        "ok place it",
        "go ahead",
        "yes go ahead",
        "do it",
        "yes do it",
        "proceed",
        "sure",
        "haan",
        "han",
        "haanji",
        "hanji",
        "ji",
        "ji haan",
        "bilkul",
        "theek hai",
        "thik hai",
        "kar do",
        "kardo",
        "order kar do",
        "order kardo",
        "haan kar do",
        "haan kardo",
        "haan place order",
        "haan place it",
    }
)

_DISQUALIFIERS = re.compile(
    r"\b(no|nope|nah|nahi|nai|nhi|mat|don't|dont|cancel|stop|wait|ruko|but|lekin|"
    r"change|make|instead|what about|add|remove|replace|actually|except)\b|\?",
    re.IGNORECASE,
)

_NO_PHRASES = re.compile(
    r"\b(no|nope|nah|nahi|nai|nhi|mat|cancel|don't|dont|stop|never mind)\b",
    re.IGNORECASE,
)

_UNIT_FOLLOWING = (
    r"(?!\s*(?:min(?:ute)?s?|hrs?|hours?|km|kms?|kilometers?|"
    r"stars?|people|persons?|servings?|items?|dishes?|plates?|%|percent)\b)"
)

_BUDGET_PREFIX_RE = re.compile(
    r"(?:under|below|within|max(?:imum)?(?:\s+total)?|budget(?:\s+of)?|up\s*to|upto|"
    r"less\s+than|ke\s+andar|se\s+kam)\s*"
    r"(?P<curr>₹|rs\.?|inr)?\s*(?P<num>\d[\d,]*(?:\.\d+)?)(?![\d.,])\s*(?P<k>k\b)?"
    + _UNIT_FOLLOWING,
    re.IGNORECASE,
)

_BUDGET_SUFFIX_RE = re.compile(
    r"(?P<curr>₹|rs\.?|inr)?\s*(?P<num>\d[\d,]*(?:\.\d+)?)(?![\d.,])\s*(?P<k>k\b)?\s*"
    r"(?:ke\s+andar|se\s+kam|max|budget)\b",
    re.IGNORECASE,
)

_ALLERGEN_TERMS = sorted(
    [*ALLOWED_ALLERGENS, *ALLERGEN_ALIASES.keys(), "tree nut", "tree nuts"],
    key=len,
    reverse=True,
)
_TERM_PAT = r"\b(?:" + "|".join(re.escape(t) for t in _ALLERGEN_TERMS) + r")\b"
_SEP_PAT = r"(?:\s*,\s*(?:and|or|aur|ya)\s*|\s*,\s*|\s+(?:and|or|&|/|aur|ya)\s+)"
_TERM_LIST_PAT = rf"{_TERM_PAT}(?:{_SEP_PAT}{_TERM_PAT})*"
_ALLERGEN_TOKEN_RE = re.compile(_TERM_PAT, re.IGNORECASE)

_ALLERGEN_PREFIX_RE = re.compile(
    rf"\b(?:no|without|avoid(?:ing)?|skip|exclude|hold(?:\s+the)?|bina|ke\s+bina|"
    rf"allergic\s+to|allergy\s+(?:to|from)?|allergies(?:\s*[:\-]|\s+to)?|"
    rf"allergy\s*[:\-]|intolerant\s+to|don'?t\s+(?:add|eat|want|use|include)|"
    rf"do\s+not\s+(?:add|eat|want|use|include)|can'?t\s+(?:eat|have)|"
    rf"cannot\s+(?:eat|have)|stay\s+away\s+from|free\s+(?:of|from)|zero)"
    rf"\s*:?\s*({_TERM_LIST_PAT})",
    re.IGNORECASE,
)

_ALLERGEN_SUFFIX_RE = re.compile(
    rf"({_TERM_LIST_PAT})\s*(?:-|\s)+(?:allergy|allergies|allergic|free|"
    rf"intolerant|intolerance|nahi|nai|nhi|mat(?:\s+dalna)?|bina|ke\s+bina|"
    rf"se\s+allergy|ki\s+allergy)\b",
    re.IGNORECASE,
)

_NUM_TOKEN_RE = re.compile(
    r"(?:for\s+)?(?:(?:₹|rs\.?|inr)\s*)?(\d[\d,]*)",
    re.IGNORECASE,
)


def _strip_punct_emoji(text: str) -> str:
    cleaned = re.sub(r"[^\w\s]", " ", text.lower())
    return re.sub(r"\s+", " ", cleaned).strip()


def is_clear_yes(text: str) -> bool:
    """Deterministic yes matcher: accepts clean confirmations, rejects edits/questions."""
    if not text.strip() or _DISQUALIFIERS.search(text):
        return False
    return _strip_punct_emoji(text) in _YES_PHRASES


def is_clear_yes_with_total(text: str, total: int) -> bool:
    """Accept confirmation only if it is a clear yes AND repeats the exact total."""
    if not text.strip() or _DISQUALIFIERS.search(text):
        return False

    matched_spans: list[tuple[int, int]] = []
    for m in _NUM_TOKEN_RE.finditer(text):
        try:
            if int(m.group(1).replace(",", "")) == total:
                matched_spans.append((m.start(), m.end()))
        except ValueError:
            continue
    if not matched_spans:
        return False

    pieces: list[str] = []
    pos = 0
    for start, end in matched_spans:
        pieces.append(text[pos:start])
        pos = end
    pieces.append(text[pos:])
    remainder = _strip_punct_emoji(" ".join(pieces))
    return remainder in _YES_PHRASES


def is_clear_no(text: str) -> bool:
    cleaned = text.strip().lower()
    if not cleaned:
        return False
    return bool(_NO_PHRASES.search(cleaned)) and not is_clear_yes(cleaned)


def _parse_budget_match(match: re.Match[str]) -> int | None:
    raw_num = match.group("num")
    has_curr = bool(match.group("curr"))
    has_k = bool(match.group("k"))
    num_clean = raw_num.replace(",", "")
    if "." in num_clean and not has_k and not has_curr:
        return None
    val = float(num_clean) * (1000 if has_k else 1)
    amount = round(val)
    return amount if amount > 0 else None


def extract_max_total(text: str) -> int | None:
    for regex in (_BUDGET_PREFIX_RE, _BUDGET_SUFFIX_RE):
        for match in regex.finditer(text):
            val = _parse_budget_match(match)
            if val is not None:
                return val
    return None


def extract_extra_allergens(text: str) -> list[str]:
    found: list[str] = []
    seen: set[str] = set()
    for pattern in (_ALLERGEN_PREFIX_RE, _ALLERGEN_SUFFIX_RE):
        for match in pattern.finditer(text):
            span = match.group(1)
            for tok in _ALLERGEN_TOKEN_RE.finditer(span):
                key = tok.group(0).strip().lower().replace(" ", "_")
                mapped = ALLERGEN_ALIASES.get(key, [key])
                for item in mapped:
                    if item in ALLOWED_ALLERGENS and item not in seen:
                        seen.add(item)
                        found.append(item)
    return found
