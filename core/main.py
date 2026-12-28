import asyncio
import hmac
import json as json_lib
import logging
import os
import re
import time
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import PlainTextResponse
from redis.exceptions import RedisError

from config.loader import load_config
from core.ai import detect_language, extract_intent, get_ai_response, load_knowledge
from core.bnb_api import (
    BnbApiClient,
    BnbApiError,
    SUPPORTED_LANGS,
    compute_free_ranges,
    format_date_long,
    format_eur,
    normalize_lang,
)
from core.history import get_history, get_redis_client
from core.phone import normalize_phone
from core.transcribe import transcribe_audio
from core.whatsapp import WhatsAppClient, validate_webhook_signature
from reminders.scheduler import send_reminders

logger = logging.getLogger(__name__)

CONFIG = load_config()
HISTORY = get_history()

WA = WhatsAppClient(
    phone_number_id=os.environ["WHATSAPP_PHONE_NUMBER_ID"],
    access_token=os.environ["WHATSAPP_ACCESS_TOKEN"],
)
APP_SECRET = os.environ["WHATSAPP_APP_SECRET"]
VERIFY_TOKEN = os.environ["WHATSAPP_VERIFY_TOKEN"]
INTERNAL_SECRET = os.environ.get("INTERNAL_SECRET", "")

_bnb_api: BnbApiClient | None = None

# In-memory fallbacks used when Redis is unavailable or errors out
_message_locks: dict[str, float] = {}
_reminder_locks: dict[str, float] = {}
_guest_langs: dict[str, str] = {}
_pending_previews: dict[str, dict] = {}


def _get_redis():
    return get_redis_client()


def _get_bnb_api() -> BnbApiClient:
    global _bnb_api
    if _bnb_api is None:
        _bnb_api = BnbApiClient(
            base_url=os.environ.get("BNB_API_URL", ""),
            internal_secret=INTERNAL_SECRET or os.environ.get("INTERNAL_SECRET", ""),
        )
    return _bnb_api


def _get_hosts(config: dict) -> list[dict]:
    return config.get("hosts") or config.get("authorized_approvers") or []


def _is_host(phone: str, config: dict) -> bool:
    norm = normalize_phone(phone)
    return any(normalize_phone(h.get("phone", "")) == norm for h in _get_hosts(config))


def _verify_internal_secret(request: Request) -> None:
    """Fail-closed verification for /internal/* endpoints using constant-time comparison."""
    secret = request.headers.get("X-Internal-Secret", "")
    if not INTERNAL_SECRET or not secret or not hmac.compare_digest(secret, INTERNAL_SECRET):
        raise HTTPException(status_code=403)


def _acquire_message_lock(phone: str, ttl: int = 15) -> bool:
    r = _get_redis()
    if r:
        try:
            return bool(r.set(f"msg_lock:{phone}", "1", nx=True, ex=ttl))
        except RedisError as exc:
            logger.warning("Redis message lock acquire failed for %s: %s", phone, exc)
    now = time.time()
    if now < _message_locks.get(phone, 0):
        return False
    _message_locks[phone] = now + ttl
    return True


def _release_message_lock(phone: str) -> None:
    _message_locks.pop(phone, None)
    r = _get_redis()
    if r:
        try:
            r.delete(f"msg_lock:{phone}")
        except RedisError as exc:
            logger.warning("Redis message lock release failed for %s: %s", phone, exc)


def _acquire_reminder_lock(ttl: int = 300) -> bool:
    r = _get_redis()
    if r:
        try:
            return bool(r.set("reminders_lock", "1", nx=True, ex=ttl))
        except RedisError as exc:
            logger.warning("Redis reminder lock acquire failed: %s", exc)
    now = time.time()
    if now < _reminder_locks.get("reminders", 0):
        return False
    _reminder_locks["reminders"] = now + ttl
    return True


def _release_reminder_lock() -> None:
    _reminder_locks.pop("reminders", None)
    r = _get_redis()
    if r:
        try:
            r.delete("reminders_lock")
        except RedisError as exc:
            logger.warning("Redis reminder lock release failed: %s", exc)


def _get_guest_lang(phone: str) -> str | None:
    r = _get_redis()
    if r:
        try:
            lang = r.get(f"guest_lang:{phone}")
            return lang if lang in SUPPORTED_LANGS else None
        except RedisError as exc:
            logger.warning("Redis guest_lang get failed for %s: %s", phone, exc)
    return _guest_langs.get(phone)


def _set_guest_lang(phone: str, lang: str) -> None:
    code = lang.strip().lower()[:2]
    if code not in SUPPORTED_LANGS:
        return
    r = _get_redis()
    if r:
        try:
            r.set(f"guest_lang:{phone}", code)
            return
        except RedisError as exc:
            logger.warning("Redis guest_lang set failed for %s: %s", phone, exc)
    _guest_langs[phone] = code


def _save_pending_preview(phone: str, preview: dict, ttl: int = 900) -> None:
    r = _get_redis()
    if r:
        try:
            r.set(f"pending_preview:{phone}", json_lib.dumps(preview), ex=ttl)
            return
        except RedisError as exc:
            logger.warning("Redis pending_preview set failed for %s: %s", phone, exc)
    _pending_previews[phone] = preview


def _get_pending_preview(phone: str) -> dict | None:
    r = _get_redis()
    if r:
        try:
            raw = r.get(f"pending_preview:{phone}")
            if not raw:
                return None
            return json_lib.loads(raw if isinstance(raw, str) else raw.decode("utf-8"))
        except RedisError as exc:
            logger.warning("Redis pending_preview get failed for %s: %s", phone, exc)
        except (ValueError, TypeError):
            return None
    return _pending_previews.get(phone)


def _delete_pending_preview(phone: str) -> None:
    _pending_previews.pop(phone, None)
    r = _get_redis()
    if r:
        try:
            r.delete(f"pending_preview:{phone}")
        except RedisError as exc:
            logger.warning("Redis pending_preview delete failed for %s: %s", phone, exc)


def _clear_guest_state(phone: str) -> list[str]:
    cleaned: list[str] = []
    if hasattr(HISTORY, "clear") and HISTORY.clear(phone):
        cleaned.append("history")
    elif hasattr(HISTORY, "_store") and HISTORY._store.pop(phone, None) is not None:
        cleaned.append("history")
    r = _get_redis()
    if r:
        try:
            if r.delete(f"history:{phone}") and "history" not in cleaned:
                cleaned.append("history")
            if r.delete(f"guest_lang:{phone}"):
                cleaned.append("guest_lang")
            if r.delete(f"pending_preview:{phone}"):
                cleaned.append("pending_preview")
        except RedisError as exc:
            logger.warning("Redis clear_guest_state failed for %s: %s", phone, exc)
    if _guest_langs.pop(phone, None) is not None and "guest_lang" not in cleaned:
        cleaned.append("guest_lang")
    if _pending_previews.pop(phone, None) is not None and "pending_preview" not in cleaned:
        cleaned.append("pending_preview")
    return cleaned


def _infer_pay_mode(text: str) -> str | None:
    low = (text or "").lower()
    if re.search(r"\b(acconto|30\s*%|deposit|dep[oó]sito|acompte|anzahlung)\b", low):
        return "deposit"
    if re.search(r"\b(totale|intero|100\s*%|full|total|complet|gesamt)\b", low):
        return "stripe"
    return None


def _normalize_pay_mode(raw: str | None) -> str | None:
    val = (raw or "").strip().lower()
    if val in ("stripe", "full", "100%", "totale"):
        return "stripe"
    if val in ("deposit", "30%", "acconto"):
        return "deposit"
    return None


def _format_quote_error(error_key: str, lang: str, min_nights: int | None = None, free_ranges: list[dict] | None = None) -> str:
    code = normalize_lang(lang)
    if error_key == "errPast":
        return {
            "it": "La data di check-in non può essere nel passato. Quali altre date preferisci?",
            "en": "The check-in date cannot be in the past. Which other dates would you prefer?",
            "es": "La fecha de check-in no puede estar en el pasado. ¿Qué otras fechas prefieres?",
            "fr": "La date de check-in ne peut pas être dans le passé. Quelles autres dates préférez-vous ?",
            "de": "Das Check-in-Datum darf nicht in der Vergangenheit liegen. Welche anderen Daten bevorzugen Sie?",
        }[code]
    if error_key == "errMin":
        n = min_nights or 2
        return {
            "it": f"Il soggiorno minimo per questo periodo è di {n} notti.",
            "en": f"The minimum stay for this period is {n} nights.",
            "es": f"La estancia mínima para este periodo es de {n} noches.",
            "fr": f"Le séjour minimum pour cette période est de {n} nuits.",
            "de": f"Der Mindestaufenthalt für diesen Zeitraum beträgt {n} Nächte.",
        }[code]
    if error_key == "errOcc":
        base = {
            "it": "Purtroppo le date richieste non sono disponibili.",
            "en": "Unfortunately, the requested dates are not available.",
            "es": "Lamentablemente, las fechas solicitadas no están disponibles.",
            "fr": "Malheureusement, les dates demandées ne sont pas disponibles.",
            "de": "Leider sind die gewünschten Daten nicht verfügbar.",
        }[code]
        if free_ranges:
            alts = [
                f"{format_date_long(r['start'], code)} – {format_date_long(r['end'], code)}"
                for r in free_ranges[:3]
            ]
            prefix = {
                "it": " Altre date libere: ",
                "en": " Other available dates: ",
                "es": " Otras fechas libres: ",
                "fr": " Autres dates disponibles : ",
                "de": " Andere freie Termine: ",
            }[code]
            return base + prefix + "; ".join(alts) + "."
        return base
    if error_key == "errName":
        return {
            "it": "Per completare la prenotazione mi serve il tuo nome e cognome completo. Come ti chiami?",
            "en": "To complete the booking I need your full name. What is your full name?",
            "es": "Para completar la reserva necesito tu nombre y apellido completos. ¿Cómo te llamas?",
            "fr": "Pour finaliser la réservation, j'ai besoin de votre nom complet. Comment vous appelez-vous ?",
            "de": "Um die Buchung abzuschließen, benötige ich Ihren vollständigen Namen. Wie heißen Sie?",
        }[code]
    return {
        "it": "Si è verificato un problema nel calcolare il preventivo. Puoi riprovare tra poco?",
        "en": "There was an issue calculating the quote. Could you try again shortly?",
        "es": "Hubo un problema al calcular el presupuesto. ¿Puedes intentarlo de nuevo en unos momentos?",
        "fr": "Un problème est survenu lors du calcul du devis. Pouvez-vous réessayer dans un instant ?",
        "de": "Beim Berechnen des Angebots ist ein Fehler aufgetreten. Bitte versuchen Sie es gleich noch einmal.",
    }[code]


def _format_preview_recap(intent: dict, quote: dict, lang: str) -> str:
    code = normalize_lang(lang)
    booking_cfg = CONFIG.get("booking", {})
    ci_time = booking_cfg.get("checkin_time", "15:00")
    co_time = booking_cfg.get("checkout_time", "10:00")
    ci_str = format_date_long(intent["checkin"], code)
    co_str = format_date_long(intent["checkout"], code)
    nights = quote["nights"]
    guests = quote["guests"]
    name = intent.get("user_name", "Ospite")

    base_s = format_eur(quote["baseCents"])
    disc_c = quote.get("discountCents", 0)
    clean_c = quote.get("cleaningCents", 0)
    tax_c = quote.get("taxCents", 0)
    total_s = format_eur(quote["totalCents"])
    dep_s = format_eur(quote["depositCents"])

    labels = {
        "it": ("*Riepilogo soggiorno*", "Check-in", f"dalle {ci_time}", "Check-out", f"entro le {co_time}", "Ospiti", "Intestatario", f"Soggiorno ({nights} notti)", "Sconto soggiorno lungo (≥7 notti)", "Pulizie finali", "Tassa di soggiorno", "Totale", "Acconto 30%", f"Vuoi procedere pagando il *totale ({total_s})* oppure l'*acconto del 30% ({dep_s})* con carta? La conferma è immediata."),
        "en": ("*Stay summary*", "Check-in", f"from {ci_time}", "Check-out", f"by {co_time}", "Guests", "Guest name", f"Stay ({nights} nights)", "Long-stay discount (≥7 nights)", "Cleaning fee", "City tax", "Total", "30% deposit", f"Would you like to pay the *full amount ({total_s})* or the *30% deposit ({dep_s})* by card? Confirmation is instant."),
        "es": ("*Resumen de estancia*", "Check-in", f"desde las {ci_time}", "Check-out", f"antes de las {co_time}", "Huéspedes", "A nombre de", f"Estancia ({nights} noches)", "Descuento estancia larga (≥7 noches)", "Limpieza final", "Tasa turística", "Total", "Depósito 30%", f"¿Prefieres pagar el *total ({total_s})* o el *depósito del 30% ({dep_s})* con tarjeta? La confirmación es inmediata."),
        "fr": ("*Récapitulatif du séjour*", "Check-in", f"à partir de {ci_time}", "Check-out", f"avant {co_time}", "Voyageurs", "Au nom de", f"Séjour ({nights} nuits)", "Remise long séjour (≥7 nuits)", "Frais de ménage", "Taxe de séjour", "Total", "Acompte 30%", f"Souhaitez-vous payer le *montant total ({total_s})* ou l'*acompte de 30% ({dep_s})* par carte ? La confirmation est immédiate."),
        "de": ("*Aufenthaltsübersicht*", "Check-in", f"ab {ci_time} Uhr", "Check-out", f"bis {co_time} Uhr", "Gäste", "Name", f"Aufenthalt ({nights} Nächte)", "Langzeitrabatt (≥7 Nächte)", "Endreinigung", "Kurtaxe", "Gesamt", "Anzahlung 30%", f"Möchten Sie den *Gesamtbetrag ({total_s})* oder die *30% Anzahlung ({dep_s})* per Karte zahlen? Die Bestätigung erfolgt sofort."),
    }[code]

    title, l_ci, t_ci, l_co, t_co, l_g, l_n, l_stay, l_disc, l_clean, l_tax, l_tot, l_dep, cta = labels
    lines = [
        title,
        f"• {l_ci}: {ci_str} ({t_ci})",
        f"• {l_co}: {co_str} ({t_co})",
        f"• {l_g}: {guests} — {l_n}: {name}",
        "",
        f"• {l_stay}: {base_s}",
    ]
    if disc_c > 0:
        lines.append(f"• {l_disc}: -{format_eur(disc_c)}")
    if clean_c > 0:
        lines.append(f"• {l_clean}: {format_eur(clean_c)}")
    if tax_c > 0:
        lines.append(f"• {l_tax}: {format_eur(tax_c)}")
    lines += [
        f"• *{l_tot}: {total_s}*",
        f"• {l_dep}: {dep_s}",
        "",
        cta,
    ]
    return "\n".join(lines)


def _format_checkout_link_msg(checkout_url: str, total_cents: int, due_cents: int, pay_mode: str, lang: str) -> str:
    code = normalize_lang(lang)
    due_s = format_eur(due_cents)
    tot_s = format_eur(total_cents)
    is_dep = pay_mode == "deposit"
    if code == "en":
        mode = f"30% deposit ({due_s} of {tot_s})" if is_dep else f"full amount ({tot_s})"
        return f"Here is your secure Stripe link to pay the {mode}:\n{checkout_url}\n\nYour booking is confirmed immediately as soon as the payment is completed."
    if code == "es":
        mode = f"depósito del 30% ({due_s} de {tot_s})" if is_dep else f"importe total ({tot_s})"
        return f"Aquí tienes tu enlace seguro de Stripe para pagar el {mode}:\n{checkout_url}\n\nTu reserva quedará confirmada de inmediato en cuanto se complete el pago."
    if code == "fr":
        mode = f"l'acompte de 30% ({due_s} sur {tot_s})" if is_dep else f"le montant total ({tot_s})"
        return f"Voici votre lien sécurisé Stripe pour régler {mode} :\n{checkout_url}\n\nVotre réservation est confirmée immédiatement dès le paiement effectué."
    if code == "de":
        mode = f"die 30% Anzahlung ({due_s} von {tot_s})" if is_dep else f"den Gesamtbetrag ({tot_s})"
        return f"Hier ist Ihr sicherer Stripe-Link für {mode}:\n{checkout_url}\n\nIhre Buchung wird sofort nach Abschluss der Zahlung bestätigt."
    mode = f"l'acconto del 30% ({due_s} su {tot_s})" if is_dep else f"il totale ({tot_s})"
    return f"Ecco il link sicuro Stripe per pagare {mode}:\n{checkout_url}\n\nLa prenotazione è confermata immediatamente appena completato il pagamento."


def _format_booking_confirmed_guest(booking: dict) -> str:
    code = normalize_lang(booking.get("locale"))
    booking_cfg = CONFIG.get("booking", {})
    ci_time = booking_cfg.get("checkin_time", "15:00")
    co_time = booking_cfg.get("checkout_time", "10:00")
    free_days = booking_cfg.get("cancellation_policy", {}).get("free_cancellation_days_before", 7)
    ci = format_date_long(booking.get("checkIn", ""), code)
    co = format_date_long(booking.get("checkOut", ""), code)
    total_c = int(booking.get("totalCents", 0))
    paid_c = int(booking.get("amountDueNowCents", total_c))
    rem_c = max(0, total_c - paid_c)
    name = booking.get("guestName", "")
    guests = booking.get("guests", 1)

    if code == "en":
        bal = f"\n• Paid now: {format_eur(paid_c)} (remaining at check-in: {format_eur(rem_c)})" if rem_c > 0 else f"\n• Paid: {format_eur(paid_c)}"
        return (
            f"*Booking confirmed!* Thank you {name}.\n"
            f"• Check-in: {ci} (from {ci_time})\n"
            f"• Check-out: {co} (by {co_time})\n"
            f"• Guests: {guests}\n"
            f"• Total: {format_eur(total_c)}{bal}\n"
            f"• Address: Via Luigi Rizzo 36, Rome\n\n"
            f"Free cancellation up to {free_days} days before check-in. We look forward to welcoming you!"
        )
    if code == "es":
        bal = f"\n• Pagado ahora: {format_eur(paid_c)} (saldo a la llegada: {format_eur(rem_c)})" if rem_c > 0 else f"\n• Pagado: {format_eur(paid_c)}"
        return (
            f"*¡Reserva confirmada!* Gracias {name}.\n"
            f"• Check-in: {ci} (desde las {ci_time})\n"
            f"• Check-out: {co} (antes de las {co_time})\n"
            f"• Huéspedes: {guests}\n"
            f"• Total: {format_eur(total_c)}{bal}\n"
            f"• Dirección: Via Luigi Rizzo 36, Roma\n\n"
            f"Cancelación gratuita hasta {free_days} días antes del check-in. ¡Te esperamos!"
        )
    if code == "fr":
        bal = f"\n• Payé maintenant : {format_eur(paid_c)} (solde à l'arrivée : {format_eur(rem_c)})" if rem_c > 0 else f"\n• Payé : {format_eur(paid_c)}"
        return (
            f"*Réservation confirmée !* Merci {name}.\n"
            f"• Check-in : {ci} (à partir de {ci_time})\n"
            f"• Check-out : {co} (avant {co_time})\n"
            f"• Voyageurs : {guests}\n"
            f"• Total : {format_eur(total_c)}{bal}\n"
            f"• Adresse : Via Luigi Rizzo 36, Rome\n\n"
            f"Annulation gratuite jusqu'à {free_days} jours avant le check-in. À bientôt !"
        )
    if code == "de":
        bal = f"\n• Jetzt bezahlt: {format_eur(paid_c)} (Restbetrag vor Ort: {format_eur(rem_c)})" if rem_c > 0 else f"\n• Bezahlt: {format_eur(paid_c)}"
        return (
            f"*Buchung bestätigt!* Vielen Dank {name}.\n"
            f"• Check-in: {ci} (ab {ci_time} Uhr)\n"
            f"• Check-out: {co} (bis {co_time} Uhr)\n"
            f"• Gäste: {guests}\n"
            f"• Gesamt: {format_eur(total_c)}{bal}\n"
            f"• Adresse: Via Luigi Rizzo 36, Rom\n\n"
            f"Kostenlose Stornierung bis {free_days} Tage vor Check-in. Wir freuen uns auf Sie!"
        )
    bal = f"\n• Pagato ora: {format_eur(paid_c)} (saldo all'arrivo: {format_eur(rem_c)})" if rem_c > 0 else f"\n• Pagato: {format_eur(paid_c)}"
    return (
        f"*Prenotazione confermata!* Grazie {name}.\n"
        f"• Check-in: {ci} (dalle {ci_time})\n"
        f"• Check-out: {co} (entro le {co_time})\n"
        f"• Ospiti: {guests}\n"
        f"• Totale: {format_eur(total_c)}{bal}\n"
        f"• Indirizzo: Via Luigi Rizzo 36, Roma\n\n"
        f"Cancellazione gratuita fino a {free_days} giorni prima del check-in. Ti aspettiamo!"
    )


def _format_conflict_refunded_guest(booking: dict) -> str:
    code = normalize_lang(booking.get("locale"))
    ci = format_date_long(booking.get("checkIn", ""), code)
    co = format_date_long(booking.get("checkOut", ""), code)
    return {
        "it": f"Ci scusiamo: le date dal {ci} al {co} sono state appena prenotate contemporaneamente da un altro ospite. Il tuo pagamento è stato *rimborsato automaticamente* su Stripe. Scrivici pure se vuoi verificare altre date!",
        "en": f"We apologize: the dates from {ci} to {co} were booked simultaneously by another guest. Your payment has been *automatically refunded* via Stripe. Let us know if you'd like to check other dates!",
        "es": f"Lo sentimos: las fechas del {ci} al {co} se reservaron simultáneamente por otro huésped. Tu pago ha sido *reembolsado automáticamente* en Stripe. ¡Escríbenos si quieres comprobar otras fechas!",
        "fr": f"Nous sommes désolés : les dates du {ci} au {co} viennent d'être réservées simultanément. Votre paiement a été *remboursé automatiquement* via Stripe. N'hésitez pas à nous demander d'autres dates !",
        "de": f"Es tut uns leid: Der Zeitraum vom {ci} bis {co} wurde zeitgleich anderweitig gebucht. Ihre Zahlung wurde über Stripe *automatisch erstattet*. Schreiben Sie uns gerne für alternative Daten!",
    }[code]


def _format_ai_fallback(lang: str | None) -> str:
    if not lang:
        return (
            "Scusa, al momento ho un problema tecnico temporaneo. Puoi riprovare tra qualche minuto? / "
            "Sorry, I'm experiencing a temporary technical issue. Could you try again in a few minutes?"
        )
    code = normalize_lang(lang)
    return {
        "it": "Scusa, al momento ho un problema tecnico temporaneo. Puoi riprovare tra qualche minuto?",
        "en": "Sorry, I'm experiencing a temporary technical issue right now. Could you try again in a few minutes?",
        "es": "Disculpa, en este momento tengo un problema técnico temporal. ¿Puedes intentarlo de nuevo en unos minutos?",
        "fr": "Désolé, je rencontre un problème technique temporaire. Pouvez-vous réessayer dans quelques minutes ?",
        "de": "Entschuldigung, ich habe gerade ein vorübergehendes technisches Problem. Bitte versuchen Sie es in einigen Minuten erneut.",
    }[code]


async def _safe_send_text(phone: str, text: str) -> bool:
    try:
        await WA.send_text(phone, text)
        return True
    except Exception as exc:
        logger.error("Failed to send WhatsApp text to %s: %s", phone, exc)
        return False


async def _notify_hosts(message: str) -> int:
    template_name = (
        os.environ.get("WA_TEMPLATE_HOST_NOTIFY")
        or CONFIG.get("whatsapp", {}).get("host_notify_template")
        or ""
    ).strip()
    notified = 0
    for host in _get_hosts(CONFIG):
        host_phone = host.get("phone")
        if not host_phone:
            continue
        try:
            if template_name:
                summary = " | ".join(
                    re.sub(r"\s+", " ", line).strip()
                    for line in message.splitlines()
                    if line.strip()
                )[:1024]
                await WA.send_template(host_phone, template_name, language_code="it", body_params=[summary])
            else:
                await WA.send_text(host_phone, message)
            notified += 1
        except Exception as exc:
            logger.error("Failed to notify host %s: %s", host.get("name", host_phone), exc)
    return notified


@asynccontextmanager
async def lifespan(app: FastAPI):
    yield
    await WA.aclose()
    if _bnb_api is not None:
        await _bnb_api.aclose()


app = FastAPI(lifespan=lifespan)


@app.get("/")
async def health():
    return {"status": "ok"}


@app.get("/webhook")
async def verify_webhook(
    hub_mode: str = Query(alias="hub.mode"),
    hub_verify_token: str = Query(alias="hub.verify_token"),
    hub_challenge: str = Query(alias="hub.challenge"),
):
    if hub_mode == "subscribe" and hub_verify_token == VERIFY_TOKEN:
        return PlainTextResponse(hub_challenge)
    raise HTTPException(status_code=403)


@app.post("/webhook")
async def receive_message(request: Request):
    body = await request.body()
    signature = request.headers.get("X-Hub-Signature-256", "")
    if not validate_webhook_signature(body, signature, APP_SECRET):
        raise HTTPException(status_code=403, detail="Invalid signature")

    data = await request.json()

    try:
        entry = data["entry"][0]
        change = entry["changes"][0]["value"]

        if "statuses" in change:
            return Response(status_code=200)

        message = change["messages"][0]
        phone = message["from"]
        msg_type = message.get("type")

        if msg_type == "text":
            user_text = message["text"]["body"]
        elif msg_type == "audio":
            media_id = message["audio"]["id"]
            try:
                audio_bytes, mime_type = await WA.download_media(media_id)
                guest_lang = await asyncio.to_thread(_get_guest_lang, phone)
                user_text = await asyncio.to_thread(transcribe_audio, audio_bytes, mime_type, lang=guest_lang)
                logger.info("Audio transcribed for %s: %s", phone, user_text[:100])
            except Exception as exc:
                logger.error("Audio transcription failed: %s", exc)
                await _safe_send_text(phone, "Non sono riuscito a elaborare l'audio. Puoi scrivermelo come testo? / Could you send it as text instead?")
                return Response(status_code=200)
        else:
            await _safe_send_text(phone, "Al momento posso elaborare solo messaggi di testo e audio. / I can only process text and audio messages for now.")
            return Response(status_code=200)

        # Host-only debug command: reset chat state scoped strictly to the requesting phone
        if user_text.strip().upper() == "RESET" and _is_host(phone, CONFIG):
            cleaned = await asyncio.to_thread(_clear_guest_state, phone)
            await _safe_send_text(phone, f"[SYSTEM] Stato chat resettato per il tuo numero. ({','.join(cleaned) or 'clean'})")
            return Response(status_code=200)

    except (KeyError, IndexError):
        return Response(status_code=200)

    if not await asyncio.to_thread(_acquire_message_lock, phone):
        logger.info("Message from %s skipped (already processing)", phone)
        await asyncio.to_thread(HISTORY.add, phone, "user", user_text)
        return Response(status_code=200)

    try:
        await _process_message(phone, user_text)
    finally:
        await asyncio.to_thread(_release_message_lock, phone)

    return Response(status_code=200)


async def _process_message(phone: str, user_text: str) -> None:
    history = await asyncio.to_thread(HISTORY.get, phone)
    await asyncio.to_thread(HISTORY.add, phone, "user", user_text)

    stored_lang = await asyncio.to_thread(_get_guest_lang, phone)
    guest_lang = detect_language(user_text, fallback=stored_lang)
    if guest_lang:
        await asyncio.to_thread(_set_guest_lang, phone, guest_lang)

    knowledge = load_knowledge(guest_lang or "it")

    free_ranges: list[dict] = []
    if CONFIG.get("modules", {}).get("booking"):
        try:
            blocked = await _get_bnb_api().get_blocked_ranges()
            free_ranges = compute_free_ranges(blocked, days_ahead=90)
        except BnbApiError as exc:
            logger.error("Availability fetch failed: %s", exc)

    try:
        ai_response = await asyncio.to_thread(
            get_ai_response,
            user_message=user_text,
            history=history,
            config=CONFIG,
            knowledge=knowledge,
            free_ranges=free_ranges,
            detected_lang=guest_lang,
        )
    except Exception as exc:
        logger.error("LLM call failed for %s: %s", phone, exc)
        await _safe_send_text(phone, _format_ai_fallback(guest_lang))
        return

    intent, visible_response = extract_intent(ai_response)
    if not intent:
        await asyncio.to_thread(HISTORY.add, phone, "assistant", ai_response)
        await _safe_send_text(phone, ai_response)
        return

    if intent.get("lang"):
        await asyncio.to_thread(_set_guest_lang, phone, intent["lang"])
    effective_lang = normalize_lang(intent.get("lang") or guest_lang)

    if not CONFIG.get("modules", {}).get("booking"):
        reply = visible_response or ai_response
        await asyncio.to_thread(HISTORY.add, phone, "assistant", reply)
        await _safe_send_text(phone, reply)
        return

    intent_type = intent.get("intent", "")
    logger.info("Intent detected: %s", intent_type)

    # Promote repeated booking_preview when guest clearly selected a payment mode for the same dates
    if intent_type == "booking_preview":
        prev = await asyncio.to_thread(_get_pending_preview, phone)
        inferred = _infer_pay_mode(user_text)
        if prev and inferred and prev.get("checkin") == intent.get("checkin") and prev.get("checkout") == intent.get("checkout"):
            intent = {**prev, **intent, "intent": "booking_checkout", "pay_mode": inferred}
            intent_type = "booking_checkout"

    if intent_type == "booking_preview":
        await _handle_booking_preview(phone, intent, effective_lang, free_ranges)
    elif intent_type == "booking_checkout":
        await _handle_booking_checkout(phone, intent, effective_lang, free_ranges)
    elif intent_type == "host_handoff":
        await _handle_host_handoff(phone, intent, user_text, effective_lang)
    else:
        reply = visible_response or ai_response
        await asyncio.to_thread(HISTORY.add, phone, "assistant", reply)
        await _safe_send_text(phone, reply)


async def _handle_booking_preview(phone: str, intent: dict, lang: str, free_ranges: list[dict]) -> None:
    checkin = (intent.get("checkin") or "").strip()
    checkout = (intent.get("checkout") or "").strip()
    try:
        guests = int(intent.get("guests", 1))
    except (TypeError, ValueError):
        guests = 1

    max_guests = CONFIG.get("booking", {}).get("max_guests", 2)
    if guests < 1 or guests > max_guests:
        msg = {
            "it": f"La stanza ospita al massimo {max_guests} persone.",
            "en": f"The room accommodates up to {max_guests} guests.",
            "es": f"La habitación aloja un máximo de {max_guests} personas.",
            "fr": f"La chambre accueille au maximum {max_guests} personnes.",
            "de": f"Das Zimmer bietet Platz für maximal {max_guests} Gäste.",
        }[lang]
        await asyncio.to_thread(HISTORY.add, phone, "assistant", msg)
        await _safe_send_text(phone, msg)
        return

    try:
        quote = await _get_bnb_api().get_quote(checkin, checkout, guests)
    except BnbApiError as exc:
        logger.error("Quote API error: %s", exc)
        msg = _format_quote_error("errServer", lang)
        await asyncio.to_thread(HISTORY.add, phone, "assistant", msg)
        await _safe_send_text(phone, msg)
        return

    if not quote.get("ok"):
        msg = _format_quote_error(quote.get("errorKey", "errServer"), lang, quote.get("minNights"), free_ranges)
        await asyncio.to_thread(HISTORY.add, phone, "assistant", msg)
        await _safe_send_text(phone, msg)
        return

    recap = _format_preview_recap(intent, quote, lang)
    preview_data = {
        "checkin": checkin,
        "checkout": checkout,
        "guests": guests,
        "user_name": intent.get("user_name", "Ospite"),
        "lang": lang,
    }
    await asyncio.to_thread(_save_pending_preview, phone, preview_data)
    await asyncio.to_thread(
        HISTORY.add,
        phone,
        "assistant",
        recap + "\n[SYSTEM NOTE: When guest picks 100%/full emit booking_checkout pay_mode='stripe'; when 30%/deposit emit pay_mode='deposit']",
    )
    await _safe_send_text(phone, recap)


async def _handle_booking_checkout(phone: str, intent: dict, lang: str, free_ranges: list[dict]) -> None:
    prev = await asyncio.to_thread(_get_pending_preview, phone) or {}
    checkin = (intent.get("checkin") or prev.get("checkin") or "").strip()
    checkout = (intent.get("checkout") or prev.get("checkout") or "").strip()
    user_name = (intent.get("user_name") or prev.get("user_name") or "Ospite").strip()
    try:
        guests = int(intent.get("guests") or prev.get("guests") or 1)
    except (TypeError, ValueError):
        guests = 1

    pay_mode = _normalize_pay_mode(intent.get("pay_mode") or intent.get("payMode"))
    if not pay_mode:
        msg = {
            "it": "Preferisci pagare il *totale (100%)* oppure l'*acconto del 30%* con carta?",
            "en": "Would you prefer to pay the *full amount (100%)* or the *30% deposit* by card?",
            "es": "¿Prefieres pagar el *importe total (100%)* o el *depósito del 30%* con tarjeta?",
            "fr": "Préférez-vous payer le *montant total (100%)* ou l'*acompte de 30%* par carte ?",
            "de": "Möchten Sie den *Gesamtbetrag (100%)* oder die *30% Anzahlung* per Karte zahlen?",
        }[lang]
        await asyncio.to_thread(HISTORY.add, phone, "assistant", msg)
        await _safe_send_text(phone, msg)
        return

    try:
        res = await _get_bnb_api().create_booking(
            checkin=checkin,
            checkout=checkout,
            guests=guests,
            name=user_name,
            guest_phone=normalize_phone(phone),
            pay_mode=pay_mode,
            locale=lang,
            email=intent.get("email") or None,
        )
    except BnbApiError as exc:
        logger.error("Create booking API error: %s", exc)
        msg = _format_quote_error("errServer", lang)
        await asyncio.to_thread(HISTORY.add, phone, "assistant", msg)
        await _safe_send_text(phone, msg)
        return

    if not res.get("ok"):
        msg = _format_quote_error(res.get("errorKey", "errServer"), lang, res.get("minNights"), free_ranges)
        await asyncio.to_thread(HISTORY.add, phone, "assistant", msg)
        await _safe_send_text(phone, msg)
        return

    await asyncio.to_thread(_delete_pending_preview, phone)
    msg = _format_checkout_link_msg(
        checkout_url=res["checkoutUrl"],
        total_cents=int(res["totalCents"]),
        due_cents=int(res["amountDueNowCents"]),
        pay_mode=pay_mode,
        lang=lang,
    )
    await asyncio.to_thread(HISTORY.add, phone, "assistant", msg)
    await _safe_send_text(phone, msg)


async def _handle_host_handoff(phone: str, intent: dict, user_text: str, lang: str) -> None:
    reason = (intent.get("reason") or "other").strip().lower()
    details = (intent.get("details") or user_text).strip()
    norm_phone = normalize_phone(phone)
    free_days = CONFIG.get("booking", {}).get("cancellation_policy", {}).get("free_cancellation_days_before", 7)
    ci_time = CONFIG.get("booking", {}).get("checkin_time", "15:00")
    co_time = CONFIG.get("booking", {}).get("checkout_time", "10:00")

    bookings: list[dict] = []
    if reason in ("cancellation", "modification"):
        try:
            bookings = await _get_bnb_api().find_bookings_by_phone(norm_phone)
        except BnbApiError as exc:
            logger.error("find_bookings_by_phone failed for %s: %s", norm_phone, exc)

    reason_labels = {
        "cancellation": "Cancellazione",
        "modification": "Modifica prenotazione",
        "convention": "Amici / Convenzione",
    }
    host_lines = [
        f"*Richiesta assistenza ospite ({reason_labels.get(reason, reason)})*",
        f"• Telefono: +{norm_phone} (lingua: {lang.upper()})",
        f"• Messaggio/dettagli: {details}",
    ]
    if reason in ("cancellation", "modification"):
        if bookings:
            host_lines.append("• Prenotazioni confermate trovate:")
            for b in bookings:
                mode_lbl = "Acconto 30%" if b.get("payMode") == "deposit" else "Totale 100%"
                host_lines.append(
                    f"  - {b.get('guestName', 'Ospite')}: {format_date_long(b['checkIn'], 'it')} ({ci_time}) → "
                    f"{format_date_long(b['checkOut'], 'it')} ({co_time}), {b.get('guests')} ospiti, "
                    f"{format_eur(int(b.get('totalCents', 0)))} ({mode_lbl}) [ID: {b.get('id')}]"
                )
        else:
            host_lines.append("• Nessuna prenotazione confermata trovata con questo numero.")

    await _notify_hosts("\n".join(host_lines))

    if reason == "convention":
        guest_msg = {
            "it": "Grazie per avercelo segnalato! Ho girato subito la tua richiesta a Maria e Armando, che gestiscono direttamente le tariffe per amici e convenzioni: ti contatteranno al più presto.",
            "en": "Thank you for letting us know! I've forwarded your request to our hosts Maria and Armando, who handle friends and convention rates directly — they will get in touch with you shortly.",
            "es": "¡Gracias por avisarnos! He enviado tu solicitud a Maria y Armando, quienes gestionan directamente las tarifas para amigos y convenios; se pondrán en contacto contigo pronto.",
            "fr": "Merci de nous l'avoir signalé ! J'ai transmis votre demande à Maria et Armando, qui gèrent directement les tarifs amis et conventions — ils vous contacteront très vite.",
            "de": "Vielen Dank für den Hinweis! Ich habe Ihre Anfrage an unsere Gastgeber Maria und Armando weitergeleitet, die Freundschafts- und Sonderkonditionen direkt betreuen — sie melden sich bald bei Ihnen.",
        }[lang]
    else:
        found_str = ""
        if bookings:
            b = bookings[0]
            ci = format_date_long(b["checkIn"], lang)
            co = format_date_long(b["checkOut"], lang)
            found_str = f" ({ci} {ci_time} – {co} {co_time})"
        guest_msg = {
            "it": f"Ho inoltrato la tua richiesta{found_str} ai nostri host Maria e Armando, che ti contatteranno al più presto per gestirla direttamente.\n\nTi ricordo che la cancellazione è gratuita fino a *{free_days} giorni prima* del check-in.",
            "en": f"I have forwarded your request{found_str} to our hosts Maria and Armando, who will contact you shortly to handle it directly.\n\nAs a reminder, cancellation is free up to *{free_days} days before* check-in.",
            "es": f"He reenviado tu solicitud{found_str} a nuestros anfitriones Maria y Armando, quienes te contactarán pronto para gestionarla directamente.\n\nTe recordamos que la cancelación es gratuita hasta *{free_days} días antes* del check-in.",
            "fr": f"J'ai transmis votre demande{found_str} à nos hôtes Maria et Armando, qui vous contacteront très vite pour la traiter directement.\n\nPour rappel, l'annulation est gratuite jusqu'à *{free_days} jours avant* le check-in.",
            "de": f"Ich habe Ihre Anfrage{found_str} an unsere Gastgeber Maria und Armando weitergeleitet, die sich in Kürze direkt bei Ihnen melden.\n\nZur Erinnerung: Kostenlose Stornierung bis *{free_days} Tage vor* dem Check-in.",
        }[lang]

    await asyncio.to_thread(HISTORY.add, phone, "assistant", guest_msg)
    await _safe_send_text(phone, guest_msg)


async def _send_guest_event_message(guest_phone: str, guest_msg: str, booking_id: str) -> bool:
    try:
        await WA.send_text(guest_phone, guest_msg)
    except Exception as exc:
        logger.error("Failed to notify guest %s for booking %s: %s", guest_phone, booking_id, exc)
        return False
    try:
        await asyncio.to_thread(HISTORY.add, normalize_phone(guest_phone), "assistant", guest_msg)
    except Exception as exc:
        logger.warning("Failed to persist booking event history for %s: %s", guest_phone, exc)
    return True


@app.post("/internal/booking-event")
async def booking_event(request: Request):
    """Receive Stripe booking confirmation / conflict-refund notifications from bnb-roma."""
    _verify_internal_secret(request)
    try:
        data = await request.json()
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid JSON")
    event = data.get("event") if isinstance(data, dict) else None
    booking = data.get("booking") if isinstance(data, dict) else None
    if event not in ("confirmed", "conflict_refunded") or not isinstance(booking, dict):
        raise HTTPException(status_code=400, detail="Invalid event or booking payload")

    channel = booking.get("channel", "web")
    channel_label = "WhatsApp" if channel == "whatsapp" else "Sito web"
    guest_phone = (booking.get("guestPhone") or "").strip()
    guest_name = booking.get("guestName", "Ospite")
    guest_email = (booking.get("guestEmail") or "").strip()
    booking_id = str(booking.get("id", ""))
    ci_it = format_date_long(booking.get("checkIn", ""), "it")
    co_it = format_date_long(booking.get("checkOut", ""), "it")
    ci_time = CONFIG.get("booking", {}).get("checkin_time", "15:00")
    co_time = CONFIG.get("booking", {}).get("checkout_time", "10:00")
    total_s = format_eur(int(booking.get("totalCents", 0)))
    paid_s = format_eur(int(booking.get("amountDueNowCents", 0)))
    pay_lbl = "Acconto 30%" if booking.get("payMode") == "deposit" else "Totale 100%"

    guest_notified = False
    if event == "confirmed":
        if channel == "whatsapp" and guest_phone:
            guest_notified = await _send_guest_event_message(
                guest_phone, _format_booking_confirmed_guest(booking), booking_id
            )

        host_lines = [
            f"*Nuova prenotazione confermata ({channel_label})*",
            f"• Ospite: {guest_name}",
            f"• Telefono: {guest_phone or '—'}",
        ]
        if guest_email:
            host_lines.append(f"• Email: {guest_email}")
        host_lines += [
            f"• Date: {ci_it} (dalle {ci_time}) → {co_it} (entro le {co_time})",
            f"• Ospiti: {booking.get('guests', 1)}",
            f"• Totale: {total_s} — Pagato: {paid_s} ({pay_lbl})",
            f"• ID: {booking_id}",
        ]
        hosts_notified = await _notify_hosts("\n".join(host_lines))
    else:
        if channel == "whatsapp" and guest_phone:
            guest_notified = await _send_guest_event_message(
                guest_phone, _format_conflict_refunded_guest(booking), booking_id
            )

        host_msg = (
            f"*Conflitto prenotazione — rimborso Stripe automatico ({channel_label})*\n"
            f"• Ospite: {guest_name} ({guest_phone or '—'})\n"
            f"• Date: {ci_it} → {co_it}\n"
            f"• Importo rimborsato: {paid_s} (totale {total_s})\n"
            f"• ID: {booking_id}"
        )
        hosts_notified = await _notify_hosts(host_msg)

    return {
        "ok": True,
        "event": event,
        "guest_notified": guest_notified,
        "hosts_notified": hosts_notified,
    }


@app.post("/internal/send-reminders")
async def trigger_reminders(request: Request):
    _verify_internal_secret(request)
    if not CONFIG.get("modules", {}).get("reminders", True):
        return {"sent": 0, "error": "reminders module disabled"}
    if not await asyncio.to_thread(_acquire_reminder_lock):
        logger.info("Reminders run skipped (already in progress)")
        return {"sent": 0, "skipped": True}
    try:
        sent = await send_reminders(CONFIG, _get_bnb_api(), WA)
    finally:
        await asyncio.to_thread(_release_reminder_lock)
    return {"sent": sent}


@app.post("/internal/reset-guest")
async def reset_guest(request: Request):
    """Flush conversation history, language, and pending preview for a phone number."""
    _verify_internal_secret(request)
    data = await request.json()
    phone = (data.get("phone") or "").strip()
    if not phone:
        raise HTTPException(status_code=400, detail="phone required")
    cleaned = await asyncio.to_thread(_clear_guest_state, phone)
    return {"phone": phone, "cleaned": cleaned}
