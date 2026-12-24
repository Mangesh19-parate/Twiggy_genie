import re
from dataclasses import dataclass

from app.guardrails.vocabulary import ALLERGEN_ALIASES, ALLOWED_ALLERGENS

STAGE_PREVIEW_READY = "PREVIEW_READY"
STAGE_AWAITING_SECOND = "AWAITING_SECOND_CONFIRMATION"
STAGE_PLACED = "PLACED"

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
        "haanji kar do",
        "haanji order kar do",
        "hanji order kar do",
        "haan place order",
        "haan place it",
    }
)

_DISQUALIFIERS = re.compile(
    r"\b(no|nope|nah|nahi|nai|nhi|mat|don't|dont|cancel|stop|wait|ruko|but|lekin|"
    r"par|magar|change|make|instead|what about|add|remove|replace|actually|except|"
    r"badha|ghata|hata|daal\s*do|dal\s*do|karna)\b|\?",
    re.IGNORECASE,
)

_NO_PHRASES = re.compile(
    r"\b(no|nope|nah|nahi|nai|nhi|cancel|don't|dont|stop|never mind|"
    r"ruko|rehne\s*do|rahne\s*do|band\s*karo|hatao)\b"
    r"|\bmat\b(?!\s+da?alna\b)",
    re.IGNORECASE,
)

_UNIT_FOLLOWING = (
    r"(?!\s*(?:min(?:ute)?s?|hrs?|hours?|secs?|seconds?|days?|"
    r"kms?|kilometers?|kilometres?|meters?|miles?|"
    r"stars?|ratings?|people|persons?|pax|servings?|items?|dishes?|plates?|"
    r"pieces?|pcs|qty|quantity|orders?|meals?|%|percent)\b)"
)

_NUM_PAT = r"(?P<num>\d[\d,]*(?:\.\d+)?)(?!\d|[.,]\d)\s*(?P<k>k\b)?"
_CURR_PRE = r"(?P<curr>₹|rs\.?|inr)?"
_CURR_POST = r"(?:\s*(?P<curr_post>rs\.?|inr|rupees?|rupaye|rupaiye))?"

_STRICT_PREFIX_RE = re.compile(
    rf"\b(?:below|less\s+than|strictly\s+under|strictly\s+below)\s*"
    rf"{_CURR_PRE}\s*{_NUM_PAT}{_CURR_POST}" + _UNIT_FOLLOWING,
    re.IGNORECASE,
)

_INCLUSIVE_PREFIX_RE = re.compile(
    rf"\b(?:under|within|max(?:imum)?(?:\s+total)?|budget(?:\s+of|\s*[:\-])?|"
    rf"up\s*to|upto|at\s*most|not\s+more\s+than|ke\s+andar)\s*"
    rf"{_CURR_PRE}\s*{_NUM_PAT}{_CURR_POST}" + _UNIT_FOLLOWING,
    re.IGNORECASE,
)

_STRICT_SUFFIX_RE = re.compile(
    rf"{_CURR_PRE}\s*{_NUM_PAT}{_CURR_POST}\s*(?:se\s+kam)\b",
    re.IGNORECASE,
)

_INCLUSIVE_SUFFIX_RE = re.compile(
    rf"{_CURR_PRE}\s*{_NUM_PAT}{_CURR_POST}\s*"
    rf"(?:ke\s+andar|tak|max(?:imum)?|budget)\b",
    re.IGNORECASE,
)

_STANDALONE_CURRENCY_RE = re.compile(
    r"(?:(?P<curr>₹|rs\.?|inr)\s*(?P<num>\d[\d,]*(?:\.\d+)?)(?!\d|[.,]\d)\s*(?P<k>k\b)?|"
    r"(?P<num2>\d[\d,]*(?:\.\d+)?)(?!\d|[.,]\d)\s*(?P<k2>k\b)?\s*"
    r"(?P<curr2>rupees?|rupaye|rupaiye))\s*" + _UNIT_FOLLOWING,
    re.IGNORECASE,
)

_AMBIGUOUS_RANGE_RE = re.compile(
    r"(?:\b(?:between|from)\s+(?:₹|rs\.?|inr)?\s*\d[\d,]*(?:\.\d+)?k?\s+(?:and|to)\s+"
    r"(?:₹|rs\.?|inr)?\s*\d[\d,]*(?:\.\d+)?k?\b"
    r"|(?:₹|rs\.?|inr)\s*\d[\d,]*(?:\.\d+)?k?\s*(?:-|–|—|to|or|ya)\s*"
    r"(?:₹|rs\.?|inr)?\s*\d[\d,]*(?:\.\d+)?k?"
    r"|\b\d[\d,]*(?:\.\d+)?k?\s*(?:-|–|—|to)\s*(?:₹|rs\.?|inr)?\s*\d[\d,]*(?:\.\d+)?k?"
    r"\s*(?:rs\.?|inr|rupees?|rupaye|rupaiye|ke\s+andar|tak|budget)\b)",
    re.IGNORECASE,
)

_AMBIGUOUS_APPROX_RE = re.compile(
    rf"(?:\b(?:around|approx(?:imately)?|roughly|about|near(?:ly)?|close\s+to|maybe)\s*"
    rf"(?:₹|rs\.?|inr)?\s*\d[\d,]*(?:\.\d+)?(?!\d|[.,]\d)\s*(?:k\b)?{_UNIT_FOLLOWING}"
    rf"|\b\d[\d,]*(?:\.\d+)?k?\s*(?:ke\s+aas\s*paas|aas\s*paas|ke\s+as\s*pas|ish)\b)",
    re.IGNORECASE,
)

_CLEAR_BUDGET_RE = re.compile(
    r"\b(?:no\s+budget(?:\s+limit)?|remove\s+budget(?:\s+limit)?|"
    r"clear\s+budget(?:\s+limit)?|without\s+budget(?:\s+limit)?)\b",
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
    rf"intolerant|intolerance|nahi|nai|nhi|mat(?:\s+da?alna)?|bina|ke\s+bina|"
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


def is_yes_attempt_with_wrong_number(text: str, expected_total: int) -> bool:
    """Return True for a pure confirmation + number that does not match expected_total."""
    if not text.strip() or _DISQUALIFIERS.search(text):
        return False
    if is_clear_yes_with_total(text, expected_total):
        return False
    spans = [(m.start(), m.end()) for m in _NUM_TOKEN_RE.finditer(text)]
    if not spans:
        return False
    pieces: list[str] = []
    pos = 0
    for start, end in spans:
        pieces.append(text[pos:start])
        pos = end
    pieces.append(text[pos:])
    return _strip_punct_emoji(" ".join(pieces)) in _YES_PHRASES


@dataclass(frozen=True)
class BudgetConstraint:
    amount: int | None
    inclusive: bool = True
    ambiguous: bool = False
    reason: str | None = None

    @property
    def effective_max_total(self) -> int | None:
        if self.amount is None:
            return None
        return self.amount if self.inclusive else max(0, self.amount - 1)


def _parse_budget_match(match: re.Match[str]) -> int | None:
    gd = match.groupdict()
    raw_num = gd.get("num") or gd.get("num2")
    if not raw_num:
        return None
    has_curr = bool(gd.get("curr") or gd.get("curr_post") or gd.get("curr2"))
    has_k = bool(gd.get("k") or gd.get("k2"))
    num_clean = raw_num.replace(",", "")
    if "." in num_clean and not has_k and not has_curr:
        return None
    val = float(num_clean) * (1000 if has_k else 1)
    amount = int(val)
    return amount if amount > 0 else None


def is_budget_clear_request(text: str) -> bool:
    return bool(_CLEAR_BUDGET_RE.search(text))


def parse_budget_constraint(text: str) -> BudgetConstraint:
    if not text.strip():
        return BudgetConstraint(None)
    # Confirmation replies like "yes ₹3430" are approvals, not budget caps
    if is_clear_yes(text) or is_yes_attempt_with_wrong_number(text, -1):
        return BudgetConstraint(None)

    if _AMBIGUOUS_RANGE_RE.search(text) or _AMBIGUOUS_APPROX_RE.search(text):
        return BudgetConstraint(
            None,
            ambiguous=True,
            reason="Ambiguous monetary range or approximate amount.",
        )

    candidates: list[tuple[int, int, int, bool]] = []
    for regex, inclusive in (
        (_STRICT_PREFIX_RE, False),
        (_STRICT_SUFFIX_RE, False),
        (_INCLUSIVE_PREFIX_RE, True),
        (_INCLUSIVE_SUFFIX_RE, True),
    ):
        for match in regex.finditer(text):
            val = _parse_budget_match(match)
            if val is not None:
                candidates.append((match.start(), match.end(), val, inclusive))

    for match in _STANDALONE_CURRENCY_RE.finditer(text):
        if any(s <= match.start() and match.end() <= e for s, e, _, _ in candidates):
            continue
        val = _parse_budget_match(match)
        if val is not None:
            candidates.append((match.start(), match.end(), val, True))

    if not candidates:
        return BudgetConstraint(None)

    distinct_amounts = {amt for _, _, amt, _ in candidates}
    if len(distinct_amounts) > 1:
        return BudgetConstraint(
            None,
            ambiguous=True,
            reason="Multiple conflicting monetary limits in one message.",
        )
    amount = candidates[0][2]
    inclusive = all(inc for _, _, _, inc in candidates)
    return BudgetConstraint(amount=amount, inclusive=inclusive, ambiguous=False)


def extract_max_total(text: str) -> int | None:
    return parse_budget_constraint(text).amount


_UNSUPPORTED_ALLERGY_PREFIX = re.compile(
    r"\b(?:allergic\s+to|allergy\s+(?:to|from)?|intolerant\s+to)\s+"
    r"([a-z][a-z\s,&/-]{1,50})",
    re.IGNORECASE,
)
_UNSUPPORTED_ALLERGY_SUFFIX = re.compile(
    r"\b((?:[a-z]+\s*(?:,|and|or|aur|ya|&)\s*)*[a-z]+)\s+"
    r"(?:allergy|allergies|intolerance|se\s+allergy|ki\s+allergy)\b",
    re.IGNORECASE,
)
_ALLERGY_STOP = frozenset(
    {
        "a",
        "an",
        "the",
        "my",
        "i",
        "am",
        "have",
        "is",
        "to",
        "from",
        "and",
        "or",
        "aur",
        "ya",
        "food",
        "severe",
        "mild",
        "any",
        "some",
        "no",
        "also",
        "very",
        "hai",
        "mujhe",
        "mujhko",
        "tree",
    }
)


def extract_unsupported_allergens(text: str) -> list[str]:
    """Identify declared allergy terms outside the dataset's 7 canonical allergens."""
    unsupported: list[str] = []
    seen: set[str] = set()
    known = set(ALLOWED_ALLERGENS) | set(ALLERGEN_ALIASES.keys()) | {"tree_nut", "tree_nuts"}
    for pat in (_UNSUPPORTED_ALLERGY_PREFIX, _UNSUPPORTED_ALLERGY_SUFFIX):
        for match in pat.finditer(text):
            span = match.group(1)
            # Stop before non-allergy clause words
            span = re.split(
                r"\b(?:please|under|within|in|for|no|without|and\s+i)\b",
                span,
                maxsplit=1,
                flags=re.IGNORECASE,
            )[0]
            for raw_tok in re.findall(r"[a-z]+", span.lower()):
                if raw_tok in _ALLERGY_STOP or raw_tok in known:
                    continue
                if raw_tok not in seen:
                    seen.add(raw_tok)
                    unsupported.append(raw_tok)
    return unsupported


def extract_extra_allergens(text: str) -> list[str]:
    found: list[str] = []
    seen: set[str] = set()
    for pattern in (
        _ALLERGEN_PREFIX_RE,
        _ALLERGEN_SUFFIX_RE,
        _UNSUPPORTED_ALLERGY_PREFIX,
        _UNSUPPORTED_ALLERGY_SUFFIX,
    ):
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


_SWAP_RE = re.compile(
    r"\b(?:swap|replace|exchange|switch|badal(?:na)?)\b.*\b(?:for|with|to|ki\s+jagah|se|ke)\b"
    r"|\b(?:instead\s+of|ki\s+jagah|badal\s*(?:do|de)|hata\s*(?:ke|kar)\s*(?:kuch\s+aur|dusra|doosra|[a-z]+))\b",
    re.IGNORECASE,
)


def is_swap_request(text: str) -> bool:
    """Return True when the user asks to replace/swap an item rather than delete only."""
    return bool(_SWAP_RE.search(text))


_HINGLISH_MARKERS_RE = re.compile(
    r"\b(?:kuch|teekha|tikha|dikhao|batao|dijiye|chahiye|mujhe|mujhko|"
    r"moongfali|mungfali|singdana|doodh|dudh|kaju|badam|anda|ande|jhinga|"
    r"andar|kar\s*do|kardo|karo|karna|hata|daal|badha|ghata|abhi|mat|mera|meri|"
    r"jaldi|fatafat|turant|haan|han|haanji|hanji|nahi|nai|nhi|lekin|kam|"
    r"wala|wali|wale|bina|tak|rupaye|rupaiye|shakahari|purana|pichla|"
    r"jagah|badal|theek|thik|aur|ya)\b",
    re.IGNORECASE,
)

_QTY_WORD_MAP = {
    "ek": 1,
    "one": 1,
    "do": 2,
    "two": 2,
    "teen": 3,
    "tin": 3,
    "three": 3,
    "char": 4,
    "chaar": 4,
    "four": 4,
    "paanch": 5,
    "panch": 5,
    "five": 5,
}
_QTY_HINGLISH_RE = re.compile(
    r"\b(?:"
    r"(?P<w>ek|do|teen|tin|char|chaar|paanch|panch|\d{1,2})\s*"
    r"(?:kar\s*do|kardo|kar\s*de|karo|plates?|pcs|pieces?|banao)"
    r"|make\s+(?:it|that|this)\s+(?P<w2>one|two|three|four|five|\d{1,2})"
    r"|quantity\s+(?:to\s+)?(?P<w3>\d{1,2})"
    r")\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class HinglishIntent:
    language: str
    veg_only: bool | None = None
    jain_requested: bool = False
    min_spice: int | None = None
    max_spice: int | None = None
    max_eta_minutes: int | None = None
    quantity: int | None = None
    wants_usual: bool = False
    wants_replace: bool = False
    action: str = "search"


def detect_preferred_language(text: str) -> str:
    """Detect whether the user is conversing in Hinglish or English."""
    return "hinglish" if _HINGLISH_MARKERS_RE.search(text) else "english"


def parse_hinglish_intent(text: str) -> HinglishIntent:
    """Deterministically extract dietary, spice, ETA, quantity, and consent signals."""
    low = text.lower()
    lang = detect_preferred_language(text)
    jain_req = bool(
        re.search(r"\b(?:jain|bina\s+(?:pyaz|pyaaz|lehsun|garlic|onion))\b", low)
    )
    veg_only: bool | None = None
    if re.search(r"\b(?:non[\s-]?veg|chicken|mutton|fish|prawn|egg|anda|ande)\b", low):
        veg_only = False
    elif jain_req or re.search(r"\b(?:pure\s+veg|veg|shakahari)\b", low):
        veg_only = True

    max_spice: int | None = None
    min_spice: int | None = None
    if re.search(
        r"\b(?:kam\s+(?:spicy|teekha|tikha)|less\s+spicy|low\s+spice|mild|halka)\b",
        low,
    ):
        max_spice = 2
    elif re.search(r"\b(?:teekha|tikha|spicy|masaledar|karara|mirchi)\b", low):
        min_spice = 3

    max_eta: int | None = None
    if re.search(r"\b(?:jaldi|fatafat|turant|fast|quick|urgent|asap)\b", low):
        max_eta = 35

    qty: int | None = None
    qm = _QTY_HINGLISH_RE.search(low)
    if qm:
        raw_q = (qm.group("w") or qm.group("w2") or qm.group("w3") or "").lower()
        if raw_q.isdigit():
            val = int(raw_q)
            if 1 <= val <= 50:
                qty = val
        elif raw_q in _QTY_WORD_MAP:
            qty = _QTY_WORD_MAP[raw_q]

    wants_usual = bool(
        re.search(r"\b(?:usual|same\s+as\s+before|purana\s+order|pichla\s+order)\b", low)
    )
    wants_replace = is_swap_request(text)

    if is_clear_no(text):
        action = "cancel"
    elif is_clear_yes(text) or is_yes_attempt_with_wrong_number(text, -1):
        action = "confirm"
    elif (
        wants_replace
        or qty is not None
        or re.search(r"\b(?:badha|ghata|hata|change|remove|swap|update)\b", low)
    ):
        action = "edit"
    else:
        action = "search"

    return HinglishIntent(
        language=lang,
        veg_only=veg_only,
        jain_requested=jain_req,
        min_spice=min_spice,
        max_spice=max_spice,
        max_eta_minutes=max_eta,
        quantity=qty,
        wants_usual=wants_usual,
        wants_replace=wants_replace,
        action=action,
    )
