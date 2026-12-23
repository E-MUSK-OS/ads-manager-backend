from datetime import datetime, date, timezone, timedelta
from typing import Any
from decimal import Decimal, ROUND_HALF_UP
try:
    from zoneinfo import ZoneInfo
except ImportError:
    from backports.zoneinfo import ZoneInfo

KEYWORD_MAX_LEN, KEYWORD_MAX_WORDS = 80, 10
KEYWORD_FORBIDDEN = set('!@%^()={};~`<>?\\|')      # Amazon Sponsored Products keyword forbidden characters
ASIN_RE = r"^[A-Z0-9]{10}$"

MARKETPLACE_RULES: dict[str, dict[str, Any]] = {
    "IN": {
        "currency_code": "INR",
        "currency_symbol": "₹",
        "currency": "INR",
        "symbol": "₹",
        "locale": "en-IN",
        "timezone": "Asia/Kolkata",
        "tz": "Asia/Kolkata",
        "min_daily_budget": 100.0,  # App safety floor, not a verified Amazon limit
        "max_daily_budget": 20000000.0,
        "min_budget": 100.0,  # App safety floor, not a verified Amazon limit
        "recommended_budget": 500.0,
        "min_bid": 1.0,
        "max_bid": 5000.0,
        "default_bid": 15.0,
    },
    "US": {
        "currency_code": "USD",
        "currency_symbol": "$",
        "currency": "USD",
        "symbol": "$",
        "locale": "en-US",
        "timezone": "America/Los_Angeles",
        "tz": "America/Los_Angeles",
        "min_daily_budget": 1.0,
        "max_daily_budget": 1000000.0,
        "min_budget": 1.0,
        "recommended_budget": 10.0,
        "min_bid": 0.02,
        "max_bid": 49.0,
        "default_bid": 0.75,
    },
    "UK": {
        "currency_code": "GBP",
        "currency_symbol": "£",
        "currency": "GBP",
        "symbol": "£",
        "locale": "en-GB",
        "timezone": "Europe/London",
        "tz": "Europe/London",
        "min_daily_budget": 1.0,
        "max_daily_budget": 1000000.0,
        "min_budget": 1.0,
        "recommended_budget": 10.0,
        "min_bid": 0.02,
        "max_bid": 49.0,
        "default_bid": 0.75,
    },
    "DE": {
        "currency_code": "EUR",
        "currency_symbol": "€",
        "currency": "EUR",
        "symbol": "€",
        "locale": "de-DE",
        "timezone": "Europe/Berlin",
        "tz": "Europe/Berlin",
        "min_daily_budget": 1.0,
        "max_daily_budget": 1000000.0,
        "min_budget": 1.0,
        "recommended_budget": 10.0,
        "min_bid": 0.02,
        "max_bid": 49.0,
        "default_bid": 0.75,
    },
    "GB": {
        "currency_code": "GBP",
        "currency_symbol": "£",
        "currency": "GBP",
        "symbol": "£",
        "locale": "en-GB",
        "timezone": "Europe/London",
        "tz": "Europe/London",
        "min_daily_budget": 1.0,
        "max_daily_budget": 1000000.0,
        "min_budget": 1.0,
        "recommended_budget": 10.0,
        "min_bid": 0.02,
        "max_bid": 49.0,
        "default_bid": 0.75,
    },
    "FR": {
        "currency_code": "EUR",
        "currency_symbol": "€",
        "currency": "EUR",
        "symbol": "€",
        "locale": "fr-FR",
        "timezone": "Europe/Paris",
        "tz": "Europe/Paris",
        "min_daily_budget": 1.0,
        "max_daily_budget": 1000000.0,
        "min_budget": 1.0,
        "recommended_budget": 10.0,
        "min_bid": 0.02,
        "max_bid": 49.0,
        "default_bid": 0.75,
    },
    "IT": {
        "currency_code": "EUR",
        "currency_symbol": "€",
        "currency": "EUR",
        "symbol": "€",
        "locale": "it-IT",
        "timezone": "Europe/Rome",
        "tz": "Europe/Rome",
        "min_daily_budget": 1.0,
        "max_daily_budget": 1000000.0,
        "min_budget": 1.0,
        "recommended_budget": 10.0,
        "min_bid": 0.02,
        "max_bid": 49.0,
        "default_bid": 0.75,
    },
    "ES": {
        "currency_code": "EUR",
        "currency_symbol": "€",
        "currency": "EUR",
        "symbol": "€",
        "locale": "es-ES",
        "timezone": "Europe/Madrid",
        "tz": "Europe/Madrid",
        "min_daily_budget": 1.0,
        "max_daily_budget": 1000000.0,
        "min_budget": 1.0,
        "recommended_budget": 10.0,
        "min_bid": 0.02,
        "max_bid": 49.0,
        "default_bid": 0.75,
    },
    "NL": {
        "currency_code": "EUR",
        "currency_symbol": "€",
        "currency": "EUR",
        "symbol": "€",
        "locale": "nl-NL",
        "timezone": "Europe/Amsterdam",
        "tz": "Europe/Amsterdam",
        "min_daily_budget": 1.0,
        "max_daily_budget": 1000000.0,
        "min_budget": 1.0,
        "recommended_budget": 10.0,
        "min_bid": 0.02,
        "max_bid": 49.0,
        "default_bid": 0.75,
    },
    "CA": {
        "currency_code": "CAD",
        "currency_symbol": "CA$",
        "currency": "CAD",
        "symbol": "CA$",
        "locale": "en-CA",
        "timezone": "America/Toronto",
        "tz": "America/Toronto",
        "min_daily_budget": 1.0,
        "max_daily_budget": 1000000.0,
        "min_budget": 1.0,
        "recommended_budget": 10.0,
        "min_bid": 0.02,
        "max_bid": 49.0,
        "default_bid": 0.75,
    },
    "MX": {
        "currency_code": "MXN",
        "currency_symbol": "MX$",
        "currency": "MXN",
        "symbol": "MX$",
        "locale": "es-MX",
        "timezone": "America/Mexico_City",
        "tz": "America/Mexico_City",
        "min_daily_budget": 20.0,
        "max_daily_budget": 1000000.0,
        "min_budget": 20.0,
        "recommended_budget": 200.0,
        "min_bid": 0.5,
        "max_bid": 1000.0,
        "default_bid": 5.0,
    },
    "BR": {
        "currency_code": "BRL",
        "currency_symbol": "R$",
        "currency": "BRL",
        "symbol": "R$",
        "locale": "pt-BR",
        "timezone": "America/Sao_Paulo",
        "tz": "America/Sao_Paulo",
        "min_daily_budget": 5.0,
        "max_daily_budget": 1000000.0,
        "min_budget": 5.0,
        "recommended_budget": 50.0,
        "min_bid": 0.1,
        "max_bid": 500.0,
        "default_bid": 1.5,
    },
    "AE": {
        "currency_code": "AED",
        "currency_symbol": "AED ",
        "currency": "AED",
        "symbol": "AED ",
        "locale": "en-AE",
        "timezone": "Asia/Dubai",
        "tz": "Asia/Dubai",
        "min_daily_budget": 5.0,
        "max_daily_budget": 1000000.0,
        "min_budget": 5.0,
        "recommended_budget": 50.0,
        "min_bid": 0.1,
        "max_bid": 500.0,
        "default_bid": 1.5,
    },
    "SA": {
        "currency_code": "SAR",
        "currency_symbol": "SAR ",
        "currency": "SAR",
        "symbol": "SAR ",
        "locale": "ar-SA",
        "timezone": "Asia/Riyadh",
        "tz": "Asia/Riyadh",
        "min_daily_budget": 5.0,
        "max_daily_budget": 1000000.0,
        "min_budget": 5.0,
        "recommended_budget": 50.0,
        "min_bid": 0.1,
        "max_bid": 500.0,
        "default_bid": 1.5,
    },
    "AU": {
        "currency_code": "AUD",
        "currency_symbol": "A$",
        "currency": "AUD",
        "symbol": "A$",
        "locale": "en-AU",
        "timezone": "Australia/Sydney",
        "tz": "Australia/Sydney",
        "min_daily_budget": 1.0,
        "max_daily_budget": 1000000.0,
        "min_budget": 1.0,
        "recommended_budget": 10.0,
        "min_bid": 0.02,
        "max_bid": 49.0,
        "default_bid": 0.75,
    },
    "JP": {
        "currency_code": "JPY",
        "currency_symbol": "¥",
        "currency": "JPY",
        "symbol": "¥",
        "locale": "ja-JP",
        "timezone": "Asia/Tokyo",
        "tz": "Asia/Tokyo",
        "min_daily_budget": 100.0,
        "max_daily_budget": 100000000.0,
        "min_budget": 100.0,
        "recommended_budget": 1000.0,
        "min_bid": 2.0,
        "max_bid": 10000.0,
        "default_bid": 50.0,
    },
    "SG": {
        "currency_code": "SGD",
        "currency_symbol": "S$",
        "currency": "SGD",
        "symbol": "S$",
        "locale": "en-SG",
        "timezone": "Asia/Singapore",
        "tz": "Asia/Singapore",
        "min_daily_budget": 1.0,
        "max_daily_budget": 1000000.0,
        "min_budget": 1.0,
        "recommended_budget": 10.0,
        "min_bid": 0.02,
        "max_bid": 49.0,
        "default_bid": 0.75,
    },
}

_FIXED_OFFSETS = {"Asia/Kolkata": timedelta(hours=5, minutes=30)}

def round_money(val: float | int | str | Decimal) -> float:
    return float(Decimal(str(val)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))

def marketplace_or_in(marketplace: str | None) -> dict[str, Any]:
    key = (marketplace or "").strip().upper()
    if key and key in MARKETPLACE_RULES:
        return MARKETPLACE_RULES[key]
    return MARKETPLACE_RULES["IN"]

def today_for(marketplace: str | None) -> date:
    rules = marketplace_or_in(marketplace)
    try:
        return datetime.now(ZoneInfo(rules["tz"])).date()
    except Exception:
        offset = _FIXED_OFFSETS.get(rules["tz"])
        if offset is not None:
            return datetime.now(timezone(offset)).date()
        return datetime.now(timezone.utc).date()

def compute_max_effective_bid(
    base_bid: float,
    placement_pct: int,
    bidding_strategy: str,
    placement: str,
) -> float:
    """
    Amazon Ads compound auction bid formula:
    $$\\text{MaxBid} = \\text{BaseBid} \\times \\left(1 + \\frac{\\text{ clamp}(\\text{PlacementPct}, 0, 900)}{100}\\right) \\times \\text{DynamicFactor}$$
    Where DynamicFactor for 'UP_AND_DOWN' is 2.0 for 'TOP_OF_SEARCH' (+100%)
    and 1.5 for 'REST_OF_SEARCH' or 'PRODUCT_PAGES' (+50%).
    For 'DOWN_ONLY' and 'FIXED', DynamicFactor = 1.0.
    Example: ₹15.00 base bid with +100% Top of Search and UP_AND_DOWN = ₹15.00 * 2.0 * 2.0 = ₹60.00.
    """
    clamped_pct = max(0, min(900, int(placement_pct or 0)))
    with_placement = float(base_bid or 0.0) * (1.0 + clamped_pct / 100.0)
    strategy_key = (bidding_strategy or "DOWN_ONLY").upper()
    placement_key = (placement or "REST_OF_SEARCH").upper()

    if strategy_key in ("UP_AND_DOWN", "AUTO_FOR_SALES"):
        dynamic_factor = 2.0 if placement_key in ("TOP_OF_SEARCH", "TOP_PCT", "PLACEMENT_TOP") else 1.5
    else:
        dynamic_factor = 1.0

    return round(with_placement * dynamic_factor, 2)
