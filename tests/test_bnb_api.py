from datetime import date
import pytest

from core.bnb_api import (
    BnbApiClient,
    BnbApiError,
    compute_free_ranges,
    format_date_long,
    format_eur,
)


def test_compute_free_ranges_empty_blocked():
    ranges = compute_free_ranges([], days_ahead=10, today=date(2026, 6, 1))
    assert ranges == [{"start": "2026-06-01", "end": "2026-06-11"}]


def test_compute_free_ranges_preserves_same_day_turnover():
    blocked = [("2026-06-04", "2026-06-06")]
    ranges = compute_free_ranges(blocked, days_ahead=10, today=date(2026, 6, 1))
    assert ranges == [
        {"start": "2026-06-01", "end": "2026-06-04"},
        {"start": "2026-06-06", "end": "2026-06-11"},
    ]


def test_compute_free_ranges_back_to_back_bookings_excludes_1_night_gap():
    blocked = [("2026-06-02", "2026-06-05"), ("2026-06-05", "2026-06-08")]
    ranges = compute_free_ranges(blocked, days_ahead=10, today=date(2026, 6, 1))
    assert ranges == [
        {"start": "2026-06-08", "end": "2026-06-11"},
    ]
    # Explicit min_nights=1 still includes the 1-night gap
    ranges_1 = compute_free_ranges(blocked, days_ahead=10, today=date(2026, 6, 1), min_nights=1)
    assert ranges_1 == [
        {"start": "2026-06-01", "end": "2026-06-02"},
        {"start": "2026-06-08", "end": "2026-06-11"},
    ]


def test_compute_free_ranges_excludes_short_middle_and_tail_gaps():
    blocked = [("2026-06-01", "2026-06-03"), ("2026-06-04", "2026-06-08"), ("2026-06-10", "2026-06-11")]
    # Gaps: 03->04 (1n excluded), 08->10 (2n kept), 11->12 (1n excluded)
    ranges = compute_free_ranges(blocked, days_ahead=11, today=date(2026, 6, 1), min_nights=2)
    assert ranges == [{"start": "2026-06-08", "end": "2026-06-10"}]
    assert compute_free_ranges([], days_ahead=1, today=date(2026, 6, 1), min_nights=2) == []


def test_compute_free_ranges_fully_blocked():
    blocked = [("2026-05-25", "2026-06-20")]
    assert compute_free_ranges(blocked, days_ahead=10, today=date(2026, 6, 1)) == []


def test_format_date_long_all_supported_languages():
    assert format_date_long("2026-09-10", "it") == "10 settembre 2026"
    assert format_date_long("2026-09-10", "en") == "10 September 2026"
    assert format_date_long("2026-09-10", "es") == "10 de septiembre de 2026"
    assert format_date_long("2026-09-10", "fr") == "10 septembre 2026"
    assert format_date_long("2026-09-10", "de") == "10. September 2026"


def test_format_eur():
    assert format_eur(35000) == "€350"
    assert format_eur(10550) == "€105.50"


@pytest.mark.asyncio
async def test_get_blocked_ranges_success(httpx_mock):
    httpx_mock.add_response(
        method="GET",
        url="https://bnb.example.com/api/availability",
        json={"blocked": [["2026-06-04", "2026-06-06"]], "pricingRules": [], "dbReady": True},
    )
    api = BnbApiClient("https://bnb.example.com/", "sec-123")
    blocked = await api.get_blocked_ranges()
    assert blocked == [("2026-06-04", "2026-06-06")]


@pytest.mark.asyncio
async def test_get_blocked_ranges_503_raises(httpx_mock):
    httpx_mock.add_response(
        method="GET",
        url="https://bnb.example.com/api/availability",
        status_code=503,
        json={"blocked": [], "dbReady": False},
    )
    api = BnbApiClient("https://bnb.example.com", "sec-123")
    with pytest.raises(BnbApiError):
        await api.get_blocked_ranges()


@pytest.mark.asyncio
async def test_get_quote_sends_secret_and_handles_domain_errors(httpx_mock):
    httpx_mock.add_response(
        method="POST",
        url="https://bnb.example.com/api/internal/quote",
        status_code=200,
        json={
            "ok": True,
            "nights": 3,
            "guests": 2,
            "baseCents": 36000,
            "discountCents": 0,
            "cleaningCents": 2500,
            "taxCents": 3600,
            "totalCents": 42100,
            "depositCents": 12630,
            "minNights": 2,
            "nightlyRates": [],
        },
    )
    api = BnbApiClient("https://bnb.example.com", "sec-123")
    quote = await api.get_quote("2026-06-10", "2026-06-13", 2)
    assert quote["ok"] is True
    assert quote["totalCents"] == 42100

    req = httpx_mock.get_request()
    assert req.headers["X-Internal-Secret"] == "sec-123"

    httpx_mock.add_response(
        method="POST",
        url="https://bnb.example.com/api/internal/quote",
        status_code=409,
        json={"ok": False, "errorKey": "errOcc"},
    )
    conflict = await api.get_quote("2026-06-04", "2026-06-06", 2)
    assert conflict == {"ok": False, "errorKey": "errOcc"}


@pytest.mark.asyncio
async def test_create_booking_returns_checkout_url(httpx_mock):
    httpx_mock.add_response(
        method="POST",
        url="https://bnb.example.com/api/internal/bookings",
        status_code=201,
        json={
            "ok": True,
            "bookingId": "b-1",
            "checkoutUrl": "https://checkout.stripe.com/pay/cs_123",
            "totalCents": 42100,
            "amountDueNowCents": 12630,
        },
    )
    api = BnbApiClient("https://bnb.example.com", "sec-123")
    res = await api.create_booking(
        checkin="2026-06-10",
        checkout="2026-06-13",
        guests=2,
        name="Mario Rossi",
        guest_phone="393331234567",
        pay_mode="deposit",
        locale="it",
    )
    assert res["ok"] is True
    assert res["checkoutUrl"] == "https://checkout.stripe.com/pay/cs_123"
    req = httpx_mock.get_request()
    assert req.headers["X-Internal-Secret"] == "sec-123"


@pytest.mark.asyncio
async def test_find_bookings_and_reminders(httpx_mock):
    httpx_mock.add_response(
        method="GET",
        url="https://bnb.example.com/api/internal/bookings?phone=393331234567",
        json={"ok": True, "bookings": [{"id": "b-1", "checkIn": "2026-06-10"}]},
    )
    httpx_mock.add_response(
        method="GET",
        url="https://bnb.example.com/api/internal/reminders/due?hours=48",
        json={"ok": True, "hours": 48, "bookings": [{"id": "b-1", "guestPhone": "393331234567"}]},
    )
    httpx_mock.add_response(
        method="POST",
        url="https://bnb.example.com/api/internal/reminders/b-1/mark-sent",
        json={"ok": True, "id": "b-1", "reminderSentAt": "2026-06-08T10:00:00Z", "alreadySent": False},
    )
    api = BnbApiClient("https://bnb.example.com", "sec-123")
    found = await api.find_bookings_by_phone("393331234567")
    assert len(found) == 1
    due = await api.get_due_reminders(48)
    assert len(due) == 1
    marked = await api.mark_reminder_sent("b-1")
    assert marked["ok"] is True
    assert marked["alreadySent"] is False


@pytest.mark.asyncio
async def test_unauthorized_raises_bnb_api_error(httpx_mock):
    httpx_mock.add_response(
        method="GET",
        url="https://bnb.example.com/api/internal/reminders/due?hours=48",
        status_code=401,
        json={"error": "Non autorizzato"},
    )
    api = BnbApiClient("https://bnb.example.com", "wrong", retry_backoff=0)
    with pytest.raises(BnbApiError):
        await api.get_due_reminders(48)
    await api.aclose()
    assert len(httpx_mock.get_requests()) == 1


@pytest.mark.asyncio
async def test_retries_on_503_and_recovers(httpx_mock):
    httpx_mock.add_response(
        method="GET",
        url="https://bnb.example.com/api/availability",
        status_code=503,
        json={"error": "upstream unavailable"},
    )
    httpx_mock.add_response(
        method="GET",
        url="https://bnb.example.com/api/availability",
        status_code=200,
        json={"blocked": [["2026-07-01", "2026-07-03"]], "dbReady": True},
    )
    api = BnbApiClient("https://bnb.example.com", "sec-123", max_retries=2, retry_backoff=0)
    blocked = await api.get_blocked_ranges()
    await api.aclose()
    assert blocked == [("2026-07-01", "2026-07-03")]
    assert len(httpx_mock.get_requests()) == 2


@pytest.mark.asyncio
async def test_retries_on_network_error_and_recovers(httpx_mock):
    import httpx

    httpx_mock.add_exception(httpx.ConnectError("transient reset"))
    httpx_mock.add_response(
        method="GET",
        url="https://bnb.example.com/api/availability",
        status_code=200,
        json={"blocked": [], "dbReady": True},
    )
    api = BnbApiClient("https://bnb.example.com", "sec-123", max_retries=2, retry_backoff=0)
    blocked = await api.get_blocked_ranges()
    await api.aclose()
    assert blocked == []
    assert len(httpx_mock.get_requests()) == 2
    assert api._client.is_closed is True


@pytest.mark.asyncio
async def test_create_booking_does_not_retry_on_timeout_or_503(httpx_mock):
    import httpx

    httpx_mock.add_exception(httpx.ReadTimeout("timed out after server commit"))
    api = BnbApiClient("https://bnb.example.com", "sec-123", max_retries=2, retry_backoff=0)
    with pytest.raises(BnbApiError):
        await api.create_booking(
            checkin="2026-06-10",
            checkout="2026-06-13",
            guests=2,
            name="Mario Rossi",
            guest_phone="393331234567",
            pay_mode="deposit",
            locale="it",
        )
    await api.aclose()
    assert len(httpx_mock.get_requests()) == 1

