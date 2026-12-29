import pytest
from unittest.mock import AsyncMock, MagicMock

from reminders.scheduler import format_reminder_message, send_reminders


@pytest.mark.parametrize("locale,expected_month,expected_word", [
    ("it", "10 giugno 2026", "Promemoria"),
    ("en", "10 June 2026", "Reminder"),
    ("es", "10 de junio de 2026", "Recordatorio"),
    ("fr", "10 juin 2026", "Rappel"),
    ("de", "10. Juni 2026", "Erinnerung"),
])
def test_format_reminder_message_all_five_languages(locale, expected_month, expected_word):
    booking = {
        "id": "b-1",
        "locale": locale,
        "checkIn": "2026-06-10",
        "checkOut": "2026-06-13",
        "guestName": "Alex",
        "guestPhone": "393331234567",
    }
    msg = format_reminder_message(booking, {"booking": {"checkin_time": "15:00", "checkout_time": "10:00"}})
    assert expected_month in msg
    assert expected_word in msg
    assert "15:00" in msg
    assert "10:00" in msg
    assert "Alex" in msg


@pytest.mark.asyncio
async def test_send_reminders_sends_and_marks_sent():
    config = {
        "booking": {"checkin_time": "15:00", "checkout_time": "10:00"},
        "reminders": {"hours_before": 48},
    }
    bnb_api = MagicMock()
    bnb_api.get_due_reminders = AsyncMock(return_value=[
        {
            "id": "11111111-1111-1111-1111-111111111111",
            "locale": "en",
            "checkIn": "2026-06-10",
            "checkOut": "2026-06-13",
            "guestName": "Jane",
            "guestPhone": "447700900123",
        },
        {
            "id": "22222222-2222-2222-2222-222222222222",
            "locale": "it",
            "checkIn": "2026-06-11",
            "checkOut": "2026-06-14",
            "guestName": "No Phone",
            "guestPhone": "",
        },
    ])
    bnb_api.mark_reminder_sent = AsyncMock(return_value={"ok": True, "alreadySent": False})

    wa = MagicMock()
    wa.send_text = AsyncMock()

    sent = await send_reminders(config, bnb_api, wa)

    assert sent == 1
    bnb_api.get_due_reminders.assert_awaited_once_with(hours=48)
    wa.send_text.assert_awaited_once()
    assert wa.send_text.call_args.args[0] == "447700900123"
    assert "10 June 2026" in wa.send_text.call_args.args[1]
    bnb_api.mark_reminder_sent.assert_awaited_once_with("11111111-1111-1111-1111-111111111111")


@pytest.mark.asyncio
async def test_send_reminders_does_not_mark_sent_when_whatsapp_fails():
    config = {"reminders": {"hours_before": 48}}
    bnb_api = MagicMock()
    bnb_api.get_due_reminders = AsyncMock(return_value=[
        {
            "id": "33333333-3333-3333-3333-333333333333",
            "locale": "it",
            "checkIn": "2026-06-10",
            "checkOut": "2026-06-13",
            "guestName": "Mario",
            "guestPhone": "393331234567",
        }
    ])
    bnb_api.mark_reminder_sent = AsyncMock()

    wa = MagicMock()
    wa.send_text = AsyncMock(side_effect=RuntimeError("network error"))

    sent = await send_reminders(config, bnb_api, wa)

    assert sent == 0
    bnb_api.mark_reminder_sent.assert_not_awaited()


@pytest.mark.asyncio
async def test_send_reminders_uses_meta_template_when_configured(monkeypatch):
    monkeypatch.setenv("WA_TEMPLATE_REMINDER", "bnb_checkin_reminder")
    config = {
        "booking": {"checkin_time": "15:00", "checkout_time": "10:00"},
        "reminders": {"hours_before": 48},
    }
    bnb_api = MagicMock()
    bnb_api.get_due_reminders = AsyncMock(return_value=[
        {
            "id": "44444444-4444-4444-4444-444444444444",
            "locale": "en",
            "checkIn": "2026-06-10",
            "checkOut": "2026-06-13",
            "guestName": "Jane",
            "guestPhone": "447700900123",
        }
    ])
    bnb_api.mark_reminder_sent = AsyncMock(return_value={"ok": True})

    wa = MagicMock()
    wa.send_template = AsyncMock()
    wa.send_text = AsyncMock()

    sent = await send_reminders(config, bnb_api, wa)

    assert sent == 1
    wa.send_template.assert_awaited_once_with(
        "447700900123",
        "bnb_checkin_reminder",
        language_code="en",
        body_params=["Jane", "10 June 2026", "15:00", "10:00"],
    )
    wa.send_text.assert_not_awaited()
    bnb_api.mark_reminder_sent.assert_awaited_once_with("44444444-4444-4444-4444-444444444444")


@pytest.mark.asyncio
async def test_send_reminders_does_not_mark_sent_on_meta_http_error(httpx_mock, monkeypatch):
    from core.whatsapp import WhatsAppClient

    monkeypatch.delenv("WA_TEMPLATE_REMINDER", raising=False)
    httpx_mock.add_response(
        url="https://graph.facebook.com/v22.0/123/messages",
        status_code=400,
        json={"error": {"code": 131047, "message": "24h window expired"}},
    )
    config = {"reminders": {"hours_before": 48, "template_name": "checkin_48h"}}
    bnb_api = MagicMock()
    bnb_api.get_due_reminders = AsyncMock(return_value=[
        {
            "id": "55555555-5555-5555-5555-555555555555",
            "locale": "it",
            "checkIn": "2026-06-10",
            "checkOut": "2026-06-13",
            "guestName": "Mario",
            "guestPhone": "393331234567",
        }
    ])
    bnb_api.mark_reminder_sent = AsyncMock()

    wa = WhatsAppClient(phone_number_id="123", access_token="token")
    sent = await send_reminders(config, bnb_api, wa)
    await wa.aclose()

    assert sent == 0
    bnb_api.mark_reminder_sent.assert_not_awaited()


@pytest.mark.asyncio
async def test_send_reminders_sanitizes_guest_name_for_meta_template(monkeypatch):
    monkeypatch.setenv("WA_TEMPLATE_REMINDER", "bnb_checkin_reminder")
    config = {"booking": {"checkin_time": "15:00", "checkout_time": "10:00"}, "reminders": {"hours_before": 48}}
    bnb_api = MagicMock()
    bnb_api.get_due_reminders = AsyncMock(return_value=[
        {
            "id": "66666666-6666-6666-6666-666666666666",
            "locale": "it",
            "checkIn": "2026-06-10",
            "checkOut": "2026-06-13",
            "guestName": "Mario\n  Rossi\t\tBianchi",
            "guestPhone": "393331234567",
        }
    ])
    bnb_api.mark_reminder_sent = AsyncMock(return_value={"ok": True})
    wa = MagicMock()
    wa.send_template = AsyncMock()

    sent = await send_reminders(config, bnb_api, wa)

    assert sent == 1
    wa.send_template.assert_awaited_once_with(
        "393331234567",
        "bnb_checkin_reminder",
        language_code="it",
        body_params=["Mario Rossi Bianchi", "10 giugno 2026", "15:00", "10:00"],
    )

