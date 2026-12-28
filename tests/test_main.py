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
    mocker.patch("core.main._guest_langs", {})
    mocker.patch("core.main._pending_previews", {})
    mocker.patch("core.main._message_locks", {})
    mocker.patch("core.main._reminder_locks", {})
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
    wa_send.assert_awaited_once()
    recap = wa_send.call_args.args[1]
    assert "10 luglio 2026" in recap
    assert "17 luglio 2026" in recap
    assert "15:00" in recap and "10:00" in recap
    assert "€840" in recap
    assert "-€84" in recap
    assert "€25" in recap
    assert "€865" in recap
    assert "€259.50" in recap
    assert "30%" in recap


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
    bnb_api, wa_send = isolated_env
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
    sent = wa_send.call_args.args[1]
    assert "https://checkout.stripe.com/pay/cs_test_123" in sent
    assert "€126.30" in sent
    assert "confermata immediatamente" in sent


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
    assert "https://checkout.stripe.com/pay/cs_full" in wa_send.call_args.args[1]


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
    assert "Acconto 30%" in host_msg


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
