import hashlib
import hmac
import json
import os
import pytest
from fastapi.testclient import TestClient

os.environ.setdefault("ANTHROPIC_API_KEY", "test")
os.environ.setdefault("WHATSAPP_ACCESS_TOKEN", "test")
os.environ.setdefault("WHATSAPP_PHONE_NUMBER_ID", "123")
os.environ.setdefault("WHATSAPP_VERIFY_TOKEN", "mytoken")
os.environ.setdefault("WHATSAPP_APP_SECRET", "appsecret")
os.environ.setdefault("INTERNAL_SECRET", "internalsecret")
os.environ.setdefault("BNB_API_URL", "https://bnb.example.com")

from core.history import InMemoryHistory
from core.main import app

client = TestClient(app)


def _test_config():
    return {
        "client": {"name": "B&B Roma", "timezone": "Europe/Rome"},
        "modules": {"booking": True, "reminders": True},
        "bot_persona": {"name": "Giulia", "tone": "cordiale-professionale", "declares_as_ai": True},
        "hosts": [
            {"phone": "+39 3392937505", "name": "Maria"},
            {"phone": "+39 3666820068", "name": "Armando"},
        ],
        "booking": {
            "max_guests": 2,
            "checkin_time": "15:00",
            "checkout_time": "10:00",
            "cancellation_policy": {"free_cancellation_days_before": 7},
        },
        "reminders": {"hours_before": 48},
    }


def _post_message_from(phone: str, text: str):
    body = json.dumps({"entry": [{"changes": [{"value": {"messages": [
        {"from": phone, "type": "text", "text": {"body": text}}
    ]}}]}]}).encode()
    sig = "sha256=" + hmac.new(b"appsecret", body, hashlib.sha256).hexdigest()
    return TestClient(app).post(
        "/webhook",
        content=body,
        headers={"X-Hub-Signature-256": sig, "Content-Type": "application/json"},
    )


@pytest.fixture()
def isolated_env(mocker, monkeypatch):
    monkeypatch.delenv("WA_TEMPLATE_HOST_NOTIFY", raising=False)
    monkeypatch.delenv("WA_TEMPLATE_REMINDER", raising=False)
    mocker.patch("core.main.CONFIG", _test_config())
    mocker.patch("core.main.HISTORY", InMemoryHistory())
    mocker.patch("core.main._get_redis", return_value=None)
    mocker.patch("core.main.DEBOUNCE_SECONDS", 0.0)
    mocker.patch("core.main._seen_wamids", {})
    mocker.patch("core.main._guest_langs", {})
    mocker.patch("core.main._pending_previews", {})
    mocker.patch("core.main._message_locks", {})
    mocker.patch("core.main._reminder_locks", {})
    mocker.patch("core.main._msg_buffers", {})
    mocker.patch("core.main._msg_buffer_seqs", {})
    mocker.patch("core.main.VERIFY_TOKEN", "mytoken")
    mocker.patch("core.main.validate_webhook_signature", return_value=True)
    bnb_api = mocker.MagicMock()
    bnb_api.get_blocked_ranges = mocker.AsyncMock(return_value=[])
    bnb_api.get_quote = mocker.AsyncMock()
    bnb_api.create_booking = mocker.AsyncMock()
    bnb_api.find_bookings_by_phone = mocker.AsyncMock(return_value=[])
    bnb_api.get_due_reminders = mocker.AsyncMock(return_value=[])
    bnb_api.mark_reminder_sent = mocker.AsyncMock(return_value={"ok": True})
    mocker.patch("core.main._get_bnb_api", return_value=bnb_api)
    wa_send = mocker.patch("core.main.WA.send_text", new_callable=mocker.AsyncMock)
    wa_send.reply_buttons = mocker.patch("core.main.WA.send_reply_buttons", new_callable=mocker.AsyncMock)
    wa_send.cta_url = mocker.patch("core.main.WA.send_cta_url_button", new_callable=mocker.AsyncMock)
    return bnb_api, wa_send


def test_health_check():
    resp = client.get("/")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}


def test_webhook_verification(mocker):
    mocker.patch("core.main.VERIFY_TOKEN", "mytoken")
    resp = client.get("/webhook", params={
        "hub.mode": "subscribe",
        "hub.verify_token": "mytoken",
        "hub.challenge": "12345",
    })
    assert resp.status_code == 200
    assert resp.text == "12345"


def test_webhook_verification_wrong_token(mocker):
    mocker.patch("core.main.VERIFY_TOKEN", "mytoken")
    resp = client.get("/webhook", params={
        "hub.mode": "subscribe",
        "hub.verify_token": "wrong",
        "hub.challenge": "12345",
    })
    assert resp.status_code == 403


def test_webhook_invalid_signature(mocker):
    mocker.patch("core.main.validate_webhook_signature", return_value=False)
    resp = client.post(
        "/webhook",
        content=b'{"test": "data"}',
        headers={"X-Hub-Signature-256": "sha256=invalid", "Content-Type": "application/json"},
    )
    assert resp.status_code == 403


def test_webhook_status_update_ignored(mocker):
    mocker.patch("core.main.validate_webhook_signature", return_value=True)
    body = json.dumps({
        "entry": [{"changes": [{"value": {"statuses": [{"status": "delivered"}]}}]}]
    }).encode()
    resp = client.post(
        "/webhook",
        content=body,
        headers={"X-Hub-Signature-256": "sha256=ok", "Content-Type": "application/json"},
    )
    assert resp.status_code == 200


def test_first_message_detects_english_and_loads_english_knowledge(mocker, isolated_env):
    _, wa_send = isolated_env
    mock_ai = mocker.patch("core.main.get_ai_response", return_value="Hello! The room is available.")

    resp = _post_message_from("447700900123", "Hello, is the room available in June for 2 guests?")
    assert resp.status_code == 200

    kwargs = mock_ai.call_args.kwargs
    assert kwargs["detected_lang"] == "en"
    assert "THE ROOM" in kwargs["knowledge"]
    wa_send.assert_awaited_once_with("447700900123", "Hello! The room is available.")


def test_booking_preview_quotes_from_bnb_roma_with_full_breakdown(mocker, isolated_env):
    bnb_api, wa_send = isolated_env
    bnb_api.get_quote.return_value = {
        "ok": True,
        "nights": 7,
        "guests": 2,
        "baseCents": 84000,
        "discountCents": 8400,
        "cleaningCents": 2500,
        "taxCents": 8400,
        "totalCents": 86500,
        "depositCents": 25950,
        "minNights": 2,
        "nightlyRates": [],
    }
    mocker.patch("core.main.get_ai_response", return_value=(
        'Verifico subito. {"intent": "booking_preview", "checkin": "2026-07-10", '
        '"checkout": "2026-07-17", "guests": 2, "user_name": "Mario Rossi", "lang": "it"}'
    ))

    resp = _post_message_from("393331234567", "Vorrei prenotare dal 10 al 17 luglio")
    assert resp.status_code == 200

    bnb_api.get_quote.assert_awaited_once_with("2026-07-10", "2026-07-17", 2)
    wa_send.reply_buttons.assert_awaited_once()
    recap = wa_send.reply_buttons.call_args.args[1]
    buttons = wa_send.reply_buttons.call_args.args[2]
    assert "10 luglio 2026" in recap
    assert "17 luglio 2026" in recap
    assert "15:00" in recap and "10:00" in recap
    assert "€840" in recap
    assert "-€84" in recap
    assert "€25" in recap
    assert "€865" in recap
    assert "€259.50" in recap
    assert "30%" in recap
    assert [b[0] for b in buttons] == ["pay_deposit", "pay_full"]
    assert all(len(b[1]) <= 20 for b in buttons)


def test_booking_preview_conflict_shows_alternatives(mocker, isolated_env):
    bnb_api, wa_send = isolated_env
    bnb_api.get_blocked_ranges.return_value = [("2026-07-10", "2026-07-14")]
    bnb_api.get_quote.return_value = {"ok": False, "errorKey": "errOcc"}
    mocker.patch("core.main.get_ai_response", return_value=(
        'Checking. {"intent": "booking_preview", "checkin": "2026-07-10", '
        '"checkout": "2026-07-13", "guests": 2, "user_name": "Jane Doe", "lang": "en"}'
    ))

    resp = _post_message_from("447700900123", "Book July 10 to 13")
    assert resp.status_code == 200

    sent = wa_send.call_args.args[1]
    assert "not available" in sent
    assert "Other available dates" in sent


def test_booking_checkout_sends_stripe_link_directly_in_whatsapp(mocker, isolated_env):
    from core.main import _save_pending_preview

    bnb_api, wa_send = isolated_env
    _save_pending_preview("393331234567", {
        "checkin": "2026-06-10",
        "checkout": "2026-06-13",
        "guests": 2,
        "user_name": "Mario Rossi",
        "lang": "it",
    })
    bnb_api.create_booking.return_value = {
        "ok": True,
        "bookingId": "b-123",
        "checkoutUrl": "https://checkout.stripe.com/pay/cs_test_123",
        "totalCents": 42100,
        "amountDueNowCents": 12630,
    }
    mocker.patch("core.main.get_ai_response", return_value=(
        'Perfetto! {"intent": "booking_checkout", "checkin": "2026-06-10", '
        '"checkout": "2026-06-13", "guests": 2, "user_name": "Mario Rossi", '
        '"pay_mode": "deposit", "lang": "it"}'
    ))

    resp = _post_message_from("393331234567", "Scelgo l'acconto del 30%")
    assert resp.status_code == 200

    bnb_api.create_booking.assert_awaited_once_with(
        checkin="2026-06-10",
        checkout="2026-06-13",
        guests=2,
        name="Mario Rossi",
        guest_phone="393331234567",
        pay_mode="deposit",
        locale="it",
        email=None,
    )
    wa_send.cta_url.assert_awaited_once()
    _, body_text, button_label, checkout_url = wa_send.cta_url.call_args.args
    assert checkout_url == "https://checkout.stripe.com/pay/cs_test_123"
    assert "€126.30" in body_text
    assert "confermata immediatamente" in body_text
    assert "€126.30" in button_label and len(button_label) <= 20


def test_repeated_preview_with_payment_choice_promotes_to_checkout(mocker, isolated_env):
    bnb_api, wa_send = isolated_env
    bnb_api.get_quote.return_value = {
        "ok": True, "nights": 2, "guests": 2, "baseCents": 24000, "discountCents": 0,
        "cleaningCents": 2500, "taxCents": 2400, "totalCents": 28900, "depositCents": 8670,
        "minNights": 2, "nightlyRates": [],
    }
    bnb_api.create_booking.return_value = {
        "ok": True, "bookingId": "b-99", "checkoutUrl": "https://checkout.stripe.com/pay/cs_full",
        "totalCents": 28900, "amountDueNowCents": 28900,
    }
    preview_reply = (
        'Verifico. {"intent": "booking_preview", "checkin": "2026-06-10", '
        '"checkout": "2026-06-12", "guests": 2, "user_name": "Mario Rossi", "lang": "it"}'
    )
    mocker.patch("core.main.get_ai_response", return_value=preview_reply)

    assert _post_message_from("393331234567", "Prenota 10-12 giugno").status_code == 200
    assert bnb_api.create_booking.await_count == 0

    assert _post_message_from("393331234567", "Pago il totale 100%").status_code == 200
    bnb_api.create_booking.assert_awaited_once()
    assert bnb_api.create_booking.call_args.kwargs["pay_mode"] == "stripe"
    assert wa_send.cta_url.call_args.args[3] == "https://checkout.stripe.com/pay/cs_full"


def test_host_handoff_cancellation_looks_up_booking_and_notifies_hosts(mocker, isolated_env):
    bnb_api, wa_send = isolated_env
    bnb_api.find_bookings_by_phone.return_value = [{
        "id": "b-cancel-1",
        "checkIn": "2026-06-20",
        "checkOut": "2026-06-23",
        "guests": 2,
        "guestName": "Mario Rossi",
        "payMode": "deposit",
        "totalCents": 42100,
    }]
    mocker.patch("core.main.get_ai_response", return_value=(
        'Avviso subito gli host. {"intent": "host_handoff", "reason": "cancellation", '
        '"details": "Vuole cancellare il soggiorno di giugno", "lang": "it"}'
    ))

    resp = _post_message_from("393331234567", "Devo cancellare la prenotazione")
    assert resp.status_code == 200

    bnb_api.find_bookings_by_phone.assert_awaited_once_with("393331234567")
    # 2 hosts (Maria & Armando) + 1 guest reply = 3 WA messages
    assert wa_send.await_count == 3
    host_calls = [c.args for c in wa_send.call_args_list[:2]]
    assert {c[0] for c in host_calls} == {"+39 3392937505", "+39 3666820068"}
    assert "b-cancel-1" in host_calls[0][1]
    assert "20 giugno 2026" in host_calls[0][1]

    guest_phone, guest_msg = wa_send.call_args_list[2].args
    assert guest_phone == "393331234567"
    assert "7 giorni prima" in guest_msg
    assert "Maria e Armando" in guest_msg


def test_host_handoff_convention_skips_booking_lookup_and_notifies_hosts(mocker, isolated_env):
    bnb_api, wa_send = isolated_env
    mocker.patch("core.main.get_ai_response", return_value=(
        'Perfetto. {"intent": "host_handoff", "reason": "convention", '
        '"details": "Convenzione militare", "lang": "it"}'
    ))

    resp = _post_message_from("393331234567", "Ho la convenzione militare, vorrei uno sconto")
    assert resp.status_code == 200

    bnb_api.find_bookings_by_phone.assert_not_awaited()
    assert wa_send.await_count == 3
    assert "Amici / Convenzione" in wa_send.call_args_list[0].args[1]
    assert "Maria e Armando" in wa_send.call_args_list[2].args[1]


def test_booking_event_confirmed_whatsapp_notifies_guest_and_hosts(mocker, isolated_env):
    _, wa_send = isolated_env
    mocker.patch("core.main.INTERNAL_SECRET", "exact-secret")
    payload = {
        "event": "confirmed",
        "booking": {
            "id": "b-wa-1",
            "locale": "en",
            "channel": "whatsapp",
            "checkIn": "2026-08-05",
            "checkOut": "2026-08-08",
            "guests": 2,
            "guestName": "John Smith",
            "guestPhone": "447700900123",
            "guestEmail": "",
            "payMode": "deposit",
            "totalCents": 40000,
            "amountDueNowCents": 12000,
        },
    }
    resp = client.post(
        "/internal/booking-event",
        json=payload,
        headers={"X-Internal-Secret": "exact-secret"},
    )
    assert resp.status_code == 200
    assert resp.json() == {"ok": True, "event": "confirmed", "guest_notified": True, "hosts_notified": 2}

    assert wa_send.await_count == 3
    guest_call = wa_send.call_args_list[0].args
    assert guest_call[0] == "447700900123"
    assert "Booking confirmed" in guest_call[1]
    assert "5 August 2026" in guest_call[1]
    assert "€120" in guest_call[1] and "€280" in guest_call[1]

    host_msg = wa_send.call_args_list[1].args[1]
    assert "WhatsApp" in host_msg
    assert "John Smith" in host_msg
    assert "+447700900123" in host_msg
    assert "Acconto 30%" in host_msg
    assert "Saldo all'arrivo: €280" in host_msg


def test_booking_event_confirmed_web_notifies_only_hosts(mocker, isolated_env):
    _, wa_send = isolated_env
    mocker.patch("core.main.INTERNAL_SECRET", "exact-secret")
    payload = {
        "event": "confirmed",
        "booking": {
            "id": "b-web-1",
            "locale": "it",
            "channel": "web",
            "checkIn": "2026-08-10",
            "checkOut": "2026-08-12",
            "guests": 2,
            "guestName": "Giulia Bianchi",
            "guestPhone": "393339999999",
            "guestEmail": "giulia@example.com",
            "payMode": "stripe",
            "totalCents": 30000,
            "amountDueNowCents": 30000,
        },
    }
    resp = client.post(
        "/internal/booking-event",
        json=payload,
        headers={"X-Internal-Secret": "exact-secret"},
    )
    assert resp.status_code == 200
    assert resp.json() == {"ok": True, "event": "confirmed", "guest_notified": False, "hosts_notified": 2}
    assert wa_send.await_count == 2
    assert "Sito web" in wa_send.call_args_list[0].args[1]
    assert "Totale 100%" in wa_send.call_args_list[0].args[1]


def test_booking_event_conflict_refunded_notifies_whatsapp_guest_and_hosts(mocker, isolated_env):
    _, wa_send = isolated_env
    mocker.patch("core.main.INTERNAL_SECRET", "exact-secret")
    payload = {
        "event": "conflict_refunded",
        "booking": {
            "id": "b-conf-1",
            "locale": "it",
            "channel": "whatsapp",
            "checkIn": "2026-08-10",
            "checkOut": "2026-08-12",
            "guests": 2,
            "guestName": "Luca Verdi",
            "guestPhone": "393338888888",
            "guestEmail": "",
            "payMode": "stripe",
            "totalCents": 30000,
            "amountDueNowCents": 30000,
        },
    }
    resp = client.post(
        "/internal/booking-event",
        json=payload,
        headers={"X-Internal-Secret": "exact-secret"},
    )
    assert resp.status_code == 200
    assert resp.json()["guest_notified"] is True
    assert resp.json()["hosts_notified"] == 2
    assert "rimborsato automaticamente" in wa_send.call_args_list[0].args[1]
    assert "rimborso Stripe automatico" in wa_send.call_args_list[1].args[1]


def test_send_reminders_endpoint_uses_bnb_api(mocker, isolated_env):
    bnb_api, wa_send = isolated_env
    mocker.patch("core.main.INTERNAL_SECRET", "exact-secret")
    bnb_api.get_due_reminders.return_value = [{
        "id": "r-1",
        "locale": "fr",
        "checkIn": "2026-09-01",
        "checkOut": "2026-09-04",
        "guestName": "Claire",
        "guestPhone": "33612345678",
    }]
    resp = client.post("/internal/send-reminders", headers={"X-Internal-Secret": "exact-secret"})
    assert resp.status_code == 200
    assert resp.json() == {"sent": 1}
    bnb_api.mark_reminder_sent.assert_awaited_once_with("r-1")
    assert "1 septembre 2026" in wa_send.call_args.args[1]


@pytest.mark.parametrize("path,payload", [
    ("/internal/send-reminders", None),
    ("/internal/reset-guest", {"phone": "393331234567"}),
    ("/internal/booking-event", {"event": "confirmed", "booking": {}}),
])
@pytest.mark.parametrize("server_secret,header_secret", [
    ("", ""),
    ("", "anything"),
    ("topsecret", ""),
    ("topsecret", "top"),
    ("topsecret", "wrongsecret"),
])
def test_internal_endpoints_fail_closed_with_403(mocker, path, payload, server_secret, header_secret):
    mocker.patch("core.main.INTERNAL_SECRET", server_secret)
    headers = {"X-Internal-Secret": header_secret} if header_secret else {}
    resp = client.post(path, json=payload, headers=headers)
    assert resp.status_code == 403


def test_whatsapp_reset_blocked_for_non_host_and_scoped_for_host(mocker, isolated_env):
    _, wa_send = isolated_env
    mocker.patch("core.main.get_ai_response", return_value="Come posso aiutarti?")

    # Guest sends RESET -> treated as normal chat
    resp_guest = _post_message_from("393331234567", "RESET")
    assert resp_guest.status_code == 200
    assert "[SYSTEM]" not in wa_send.call_args.args[1]

    # Host (Maria) sends RESET -> resets only Maria's state
    wa_send.reset_mock()
    resp_host = _post_message_from("393392937505", "RESET")
    assert resp_host.status_code == 200
    assert "[SYSTEM]" in wa_send.call_args.args[1]


def test_llm_error_sends_polite_fallback_instead_of_500(mocker, isolated_env):
    _, wa_send = isolated_env
    mocker.patch("core.main.get_ai_response", side_effect=RuntimeError("LLM timeout"))

    resp = _post_message_from("447700900123", "Hello, is the room available?")
    assert resp.status_code == 200
    wa_send.assert_awaited_once()
    assert "temporary technical issue" in wa_send.call_args.args[1].lower()


def test_booking_event_isolates_guest_and_history_errors_from_host_notify(mocker, isolated_env):
    _, wa_send = isolated_env
    mocker.patch("core.main.INTERNAL_SECRET", "exact-secret")
    payload = {
        "event": "confirmed",
        "booking": {
            "id": "b-iso-1",
            "locale": "it",
            "channel": "whatsapp",
            "checkIn": "2026-08-05",
            "checkOut": "2026-08-08",
            "guests": 2,
            "guestName": "Mario Rossi",
            "guestPhone": "393331234567",
            "guestEmail": "",
            "payMode": "stripe",
            "totalCents": 30000,
            "amountDueNowCents": 30000,
        },
    }

    # Case 1: guest WA fails, 1st host succeeds, 2nd host fails
    wa_send.side_effect = [RuntimeError("guest failed"), None, RuntimeError("host 2 failed")]
    resp = client.post("/internal/booking-event", json=payload, headers={"X-Internal-Secret": "exact-secret"})
    assert resp.status_code == 200
    assert resp.json() == {"ok": True, "event": "confirmed", "guest_notified": False, "hosts_notified": 1}

    # Case 2: guest WA succeeds, HISTORY.add fails -> guest_notified True and both hosts notified
    wa_send.side_effect = None
    mocker.patch("core.main.HISTORY.add", side_effect=RuntimeError("redis down"))
    resp2 = client.post("/internal/booking-event", json=payload, headers={"X-Internal-Secret": "exact-secret"})
    assert resp2.status_code == 200
    assert resp2.json() == {"ok": True, "event": "confirmed", "guest_notified": True, "hosts_notified": 2}


def test_notify_hosts_uses_meta_template_when_configured(mocker, isolated_env, monkeypatch):
    _, wa_send = isolated_env
    monkeypatch.setenv("WA_TEMPLATE_HOST_NOTIFY", "host_booking_alert")
    mocker.patch("core.main.INTERNAL_SECRET", "exact-secret")
    wa_tmpl = mocker.patch("core.main.WA.send_template", new_callable=mocker.AsyncMock)

    payload = {
        "event": "confirmed",
        "booking": {
            "id": "b-tmpl-1",
            "locale": "it",
            "channel": "web",
            "checkIn": "2026-08-10",
            "checkOut": "2026-08-12",
            "guests": 2,
            "guestName": "Giulia Bianchi",
            "guestPhone": "393339999999",
            "guestEmail": "giulia@example.com",
            "payMode": "stripe",
            "totalCents": 30000,
            "amountDueNowCents": 30000,
        },
    }
    resp = client.post("/internal/booking-event", json=payload, headers={"X-Internal-Secret": "exact-secret"})
    assert resp.status_code == 200
    assert resp.json()["hosts_notified"] == 2
    assert wa_tmpl.await_count == 2
    assert wa_send.await_count == 0
    first_call = wa_tmpl.call_args_list[0]
    assert first_call.args[1] == "host_booking_alert"
    assert "\n" not in first_call.kwargs["body_params"][0]


def test_send_reminders_skips_when_anti_overlap_lock_is_held(mocker, isolated_env):
    import time as time_mod

    bnb_api, _ = isolated_env
    mocker.patch("core.main.INTERNAL_SECRET", "exact-secret")
    mocker.patch("core.main._reminder_locks", {"reminders": time_mod.time() + 120})

    resp = client.post("/internal/send-reminders", headers={"X-Internal-Secret": "exact-secret"})
    assert resp.status_code == 200
    assert resp.json() == {"sent": 0, "skipped": True}
    bnb_api.get_due_reminders.assert_not_awaited()


def test_redis_blip_in_webhook_helpers_falls_back_without_500(mocker, isolated_env):
    from redis.exceptions import RedisError

    _, wa_send = isolated_env
    broken_redis = mocker.MagicMock()
    broken_redis.set.side_effect = RedisError("blip")
    broken_redis.get.side_effect = RedisError("blip")
    broken_redis.delete.side_effect = RedisError("blip")
    mocker.patch("core.main._get_redis", return_value=broken_redis)
    mocker.patch("core.main.get_ai_response", return_value="Ciao! Come posso aiutarti?")

    resp = _post_message_from("393331234567", "Ciao, avete disponibilità?")
    assert resp.status_code == 200
    wa_send.assert_awaited_once_with("393331234567", "Ciao! Come posso aiutarti?")


def test_transcribe_audio_strips_mime_type_parameters(mocker):
    from core.transcribe import transcribe_audio

    fake_client = mocker.MagicMock()
    fake_client.audio.transcriptions.create.return_value = mocker.MagicMock(text="ciao")
    mocker.patch("core.transcribe._get_client", return_value=fake_client)

    text = transcribe_audio(b"fake-audio", mime_type="audio/mp4; codecs=mp4a.40.2")
    assert text == "ciao"
    passed_file = fake_client.audio.transcriptions.create.call_args.kwargs["file"]
    assert passed_file.name == "audio.m4a"


def test_lifespan_closes_whatsapp_and_bnb_clients(mocker):
    wa_aclose = mocker.patch("core.main.WA.aclose", new_callable=mocker.AsyncMock)
    bnb_mock = mocker.MagicMock()
    bnb_mock.aclose = mocker.AsyncMock()
    mocker.patch("core.main._bnb_api", bnb_mock)

    with TestClient(app) as tc:
        assert tc.get("/").status_code == 200

    wa_aclose.assert_awaited_once()
    bnb_mock.aclose.assert_awaited_once()


def _post_raw_webhook(payload: dict | bytes):
    body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
    return TestClient(app).post(
        "/webhook",
        content=body,
        headers={"X-Hub-Signature-256": "sha256=ok", "Content-Type": "application/json"},
    )


def test_webhook_wamid_deduplication_in_memory_and_redis(mocker, isolated_env):
    _, wa_send = isolated_env
    mock_ai = mocker.patch("core.main.get_ai_response", return_value="Ciao!")
    payload = {
        "entry": [{"changes": [{"value": {"messages": [
            {"id": "wamid.dup1", "from": "393331234567", "type": "text", "text": {"body": "Ciao"}}
        ]}}]}]
    }

    assert _post_raw_webhook(payload).status_code == 200
    assert _post_raw_webhook(payload).status_code == 200
    assert mock_ai.call_count == 1
    assert wa_send.await_count == 1

    # Redis SET NX EX 86400 path
    fake_redis = mocker.MagicMock()
    fake_redis.set.side_effect = [True, False]
    mocker.patch("core.main._get_redis", return_value=fake_redis)
    from core.main import _claim_wamid

    assert _claim_wamid("wamid.redis1") is True
    assert _claim_wamid("wamid.redis1") is False
    fake_redis.set.assert_any_call("wamid:wamid.redis1", "1", nx=True, ex=86400)


def test_webhook_iterates_all_entries_changes_and_messages(mocker, isolated_env):
    _, wa_send = isolated_env
    mocker.patch("core.main.get_ai_response", side_effect=["R1", "R2", "R3"])
    payload = {
        "entry": [
            {
                "changes": [
                    {"value": {"statuses": [{"status": "delivered"}]}},
                    {
                        "value": {
                            "messages": [
                                {"id": "wamid.m1", "from": "393331111111", "type": "text", "text": {"body": "Uno"}},
                                {"id": "wamid.m2", "from": "393332222222", "type": "text", "text": {"body": "Due"}},
                            ]
                        }
                    },
                ]
            },
            {
                "changes": [
                    {
                        "value": {
                            "messages": [
                                {"id": "wamid.m3", "from": "393333333333", "type": "text", "text": {"body": "Tre"}},
                            ]
                        }
                    }
                ]
            },
        ]
    }

    resp = _post_raw_webhook(payload)
    assert resp.status_code == 200
    assert [c.args for c in wa_send.call_args_list] == [
        ("393331111111", "R1"),
        ("393332222222", "R2"),
        ("393333333333", "R3"),
    ]


def test_webhook_normalizes_phone_and_reset_guest_normalizes_phone(mocker, isolated_env):
    from core import main as main_mod

    _, wa_send = isolated_env
    mocker.patch("core.main.INTERNAL_SECRET", "  exact-secret  ")
    mocker.patch("core.main.get_ai_response", return_value="Ciao!")

    resp = _post_message_from("+39 333 123 4567", "Ciao, avete disponibilità?")
    assert resp.status_code == 200
    # History and language stored under normalized key
    assert len(main_mod.HISTORY.get("393331234567")) == 2
    assert main_mod._get_guest_lang("393331234567") == "it"
    wa_send.assert_awaited_once_with("393331234567", "Ciao!")

    reset_resp = client.post(
        "/internal/reset-guest",
        json={"phone": "+39 333 123 4567"},
        headers={"X-Internal-Secret": "exact-secret"},
    )
    assert reset_resp.status_code == 200
    assert reset_resp.json()["phone"] == "393331234567"
    assert "history" in reset_resp.json()["cleaned"]
    assert main_mod.HISTORY.get("393331234567") == []


def test_webhook_and_reset_guest_invalid_json_returns_400(mocker, isolated_env):
    mocker.patch("core.main.INTERNAL_SECRET", "exact-secret")
    resp_wh = _post_raw_webhook(b"{invalid-json")
    assert resp_wh.status_code == 400

    resp_reset = client.post(
        "/internal/reset-guest",
        content=b"{invalid-json",
        headers={"X-Internal-Secret": "exact-secret", "Content-Type": "application/json"},
    )
    assert resp_reset.status_code == 400


def test_webhook_reaction_ignored_silently(mocker, isolated_env):
    _, wa_send = isolated_env
    mock_ai = mocker.patch("core.main.get_ai_response")
    payload = {
        "entry": [{"changes": [{"value": {"messages": [
            {"id": "wamid.react1", "from": "393331234567", "type": "reaction", "reaction": {"emoji": "👍"}}
        ]}}]}]
    }

    resp = _post_raw_webhook(payload)
    assert resp.status_code == 200
    wa_send.assert_not_awaited()
    mock_ai.assert_not_called()


def test_message_lock_uuid_token_prevents_releasing_newer_lock_and_skips_history_append(mocker, isolated_env):
    import time as time_mod
    from core import main as main_mod

    # Slow worker holding old token cannot release a newer lock
    tok1 = main_mod._acquire_message_lock("393331234567", ttl=1)
    assert tok1
    main_mod._message_locks["393331234567"] = (tok1, time_mod.time() - 1)
    tok2 = main_mod._acquire_message_lock("393331234567", ttl=15)
    assert tok2 and tok2 != tok1
    main_mod._release_message_lock("393331234567", tok1)
    assert main_mod._message_locks["393331234567"][0] == tok2

    # Locked request does NOT append a non-atomic user turn to HISTORY
    resp = _post_message_from("393331234567", "Messaggio durante lock")
    assert resp.status_code == 200
    assert main_mod.HISTORY.get("393331234567") == []

    # Release with correct token clears lock
    main_mod._release_message_lock("393331234567", tok2)
    assert "393331234567" not in main_mod._message_locks

    # Redis release uses atomic Lua eval with token
    fake_redis = mocker.MagicMock()
    fake_redis.set.return_value = True
    mocker.patch("core.main._get_redis", return_value=fake_redis)
    rtok = main_mod._acquire_message_lock("393339999999", ttl=15)
    main_mod._release_message_lock("393339999999", rtok)
    fake_redis.eval.assert_called_once_with(main_mod._RELEASE_LOCK_LUA, 1, "msg_lock:393339999999", rtok)


def test_in_memory_fallback_ttl_and_bounded_eviction(mocker, isolated_env):
    import time as time_mod
    from core import main as main_mod

    now = time_mod.time()
    store = {"old": ("a", now - 10), "live1": ("b", now + 60), "live2": ("c", now + 60)}
    main_mod._prune_ttl_map(store, now, max_entries=2)
    assert "old" not in store
    assert len(store) == 1

    main_mod._pending_previews["393331234567"] = ({"checkin": "2026-06-10"}, now - 1)
    assert main_mod._get_pending_preview("393331234567") is None


def test_infer_pay_mode_handles_percent_signs():
    from core.main import _infer_pay_mode

    assert _infer_pay_mode("30%") == "deposit"
    assert _infer_pay_mode("Scelgo il 30 %.") == "deposit"
    assert _infer_pay_mode("100%") == "stripe"
    assert _infer_pay_mode("Pago 100%!") == "stripe"
    assert _infer_pay_mode("130%") is None


def test_preview_does_not_inject_system_note_into_history_and_format_recap_is_keyerror_safe(mocker, isolated_env):
    from core import main as main_mod

    bnb_api, _ = isolated_env
    bnb_api.get_quote.return_value = {
        "ok": True, "nights": 2, "guests": 2, "baseCents": 24000, "discountCents": 0,
        "cleaningCents": 2500, "taxCents": 2400, "totalCents": 28900, "depositCents": 8670,
    }
    mock_ai = mocker.patch("core.main.get_ai_response", return_value=(
        'Verifico. {"intent": "booking_preview", "checkin": "2026-06-10", '
        '"checkout": "2026-06-12", "guests": 2, "user_name": "Mario Rossi", "lang": "it"}'
    ))

    assert _post_message_from("393331234567", "Prenota 10-12 giugno").status_code == 200
    hist = main_mod.HISTORY.get("393331234567")
    assert all("[SYSTEM NOTE" not in m["content"] for m in hist)

    # Next turn passes pending_preview to get_ai_response
    mock_ai.return_value = "Perfetto!"
    assert _post_message_from("393331234567", "Ok grazie").status_code == 200
    assert mock_ai.call_args.kwargs["pending_preview"]["checkin"] == "2026-06-10"

    # _format_preview_recap does not raise KeyError when checkin/checkout missing
    recap = main_mod._format_preview_recap({}, {"nights": 2, "guests": 2, "baseCents": 20000, "totalCents": 20000, "depositCents": 6000}, "it")
    assert "*Riepilogo soggiorno*" in recap


def test_preview_allows_missing_name_and_checkout_asks_name_and_requotes_on_mismatch(mocker, isolated_env):
    from core.main import _save_pending_preview

    bnb_api, wa_send = isolated_env
    bnb_api.get_quote.return_value = {
        "ok": True, "nights": 3, "guests": 2, "baseCents": 36000, "discountCents": 0,
        "cleaningCents": 2500, "taxCents": 3600, "totalCents": 42100, "depositCents": 12630,
    }

    # Missing user_name in booking_preview -> sends quote immediately without blocking for name
    mocker.patch("core.main.get_ai_response", return_value=(
        'Ok. {"intent": "booking_preview", "checkin": "2026-06-10", '
        '"checkout": "2026-06-13", "guests": 2, "lang": "it"}'
    ))
    assert _post_message_from("393331234567", "Vorrei dal 10 al 13 giugno").status_code == 200
    bnb_api.get_quote.assert_awaited_once_with("2026-06-10", "2026-06-13", 2)
    recap = wa_send.reply_buttons.call_args.args[1]
    assert "€421" in recap
    assert "Intestatario" not in recap

    # Checkout params differ from saved preview -> re-quotes and sends preview without creating booking
    wa_send.reset_mock()
    wa_send.reply_buttons.reset_mock()
    bnb_api.get_quote.reset_mock()
    _save_pending_preview("393331234567", {
        "checkin": "2026-06-10", "checkout": "2026-06-12", "guests": 2, "user_name": "Mario Rossi", "lang": "it"
    })
    mocker.patch("core.main.get_ai_response", return_value=(
        'Ok. {"intent": "booking_checkout", "checkin": "2026-06-10", '
        '"checkout": "2026-06-13", "guests": 2, "user_name": "Mario Rossi", "pay_mode": "deposit", "lang": "it"}'
    ))
    assert _post_message_from("393331234567", "Facciamo fino al 13 con acconto 30%").status_code == 200
    bnb_api.create_booking.assert_not_awaited()
    bnb_api.get_quote.assert_awaited_once_with("2026-06-10", "2026-06-13", 2)
    assert "13 giugno 2026" in wa_send.reply_buttons.call_args.args[1]


def test_host_handoff_multiple_bookings_lists_all_to_guest(mocker, isolated_env):
    bnb_api, wa_send = isolated_env
    bnb_api.find_bookings_by_phone.return_value = [
        {"id": "b-1", "checkIn": "2026-06-20", "checkOut": "2026-06-23", "guests": 2, "guestName": "Mario Rossi", "payMode": "deposit", "totalCents": 42100},
        {"id": "b-2", "checkIn": "2026-07-10", "checkOut": "2026-07-14", "guests": 2, "guestName": "Mario Rossi", "payMode": "stripe", "totalCents": 55000},
    ]
    mocker.patch("core.main.get_ai_response", return_value=(
        'Avviso gli host. {"intent": "host_handoff", "reason": "modification", '
        '"details": "Modifica date", "lang": "it"}'
    ))

    resp = _post_message_from("393331234567", "Vorrei modificare la prenotazione")
    assert resp.status_code == 200
    guest_msg = wa_send.call_args_list[-1].args[1]
    assert "2 prenotazioni confermate" in guest_msg
    assert "20 giugno 2026" in guest_msg
    assert "10 luglio 2026" in guest_msg


def test_audio_log_redacts_transcript_and_masks_phone(mocker, isolated_env, caplog):
    import logging

    _, _ = isolated_env
    mocker.patch("core.main.WA.download_media", new_callable=mocker.AsyncMock, return_value=(b"ogg", "audio/ogg"))
    mocker.patch("core.main.transcribe_audio", return_value="Secret private audio transcript text")
    mocker.patch("core.main.get_ai_response", return_value="Capito!")

    payload = {
        "entry": [{"changes": [{"value": {"messages": [
            {"id": "wamid.aud1", "from": "393331234567", "type": "audio", "audio": {"id": "media-1"}}
        ]}}]}]
    }
    with caplog.at_level(logging.INFO, logger="core.main"):
        resp = _post_raw_webhook(payload)
    assert resp.status_code == 200
    assert "Secret private audio transcript" not in caplog.text
    assert "393331234567" not in caplog.text
    assert "***4567" in caplog.text


def test_format_quote_error_handles_err_range_and_err_max():
    from core.main import _format_quote_error

    for lang in ("it", "en", "es", "fr", "de"):
        msg_range = _format_quote_error("errRange", lang)
        msg_max = _format_quote_error("errMax", lang)
        msg_server = _format_quote_error("errServer", lang)
        assert msg_range != msg_server
        assert msg_max != msg_server
        assert "365" in msg_max


def test_checkout_reuses_preview_name_when_llm_emits_placeholder(mocker, isolated_env):
    from core.main import _save_pending_preview

    bnb_api, _ = isolated_env
    bnb_api.create_booking.return_value = {
        "ok": True,
        "bookingId": "b-99",
        "checkoutUrl": "https://checkout.stripe.com/pay/cs_99",
        "totalCents": 28900,
        "amountDueNowCents": 8670,
    }
    _save_pending_preview("393331234567", {
        "checkin": "2026-06-10", "checkout": "2026-06-12", "guests": 2, "user_name": "Mario Rossi", "lang": "it"
    })
    mocker.patch("core.main.get_ai_response", return_value=(
        'Procedo. {"intent": "booking_checkout", "checkin": "2026-06-10", '
        '"checkout": "2026-06-12", "guests": 2, "user_name": "Ospite", "pay_mode": "deposit", "lang": "it"}'
    ))

    resp = _post_message_from("393331234567", "Pago acconto 30%")
    assert resp.status_code == 200
    bnb_api.create_booking.assert_awaited_once()
    assert bnb_api.create_booking.call_args.kwargs["name"] == "Mario Rossi"


def _post_button_reply(phone: str, button_id: str, title: str):
    payload = {
        "entry": [{"changes": [{"value": {"messages": [
            {
                "from": phone,
                "type": "interactive",
                "interactive": {
                    "type": "button_reply",
                    "button_reply": {"id": button_id, "title": title},
                },
            }
        ]}}]}]
    }
    return _post_raw_webhook(payload)


def test_quote_without_name_then_button_tap_then_name_creates_checkout(mocker, isolated_env):
    from core.main import _get_pending_preview

    bnb_api, wa_send = isolated_env
    bnb_api.get_quote.return_value = {
        "ok": True, "nights": 2, "guests": 2, "baseCents": 27000, "discountCents": 0,
        "cleaningCents": 2500, "taxCents": 2400, "totalCents": 31900, "depositCents": 9570,
    }
    bnb_api.create_booking.return_value = {
        "ok": True, "bookingId": "b-maria", "checkoutUrl": "https://checkout.stripe.com/pay/cs_maria",
        "totalCents": 31900, "amountDueNowCents": 9570,
    }

    # Step 1: Guest asks cost without giving name -> immediate quote with reply buttons
    mock_ai = mocker.patch("core.main.get_ai_response", return_value=(
        'Calcolo subito. {"intent": "booking_preview", "checkin": "2027-01-10", '
        '"checkout": "2027-01-12", "guests": 2, "lang": "it"}'
    ))
    assert _post_message_from("393392937505", "Il costo dal 10 al 12 gennaio per 2?").status_code == 200
    wa_send.reply_buttons.assert_awaited_once()
    assert "€319" in wa_send.reply_buttons.call_args.args[1]

    # Step 2: Guest taps "Acconto" button -> skips LLM, saves pay_mode, asks for full name
    mock_ai.reset_mock()
    assert _post_button_reply("393392937505", "pay_deposit", "Acconto (€95.70)").status_code == 200
    mock_ai.assert_not_called()
    assert _get_pending_preview("393392937505")["pay_mode"] == "deposit"
    assert "nome e cognome" in wa_send.call_args.args[1].lower()
    bnb_api.create_booking.assert_not_awaited()

    # Step 3: Guest replies with full name (even if LLM emits booking_preview again, server promotes to checkout)
    mock_ai.return_value = (
        'Perfetto! {"intent": "booking_preview", "checkin": "2027-01-10", '
        '"checkout": "2027-01-12", "guests": 2, "user_name": "Maria Coppeta", "lang": "it"}'
    )
    assert _post_message_from("393392937505", "Maria Coppeta").status_code == 200
    bnb_api.create_booking.assert_awaited_once_with(
        checkin="2027-01-10",
        checkout="2027-01-12",
        guests=2,
        name="Maria Coppeta",
        guest_phone="393392937505",
        pay_mode="deposit",
        locale="it",
        email=None,
    )
    wa_send.cta_url.assert_awaited_once()
    assert wa_send.cta_url.call_args.args[3] == "https://checkout.stripe.com/pay/cs_maria"


def test_interactive_button_fast_path_skips_llm_when_name_known(mocker, isolated_env):
    from core.main import _save_pending_preview

    bnb_api, wa_send = isolated_env
    _save_pending_preview("393331234567", {
        "checkin": "2027-01-10", "checkout": "2027-01-12", "guests": 2,
        "user_name": "Maria Coppeta", "lang": "it",
    })
    bnb_api.create_booking.return_value = {
        "ok": True, "bookingId": "b-fast", "checkoutUrl": "https://checkout.stripe.com/pay/cs_fast",
        "totalCents": 31900, "amountDueNowCents": 31900,
    }
    mock_ai = mocker.patch("core.main.get_ai_response")

    assert _post_button_reply("393331234567", "pay_full", "Totale (€319)").status_code == 200
    mock_ai.assert_not_called()
    bnb_api.create_booking.assert_awaited_once()
    assert bnb_api.create_booking.call_args.kwargs["pay_mode"] == "stripe"
    assert wa_send.cta_url.call_args.args[3] == "https://checkout.stripe.com/pay/cs_fast"


def test_interactive_send_failure_falls_back_to_plain_text(mocker, isolated_env):
    from core.main import _save_pending_preview

    bnb_api, wa_send = isolated_env
    wa_send.reply_buttons.side_effect = RuntimeError("interactive rejected")
    wa_send.cta_url.side_effect = RuntimeError("cta rejected")
    bnb_api.get_quote.return_value = {
        "ok": True, "nights": 2, "guests": 2, "baseCents": 27000, "discountCents": 0,
        "cleaningCents": 2500, "taxCents": 2400, "totalCents": 31900, "depositCents": 9570,
    }
    bnb_api.create_booking.return_value = {
        "ok": True, "bookingId": "b-fb", "checkoutUrl": "https://checkout.stripe.com/pay/cs_fb",
        "totalCents": 31900, "amountDueNowCents": 9570,
    }
    mocker.patch("core.main.get_ai_response", return_value=(
        'Ok. {"intent": "booking_preview", "checkin": "2027-01-10", '
        '"checkout": "2027-01-12", "guests": 2, "user_name": "Maria Coppeta", "lang": "it"}'
    ))
    assert _post_message_from("393331234567", "Preventivo").status_code == 200
    assert "€319" in wa_send.call_args.args[1]

    wa_send.reset_mock()
    _save_pending_preview("393331234567", {
        "checkin": "2027-01-10", "checkout": "2027-01-12", "guests": 2,
        "user_name": "Maria Coppeta", "lang": "it",
    })
    assert _post_button_reply("393331234567", "pay_deposit", "Acconto").status_code == 200
    assert "https://checkout.stripe.com/pay/cs_fb" in wa_send.call_args.args[1]


def test_plain_ai_reply_sanitizes_markdown_for_whatsapp(mocker, isolated_env):
    _, wa_send = isolated_env
    mocker.patch(
        "core.main.get_ai_response",
        return_value="Le date **9 gennaio** sono occupate:\n* dal 10 gennaio in poi",
    )
    assert _post_message_from("393331234567", "Ciao").status_code == 200
    sent = wa_send.call_args.args[1]
    assert "**" not in sent
    assert "*9 gennaio*" in sent
    assert "• dal 10 gennaio in poi" in sent


@pytest.mark.asyncio
async def test_message_debounce_batches_rapid_burst_into_single_llm_turn(mocker, isolated_env):
    import asyncio
    from core import main as main_mod

    _, wa_send = isolated_env
    mocker.patch("core.main.DEBOUNCE_SECONDS", 0.05)
    mock_ai = mocker.patch("core.main.get_ai_response", return_value="Perfetto, per che data di check-in?")

    msgs = [
        {"id": "wamid.b1", "from": "393331234567", "type": "text", "text": {"body": "Ciao"}},
        {"id": "wamid.b2", "from": "393331234567", "type": "text", "text": {"body": "Prenota camera"}},
        {"id": "wamid.b3", "from": "393331234567", "type": "text", "text": {"body": "2 notti"}},
    ]

    async def send_delayed(msg, delay):
        await asyncio.sleep(delay)
        await main_mod._handle_incoming_message(msg)

    await asyncio.gather(
        send_delayed(msgs[0], 0.0),
        send_delayed(msgs[1], 0.015),
        send_delayed(msgs[2], 0.03),
    )

    assert mock_ai.call_count == 1
    assert mock_ai.call_args.kwargs["user_message"] == "Ciao\nPrenota camera\n2 notti"
    wa_send.assert_awaited_once_with("393331234567", "Perfetto, per che data di check-in?")


@pytest.mark.asyncio
async def test_debounce_drains_message_arriving_while_lock_is_held(mocker, isolated_env):
    import asyncio
    from core import main as main_mod

    _, wa_send = isolated_env
    mocker.patch("core.main.DEBOUNCE_SECONDS", 0.03)
    in_first_call = asyncio.Event()
    release_first_call = asyncio.Event()
    received_inputs: list[str] = []

    async def slow_process(phone: str, text: str, *, button_id=None):
        received_inputs.append(text)
        if len(received_inputs) == 1:
            in_first_call.set()
            await release_first_call.wait()

    mocker.patch("core.main._process_message", side_effect=slow_process)

    first = asyncio.create_task(main_mod._handle_incoming_message(
        {"id": "wamid.l1", "from": "393331234567", "type": "text", "text": {"body": "Primo"}}
    ))
    await in_first_call.wait()

    # Second message arrives and finishes debounce while first still holds msg_lock
    second = asyncio.create_task(main_mod._handle_incoming_message(
        {"id": "wamid.l2", "from": "393331234567", "type": "text", "text": {"body": "Secondo durante lock"}}
    ))
    await second  # returns without dropping the buffered message

    release_first_call.set()
    await first

    assert received_inputs == ["Primo", "Secondo durante lock"]
    wa_send.assert_not_awaited()


@pytest.mark.asyncio
async def test_debounce_falls_back_to_memory_when_redis_errors(mocker, isolated_env):
    from redis.exceptions import RedisError
    from core import main as main_mod

    _, wa_send = isolated_env
    mocker.patch("core.main.DEBOUNCE_SECONDS", 0.01)
    broken_redis = mocker.MagicMock()
    broken_redis.set.side_effect = RedisError("down")
    broken_redis.get.side_effect = RedisError("down")
    broken_redis.eval.side_effect = RedisError("down")
    mocker.patch("core.main._get_redis", return_value=broken_redis)
    mocker.patch("core.main.get_ai_response", return_value="Ricevuto!")

    await main_mod._handle_incoming_message(
        {"id": "wamid.rf1", "from": "393331234567", "type": "text", "text": {"body": "Ciao con Redis giù"}}
    )
    wa_send.assert_awaited_once_with("393331234567", "Ricevuto!")


def test_interactive_webhook_handles_expired_preview_and_malformed_payload(mocker, isolated_env):
    _, wa_send = isolated_env
    mock_ai = mocker.patch("core.main.get_ai_response", return_value="Indicami di nuovo le date desiderate.")

    # Tap button when no pending_preview exists -> gracefully falls through to LLM instead of crashing
    resp_expired = _post_button_reply("393331234567", "pay_deposit", "Acconto (€95.70)")
    assert resp_expired.status_code == 200
    assert mock_ai.call_count == 1
    assert wa_send.call_args.args[1] == "Indicami di nuovo le date desiderate."

    # Malformed empty interactive payload -> 200 OK, ignored silently
    mock_ai.reset_mock()
    wa_send.reset_mock()
    malformed = {
        "entry": [{"changes": [{"value": {"messages": [
            {"from": "393331234567", "type": "interactive", "interactive": {}}
        ]}}]}]
    }
    assert _post_raw_webhook(malformed).status_code == 200
    mock_ai.assert_not_called()
    wa_send.assert_not_awaited()


def test_payment_and_cta_button_labels_respect_meta_20_char_limit_across_languages():
    from core.main import _checkout_cta_parts, _payment_reply_buttons

    for lang in ("it", "en", "es", "fr", "de"):
        for total_c, dep_c in [(31900, 9570), (1234567, 370370)]:
            buttons = _payment_reply_buttons(lang, total_cents=total_c, deposit_cents=dep_c)
            assert [b[0] for b in buttons] == ["pay_deposit", "pay_full"]
            assert all(1 <= len(b[1]) <= 20 for b in buttons)
            for mode in ("deposit", "stripe"):
                body, label = _checkout_cta_parts(total_c, dep_c if mode == "deposit" else total_c, mode, lang)
                assert body
                assert 1 <= len(label) <= 20



