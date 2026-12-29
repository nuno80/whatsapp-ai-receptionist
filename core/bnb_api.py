import asyncio
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import httpx

ROME_TZ = ZoneInfo("Europe/Rome")
SUPPORTED_LANGS = ("it", "en", "es", "fr", "de")
AVAILABILITY_HORIZON_DAYS = 90
DEFAULT_MIN_NIGHTS = 2
_RETRYABLE_STATUS = frozenset({502, 503, 504})

_MONTHS: dict[str, tuple[str, ...]] = {
    "it": (
        "gennaio", "febbraio", "marzo", "aprile", "maggio", "giugno",
        "luglio", "agosto", "settembre", "ottobre", "novembre", "dicembre",
    ),
    "en": (
        "January", "February", "March", "April", "May", "June",
        "July", "August", "September", "October", "November", "December",
    ),
    "es": (
        "enero", "febrero", "marzo", "abril", "mayo", "junio",
        "julio", "agosto", "septiembre", "octubre", "noviembre", "diciembre",
    ),
    "fr": (
        "janvier", "février", "mars", "avril", "mai", "juin",
        "juillet", "août", "septembre", "octobre", "novembre", "décembre",
    ),
    "de": (
        "Januar", "Februar", "März", "April", "Mai", "Juni",
        "Juli", "August", "September", "Oktober", "November", "Dezember",
    ),
}


class BnbApiError(Exception):
    """Raised when bnb-roma backend returns an unexpected error or is unreachable."""


def normalize_lang(lang: str | None, default: str = "it") -> str:
    if not lang:
        return default
    code = lang.strip().lower()[:2]
    return code if code in SUPPORTED_LANGS else default


def format_date_long(iso_date: str, lang: str = "it") -> str:
    """Format YYYY-MM-DD with full month name in guest's language."""
    try:
        d = date.fromisoformat(iso_date[:10])
    except (TypeError, ValueError):
        return iso_date
    code = normalize_lang(lang)
    month = _MONTHS[code][d.month - 1]
    if code == "es":
        return f"{d.day} de {month} de {d.year}"
    if code == "de":
        return f"{d.day}. {month} {d.year}"
    return f"{d.day} {month} {d.year}"


def format_eur(cents: int) -> str:
    """Format euro cents as €120 or €120.50."""
    if cents % 100 == 0:
        return f"€{cents // 100}"
    return f"€{cents / 100:.2f}"


def compute_free_ranges(
    blocked: list[tuple[str, str]] | list[list[str]],
    days_ahead: int = AVAILABILITY_HORIZON_DAYS,
    today: date | None = None,
    min_nights: int = DEFAULT_MIN_NIGHTS,
) -> list[dict[str, str]]:
    """
    Compute contiguous free stay intervals [start, end] of at least min_nights
    from half-open [check_in, check_out) blocked ranges.
    Check-out morning (10:00) is free for same-day check-in (15:00).
    """
    min_nights = max(1, int(min_nights))
    if days_ahead < min_nights:
        return []

    start_day = today or datetime.now(ROME_TZ).date()
    end_day = start_day + timedelta(days=days_ahead)

    busy_nights: set[date] = set()
    for pair in blocked:
        if len(pair) != 2:
            continue
        try:
            bs = date.fromisoformat(pair[0][:10])
            be = date.fromisoformat(pair[1][:10])
        except (TypeError, ValueError):
            continue
        cur = max(bs, start_day)
        stop = min(be, end_day)
        while cur < stop:
            busy_nights.add(cur)
            cur += timedelta(days=1)

    if not busy_nights:
        return [{"start": start_day.isoformat(), "end": end_day.isoformat()}]

    ranges: list[dict[str, str]] = []
    range_start: date | None = None
    for i in range(days_ahead):
        d = start_day + timedelta(days=i)
        if d not in busy_nights:
            if range_start is None:
                range_start = d
        elif range_start is not None:
            if (d - range_start).days >= min_nights:
                ranges.append({"start": range_start.isoformat(), "end": d.isoformat()})
            range_start = None

    if range_start is not None and (end_day - range_start).days >= min_nights:
        ranges.append({"start": range_start.isoformat(), "end": end_day.isoformat()})

    return ranges


class BnbApiClient:
    """Async HTTP client for the bnb-roma Next.js backend."""

    def __init__(
        self,
        base_url: str,
        internal_secret: str,
        timeout: float = 15.0,
        max_retries: int = 2,
        retry_backoff: float = 0.25,
    ):
        self._base_url = (base_url or "").strip().rstrip("/")
        self._secret = (internal_secret or "").strip()
        self._client = httpx.AsyncClient(timeout=timeout)
        self._max_retries = max_retries
        self._retry_backoff = retry_backoff

    def _require_configured(self) -> None:
        if not self._base_url:
            raise BnbApiError("BNB_API_URL is not configured")

    @property
    def _internal_headers(self) -> dict[str, str]:
        return {"X-Internal-Secret": self._secret}

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _request(self, method: str, path: str, *, retry: bool = True, **kwargs) -> httpx.Response:
        self._require_configured()
        url = f"{self._base_url}{path}"
        max_attempts = (self._max_retries + 1) if retry else 1
        last_exc: Exception | None = None
        for attempt in range(max_attempts):
            try:
                resp = await self._client.request(method, url, **kwargs)
                if resp.status_code not in _RETRYABLE_STATUS or attempt == max_attempts - 1:
                    return resp
            except httpx.HTTPError as exc:
                last_exc = exc
                if attempt == max_attempts - 1:
                    raise BnbApiError(f"HTTP error calling {path}: {exc}") from exc
            await asyncio.sleep(self._retry_backoff * (attempt + 1))
        raise BnbApiError(f"HTTP error calling {path}: {last_exc}") from last_exc

    @staticmethod
    def _parse_json(resp: httpx.Response, path: str) -> dict:
        try:
            data = resp.json()
        except ValueError as exc:
            raise BnbApiError(f"Invalid JSON from {path} (HTTP {resp.status_code})") from exc
        if not isinstance(data, dict):
            raise BnbApiError(f"Unexpected payload from {path}")
        return data

    async def get_blocked_ranges(self) -> list[tuple[str, str]]:
        resp = await self._request("GET", "/api/availability")
        if resp.status_code != 200:
            raise BnbApiError(f"/api/availability returned HTTP {resp.status_code}")
        data = self._parse_json(resp, "/api/availability")
        if data.get("dbReady") is False:
            raise BnbApiError("/api/availability reported dbReady=false")
        blocked = data.get("blocked", [])
        return [
            (str(pair[0]), str(pair[1]))
            for pair in blocked
            if isinstance(pair, (list, tuple)) and len(pair) == 2
        ]

    async def get_quote(self, checkin: str, checkout: str, guests: int) -> dict:
        resp = await self._request(
            "POST",
            "/api/internal/quote",
            headers=self._internal_headers,
            json={"checkIn": checkin, "checkOut": checkout, "guests": guests},
        )
        if resp.status_code in (200, 400, 409):
            return self._parse_json(resp, "/api/internal/quote")
        raise BnbApiError(f"/api/internal/quote returned HTTP {resp.status_code}")

    async def create_booking(
        self,
        *,
        checkin: str,
        checkout: str,
        guests: int,
        name: str,
        guest_phone: str,
        pay_mode: str,
        locale: str = "it",
        email: str | None = None,
        notes: str | None = None,
    ) -> dict:
        payload = {
            "locale": normalize_lang(locale),
            "checkIn": checkin,
            "checkOut": checkout,
            "guests": guests,
            "name": name,
            "guestPhone": guest_phone,
            "payMode": pay_mode,
            "email": email,
            "notes": notes,
        }
        resp = await self._request(
            "POST",
            "/api/internal/bookings",
            retry=False,
            headers=self._internal_headers,
            json=payload,
        )
        if resp.status_code in (200, 201, 400, 409):
            return self._parse_json(resp, "/api/internal/bookings")
        raise BnbApiError(f"/api/internal/bookings returned HTTP {resp.status_code}")

    async def find_bookings_by_phone(self, phone: str) -> list[dict]:
        resp = await self._request(
            "GET",
            "/api/internal/bookings",
            headers=self._internal_headers,
            params={"phone": phone},
        )
        if resp.status_code == 200:
            data = self._parse_json(resp, "/api/internal/bookings")
            return data.get("bookings", [])
        if resp.status_code == 400:
            return []
        raise BnbApiError(f"GET /api/internal/bookings returned HTTP {resp.status_code}")

    async def get_due_reminders(self, hours: int = 48) -> list[dict]:
        resp = await self._request(
            "GET",
            "/api/internal/reminders/due",
            headers=self._internal_headers,
            params={"hours": hours},
        )
        if resp.status_code == 200:
            data = self._parse_json(resp, "/api/internal/reminders/due")
            return data.get("bookings", [])
        raise BnbApiError(f"/api/internal/reminders/due returned HTTP {resp.status_code}")

    async def mark_reminder_sent(self, booking_id: str) -> dict:
        path = f"/api/internal/reminders/{booking_id}/mark-sent"
        resp = await self._request("POST", path, headers=self._internal_headers)
        if resp.status_code == 200:
            return self._parse_json(resp, path)
        raise BnbApiError(f"{path} returned HTTP {resp.status_code}")
