import hashlib
import json
import re
from datetime import datetime, timezone
from urllib.parse import quote

from . import const


def is_fortis_id(value):
    return isinstance(value, str) and bool(const.FORTIS_ID_RE.match(value))


def validate_fortis_id(value):
    """Return `value` when it has the Fortis ID format, otherwise None."""
    return value if is_fortis_id(value) else None


def quote_path_id(value):
    return quote(str(value), safe="")


def clip(value, limit):
    if not value:
        return value
    return str(value).strip()[:limit]


def sanitize(value, field):
    """Strip and cut a string to the SDK limit of `field` (see `const.LIMITS`)."""
    return clip(value, const.LIMITS[field])


def clean_postal_code(value):
    """Keep only the characters Fortis accepts in a postal code.

    Return None when fewer than `POSTAL_CODE_MIN_LENGTH` characters remain.
    """
    if not value:
        return None
    cleaned = re.sub(r"[^A-Za-z0-9 -]", "", str(value)).strip()
    cleaned = cleaned[: const.LIMITS["postal_code"]].strip()
    if len(cleaned) < const.POSTAL_CODE_MIN_LENGTH:
        return None
    return cleaned


def status_code_of(payment_data):
    try:
        return int(
            payment_data.get("status_code") or payment_data.get("status_id") or 0
        )
    except (TypeError, ValueError):
        return 0


def parse_cents(raw_amount):
    """Return a Fortis amount as an integer number of cents, or None.

    The SDK defines amounts as integers in minor units. Integer strings are
    accepted; decimal values (`10.5`, `"10.50"`) and other types are rejected.
    """
    if isinstance(raw_amount, bool):
        return None
    if isinstance(raw_amount, int):
        return abs(raw_amount)
    if isinstance(raw_amount, float) and raw_amount.is_integer():
        return abs(int(raw_amount))
    if isinstance(raw_amount, str) and re.fullmatch(r"-?\d+", raw_amount.strip()):
        return abs(int(raw_amount))
    return None


def parse_amount(raw_amount):
    """Convert a Fortis amount in cents to major units, or None when it is not an integer."""
    cents = parse_cents(raw_amount)
    return None if cents is None else cents / 100.0


def parse_currency(raw_currency):
    raw_currency = str(raw_currency or "")
    return const.CURRENCY_MAP.get(raw_currency, raw_currency) or None


def parse_timestamp(value):
    """Parse a Fortis `created_ts` (epoch seconds or ISO 8601) as a naive UTC datetime."""
    if value in (None, "", False):
        return None
    try:
        if isinstance(value, (int, float)) or str(value).isdigit():
            return datetime.fromtimestamp(int(value), tz=timezone.utc).replace(tzinfo=None)
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError, OverflowError, OSError):
        return None
    if parsed.tzinfo:
        parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
    return parsed


def payload_hash(payload):
    serialized = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(serialized.encode()).hexdigest()
