import hashlib
import hmac
import json
import httpx
import pytest

from core.whatsapp import (
    MAX_INTERACTIVE_BODY_LENGTH,
    MAX_MEDIA_BYTES,
    MAX_TEXT_LENGTH,
    WhatsAppClient,
    format_whatsapp_text,
    validate_webhook_signature,
)

SECRET = "test_app_secret"
BODY = b'{"test": "data"}'


def _make_sig(body: bytes, secret: str) -> str:
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def test_valid_signature():
    sig = _make_sig(BODY, SECRET)
    assert validate_webhook_signature(BODY, sig, SECRET) is True


def test_invalid_signature():
    assert validate_webhook_signature(BODY, "sha256=invalid", SECRET) is False


def test_missing_sha256_prefix():
    assert validate_webhook_signature(BODY, "invalidsig", SECRET) is False


def test_empty_app_secret_fails_closed():
    sig = _make_sig(BODY, "")
    assert validate_webhook_signature(BODY, sig, "") is False


@pytest.mark.asyncio
async def test_client_send_calls_api(httpx_mock):
    httpx_mock.add_response(url="https://graph.facebook.com/v22.0/123/messages", json={"messages": [{"id": "msg_id"}]})
    client = WhatsAppClient(phone_number_id="123", access_token="token")
    await client.send_text("54911111111", "hola")
    await client.aclose()


@pytest.mark.asyncio
async def test_send_text_raises_on_non_2xx(httpx_mock):
    httpx_mock.add_response(
        url="https://graph.facebook.com/v22.0/123/messages",
        status_code=400,
        json={"error": {"code": 131047, "message": "Re-engagement message"}},
    )
    client = WhatsAppClient(phone_number_id="123", access_token="token")
    with pytest.raises(httpx.HTTPStatusError):
        await client.send_text("393331234567", "ciao")
    await client.aclose()


@pytest.mark.asyncio
async def test_send_text_splits_messages_over_4096_chars(httpx_mock):
    httpx_mock.add_response(
        url="https://graph.facebook.com/v22.0/123/messages",
        json={"messages": [{"id": "m1"}]},
    )
    client = WhatsAppClient(phone_number_id="123", access_token="token")
    long_text = ("Paragrafo lungo di prova. " * 220).strip()
    assert len(long_text) > MAX_TEXT_LENGTH

    await client.send_text("393331234567", long_text)
    await client.aclose()

    reqs = httpx_mock.get_requests()
    assert len(reqs) >= 2
    bodies = [json.loads(r.content)["text"]["body"] for r in reqs]
    assert all(len(b) <= MAX_TEXT_LENGTH for b in bodies)
    assert " ".join(bodies) == long_text


@pytest.mark.asyncio
async def test_send_template_posts_meta_payload_and_raises_on_error(httpx_mock):
    httpx_mock.add_response(
        url="https://graph.facebook.com/v22.0/123/messages",
        json={"messages": [{"id": "tmpl_1"}]},
    )
    client = WhatsAppClient(phone_number_id="123", access_token="token")
    await client.send_template("393331234567", "checkin_reminder", "it", ["Mario", "10 giugno 2026"])

    req = httpx_mock.get_request()
    payload = json.loads(req.content)
    assert payload == {
        "messaging_product": "whatsapp",
        "to": "393331234567",
        "type": "template",
        "template": {
            "name": "checkin_reminder",
            "language": {"code": "it"},
            "components": [
                {
                    "type": "body",
                    "parameters": [
                        {"type": "text", "text": "Mario"},
                        {"type": "text", "text": "10 giugno 2026"},
                    ],
                }
            ],
        },
    }

    httpx_mock.add_response(
        url="https://graph.facebook.com/v22.0/123/messages",
        status_code=500,
        text="Internal error",
    )
    with pytest.raises(httpx.HTTPStatusError):
        await client.send_template("393331234567", "checkin_reminder", "it", [])
    await client.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_id", ["", "../etc/passwd", "123/456", "abc?foo=bar", "id with space"])
async def test_download_media_rejects_invalid_media_id(bad_id):
    client = WhatsAppClient(phone_number_id="123", access_token="token")
    with pytest.raises(ValueError, match="media_id"):
        await client.download_media(bad_id)
    await client.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_url", [
    "http://lookaside.fbsbx.com/media/1",
    "https://evil.example.com/media/1",
    "https://notfbsbx.com/media/1",
    "https://fbsbx.com.evil.com/media/1",
])
async def test_download_media_rejects_disallowed_url_without_leaking_token(httpx_mock, bad_url):
    httpx_mock.add_response(
        url="https://graph.facebook.com/v22.0/media_123",
        json={"url": bad_url, "mime_type": "audio/ogg"},
    )
    client = WhatsAppClient(phone_number_id="123", access_token="super-secret-token")
    with pytest.raises(ValueError, match="Disallowed"):
        await client.download_media("media_123")
    await client.aclose()
    assert len(httpx_mock.get_requests()) == 1


@pytest.mark.asyncio
async def test_download_media_enforces_size_limit_and_succeeds_for_valid_meta_host(httpx_mock, monkeypatch):
    download_url = "https://lookaside.fbsbx.com/whatsapp_business/attachments/?mid=1"
    httpx_mock.add_response(
        url="https://graph.facebook.com/v22.0/media_ok",
        json={"url": download_url, "mime_type": "audio/mp4; codecs=mp4a.40.2"},
    )
    httpx_mock.add_response(url=download_url, content=b"audio-bytes")
    client = WhatsAppClient(phone_number_id="123", access_token="token")
    content, mime = await client.download_media("media_ok")
    assert content == b"audio-bytes"
    assert mime == "audio/mp4; codecs=mp4a.40.2"

    # Rejects oversized Content-Length before reading body
    httpx_mock.add_response(
        url="https://graph.facebook.com/v22.0/media_big",
        json={"url": download_url, "mime_type": "audio/ogg"},
    )
    httpx_mock.add_response(
        url=download_url,
        headers={"Content-Length": str(MAX_MEDIA_BYTES + 1)},
        content=b"x",
    )
    with pytest.raises(ValueError, match="max size"):
        await client.download_media("media_big")

    # Rejects oversized streamed body even without Content-Length header
    monkeypatch.setattr("core.whatsapp.MAX_MEDIA_BYTES", 8)
    httpx_mock.add_response(
        url="https://graph.facebook.com/v22.0/media_stream_big",
        json={"url": download_url, "mime_type": "audio/ogg"},
    )
    httpx_mock.add_response(url=download_url, content=b"123456789")
    with pytest.raises(ValueError, match="max size"):
        await client.download_media("media_stream_big")
    await client.aclose()


def test_format_whatsapp_text_normalizes_markdown():
    raw = (
        "### Disponibilità\n"
        "Le date **9 gennaio** non sono libere, ma abbiamo:\n"
        "* dal 10 gennaio in poi\n"
        "* *check-in* alle 15:00\n"
        "```text\nNota\n```"
    )
    out = format_whatsapp_text(raw)
    assert "**" not in out
    assert "###" not in out
    assert "```" not in out
    assert "*Disponibilità*" in out
    assert "*9 gennaio*" in out
    assert "• dal 10 gennaio in poi" in out
    assert "• *check-in* alle 15:00" in out


@pytest.mark.asyncio
async def test_send_reply_buttons_posts_meta_interactive_payload_and_falls_back_on_long_body(httpx_mock):
    httpx_mock.add_response(
        url="https://graph.facebook.com/v22.0/123/messages",
        json={"messages": [{"id": "btn_1"}]},
    )
    client = WhatsAppClient(phone_number_id="123", access_token="token")
    await client.send_reply_buttons(
        "393331234567",
        "Scegli come pagare:",
        [("pay_deposit", "Acconto (€95.70)"), ("pay_full", "Totale (€319)")],
    )
    payload = json.loads(httpx_mock.get_request().content)
    assert payload == {
        "messaging_product": "whatsapp",
        "to": "393331234567",
        "type": "interactive",
        "interactive": {
            "type": "button",
            "body": {"text": "Scegli come pagare:"},
            "action": {
                "buttons": [
                    {"type": "reply", "reply": {"id": "pay_deposit", "title": "Acconto (€95.70)"}},
                    {"type": "reply", "reply": {"id": "pay_full", "title": "Totale (€319)"}},
                ]
            },
        },
    }

    # Long body (> 1024 chars) falls back cleanly to plain text
    httpx_mock.add_response(
        url="https://graph.facebook.com/v22.0/123/messages",
        json={"messages": [{"id": "txt_1"}]},
    )
    long_body = "A" * (MAX_INTERACTIVE_BODY_LENGTH + 10)
    await client.send_reply_buttons("393331234567", long_body, [("pay_deposit", "Acconto")])
    reqs = httpx_mock.get_requests()
    assert json.loads(reqs[-1].content)["type"] == "text"
    await client.aclose()


@pytest.mark.asyncio
async def test_send_cta_url_button_posts_meta_cta_payload(httpx_mock):
    httpx_mock.add_response(
        url="https://graph.facebook.com/v22.0/123/messages",
        json={"messages": [{"id": "cta_1"}]},
    )
    client = WhatsAppClient(phone_number_id="123", access_token="token")
    await client.send_cta_url_button(
        "393331234567",
        "Pagamento pronto.",
        "Paga €95.70",
        "https://checkout.stripe.com/pay/cs_test_123",
    )
    payload = json.loads(httpx_mock.get_request().content)
    assert payload == {
        "messaging_product": "whatsapp",
        "to": "393331234567",
        "type": "interactive",
        "interactive": {
            "type": "cta_url",
            "body": {"text": "Pagamento pronto."},
            "action": {
                "name": "cta_url",
                "parameters": {
                    "display_text": "Paga €95.70",
                    "url": "https://checkout.stripe.com/pay/cs_test_123",
                },
            },
        },
    }
    await client.aclose()


def test_format_whatsapp_text_preserves_valid_whatsapp_markup_and_urls():
    raw = "Conferma _immediata_ per *2 ospiti*: https://example.com/a_b_c?x=1"
    assert format_whatsapp_text(raw) == raw


@pytest.mark.asyncio
async def test_send_cta_url_button_clamps_long_label_and_falls_back_when_body_exceeds_limit(httpx_mock):
    httpx_mock.add_response(
        url="https://graph.facebook.com/v22.0/123/messages",
        json={"messages": [{"id": "cta_clamp"}]},
    )
    client = WhatsAppClient(phone_number_id="123", access_token="token")
    await client.send_cta_url_button(
        "393331234567",
        "Pronto.",
        "Etichetta pulsante decisamente troppo lunga per Meta",
        "https://checkout.stripe.com/pay/cs_1",
    )
    payload = json.loads(httpx_mock.get_request().content)
    assert len(payload["interactive"]["action"]["parameters"]["display_text"]) == 20

    # Body > 1024 chars falls back to plain text preserving the Stripe URL
    httpx_mock.add_response(
        url="https://graph.facebook.com/v22.0/123/messages",
        json={"messages": [{"id": "txt_fb"}]},
    )
    long_body = "B" * (MAX_INTERACTIVE_BODY_LENGTH + 5)
    await client.send_cta_url_button("393331234567", long_body, "Paga", "https://checkout.stripe.com/pay/cs_long")
    fb_payload = json.loads(httpx_mock.get_requests()[-1].content)
    assert fb_payload["type"] == "text"
    assert "https://checkout.stripe.com/pay/cs_long" in fb_payload["text"]["body"]
    await client.aclose()


