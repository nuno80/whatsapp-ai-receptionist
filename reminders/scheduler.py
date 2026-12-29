import logging
import os
import re

from core.bnb_api import format_date_long, normalize_lang

logger = logging.getLogger(__name__)

_REMINDER_TEMPLATES: dict[str, str] = {
    "it": (
        "Ciao{name_part}! Promemoria per il tuo soggiorno al B&B Roma:\n"
        "• Check-in: *{checkin_date}* dalle *{checkin_time}*\n"
        "• Check-out: entro le *{checkout_time}*\n"
        "• Indirizzo: Via Luigi Rizzo 36, Roma (zona Prati)\n\n"
        "Ti aspettiamo! Scrivici pure qui se hai bisogno di indicazioni."
    ),
    "en": (
        "Hi{name_part}! Reminder for your stay at B&B Roma:\n"
        "• Check-in: *{checkin_date}* from *{checkin_time}*\n"
        "• Check-out: by *{checkout_time}*\n"
        "• Address: Via Luigi Rizzo 36, Rome (Prati area)\n\n"
        "We look forward to welcoming you! Let us know here if you need directions."
    ),
    "es": (
        "¡Hola{name_part}! Recordatorio de tu estancia en B&B Roma:\n"
        "• Check-in: *{checkin_date}* a partir de las *{checkin_time}*\n"
        "• Check-out: antes de las *{checkout_time}*\n"
        "• Dirección: Via Luigi Rizzo 36, Roma (zona Prati)\n\n"
        "¡Te esperamos! Escríbenos aquí si necesitas indicaciones."
    ),
    "fr": (
        "Bonjour{name_part} ! Rappel pour votre séjour au B&B Roma :\n"
        "• Check-in : *{checkin_date}* à partir de *{checkin_time}*\n"
        "• Check-out : avant *{checkout_time}*\n"
        "• Adresse : Via Luigi Rizzo 36, Rome (quartier Prati)\n\n"
        "Nous avons hâte de vous accueillir ! Écrivez-nous ici si vous avez besoin d'indications."
    ),
    "de": (
        "Hallo{name_part}! Erinnerung an Ihren Aufenthalt im B&B Roma:\n"
        "• Check-in: *{checkin_date}* ab *{checkin_time}* Uhr\n"
        "• Check-out: bis *{checkout_time}* Uhr\n"
        "• Adresse: Via Luigi Rizzo 36, Rom (Viertel Prati)\n\n"
        "Wir freuen uns auf Sie! Schreiben Sie uns gerne, wenn Sie eine Wegbeschreibung benötigen."
    ),
}


def format_reminder_message(booking: dict, config: dict | None = None) -> str:
    """Format a localized (IT/EN/ES/FR/DE) check-in reminder for a bnb-roma booking."""
    lang = normalize_lang(booking.get("locale"))
    booking_cfg = (config or {}).get("booking", {})
    checkin_time = booking_cfg.get("checkin_time", "15:00")
    checkout_time = booking_cfg.get("checkout_time", "10:00")

    guest_name = (booking.get("guestName") or "").strip()
    name_part = f" {guest_name}" if guest_name else ""
    checkin_date = format_date_long(booking.get("checkIn", ""), lang)

    return _REMINDER_TEMPLATES[lang].format(
        name_part=name_part,
        checkin_date=checkin_date,
        checkin_time=checkin_time,
        checkout_time=checkout_time,
    )


async def send_reminders(config: dict, bnb_api, wa_client) -> int:
    """
    Fetch due bookings from bnb-roma Postgres, send localized WhatsApp reminders
    (via approved Meta template when configured, else send_text fallback),
    and mark each sent booking via mark_reminder_sent only after delivery succeeds.
    """
    reminders_cfg = (config or {}).get("reminders") or {}
    hours_before = reminders_cfg.get("hours_before", 48)
    template_name = (
        os.environ.get("WA_TEMPLATE_REMINDER")
        or reminders_cfg.get("template_name")
        or ""
    ).strip()
    booking_cfg = (config or {}).get("booking") or {}
    checkin_time = booking_cfg.get("checkin_time", "15:00")
    checkout_time = booking_cfg.get("checkout_time", "10:00")

    bookings = await bnb_api.get_due_reminders(hours=hours_before)
    sent = 0

    for booking in bookings:
        phone = (booking.get("guestPhone") or "").strip()
        booking_id = booking.get("id")
        if not phone or not booking_id:
            logger.warning("Skipping reminder with missing phone or id: %s", booking_id)
            continue

        lang = normalize_lang(booking.get("locale"))
        try:
            if template_name:
                raw_name = re.sub(r"\s+", " ", (booking.get("guestName") or "")).strip()[:100]
                guest_name = raw_name or ("Ospite" if lang == "it" else "Guest")
                checkin_date = format_date_long(booking.get("checkIn", ""), lang)
                await wa_client.send_template(
                    phone,
                    template_name,
                    language_code=lang,
                    body_params=[guest_name, checkin_date, checkin_time, checkout_time],
                )
            else:
                msg = format_reminder_message(booking, config)
                await wa_client.send_text(phone, msg)
            await bnb_api.mark_reminder_sent(booking_id)
            sent += 1
            logger.info("Reminder sent to %s for booking %s (lang=%s)", phone, booking_id, booking.get("locale"))
        except Exception as exc:
            logger.error("Failed to send/mark reminder for booking %s: %s", booking_id, exc)

    return sent
