from datetime import datetime
import json
import logging
import os
import re
from pathlib import Path

import anthropic
import openai

from core.bnb_api import ROME_TZ, SUPPORTED_LANGS

logger = logging.getLogger(__name__)

MAX_TOKENS = 1024

# ponytail: single `if` on env, no Provider base class. Add abstractions when a 3rd provider lands.
_PROVIDER = os.environ.get("LLM_PROVIDER", "anthropic").lower()


def _anthropic_default_model() -> str:
    return os.environ.get("LLM_MODEL", "claude-3-5-sonnet-20241022")


def _nvidia_default_model() -> str:
    base = os.environ.get("LLM_BASE_URL", "")
    if "groq.com" in base:
        return os.environ.get("LLM_MODEL", "llama-3.3-70b-versatile")
    return os.environ.get("LLM_MODEL", "nvidia/nemotron-3-ultra-550b-a55b")


def _model() -> str:
    return _anthropic_default_model() if _PROVIDER == "anthropic" else _nvidia_default_model()


# Backward-compat: external code/tests import `MODEL`. Reflects the active provider's model.
MODEL = _model()

_client: anthropic.Anthropic | openai.OpenAI | None = None

# ponytail: lightweight keyword/diacritic heuristic for IT/EN/ES/FR/DE (zero extra deps).
# Ceiling: short ambiguous messages fall back to None and let the LLM mirror the guest's language.
_LANG_WORDS: dict[str, set[str]] = {
    "it": {
        "ciao", "salve", "buongiorno", "buonasera", "vorrei", "prenotare", "prenotazione",
        "disponibilità", "disponibilita", "disponibile", "disponibili", "stanza", "camera",
        "notte", "notti", "persone", "ospiti", "grazie", "prego", "quanto", "costa",
        "cancellare", "modificare", "soggiorno", "acconto", "totale", "maggio", "giugno",
        "luglio", "agosto", "settembre", "ottobre", "novembre", "dicembre", "gennaio",
        "febbraio", "marzo", "aprile", "avete", "posso", "siamo", "convenzione", "militare",
    },
    "en": {
        "hello", "hi", "hey", "good", "morning", "evening", "would", "book", "booking",
        "reservation", "available", "availability", "room", "night", "nights", "guest",
        "guests", "people", "please", "thank", "thanks", "much", "cost", "price",
        "cancel", "cancellation", "modify", "change", "dates", "stay", "deposit", "full",
        "pay", "payment", "from", "with", "have", "you", "the", "are", "for", "check",
    },
    "es": {
        "hola", "buenos", "buenas", "días", "dias", "tardes", "quisiera", "quiero",
        "reservar", "reserva", "disponibilidad", "disponible", "habitación", "habitacion",
        "noche", "noches", "personas", "huéspedes", "huespedes", "gracias", "por", "favor",
        "cuánto", "cuanto", "cuesta", "precio", "cancelar", "modificar", "cambiar",
        "fechas", "estancia", "depósito", "deposito", "tienen", "hay", "para", "del",
    },
    "fr": {
        "bonjour", "bonsoir", "salut", "voudrais", "souhaite", "réserver", "reserver",
        "réservation", "reservation", "disponibilité", "disponibilite", "disponible",
        "chambre", "nuit", "nuits", "personnes", "voyageurs", "merci", "combien",
        "coûte", "coute", "prix", "annuler", "modifier", "séjour", "sejour", "acompte",
        "avez", "vous", "est", "pour", "avec", "nous", "suis", "libre", "du", "au",
    },
    "de": {
        "hallo", "guten", "tag", "morgen", "abend", "möchte", "moechte", "buchen",
        "buchung", "reservieren", "verfügbar", "verfuegbar", "verfügbarkeit", "frei",
        "zimmer", "nacht", "nächte", "naechte", "personen", "gäste", "gaeste", "danke",
        "bitte", "wie", "viel", "kostet", "preis", "stornieren", "ändern", "aendern",
        "aufenthalt", "anzahlung", "wir", "ich", "haben", "sie", "ist", "das", "für", "vom",
    },
}


def detect_language(text: str, fallback: str | None = None) -> str | None:
    """Detect IT/EN/ES/FR/DE from the guest's message text without forcing Italian."""
    if not text or not text.strip():
        return fallback

    low = text.lower()
    scores = {lang: 0 for lang in SUPPORTED_LANGS}

    if any(ch in low for ch in ("¿", "¡", "ñ")):
        scores["es"] += 2
    if any(ch in low for ch in ("ß", "ä", "ö", "ü")):
        scores["de"] += 2
    if any(ch in low for ch in ("ç", "œ")):
        scores["fr"] += 2

    tokens = re.findall(r"[a-zà-ÿ]+", low)
    for tok in tokens:
        for lang, vocab in _LANG_WORDS.items():
            if tok in vocab:
                scores[lang] += 1

    ranked = sorted(scores.items(), key=lambda item: item[1], reverse=True)
    top_lang, top_score = ranked[0]
    second_score = ranked[1][1]

    if top_score == 0:
        return fallback
    if top_score > second_score:
        return top_lang
    if fallback and scores.get(fallback, 0) == top_score:
        return fallback
    return fallback


def _require_env(name: str) -> str:
    try:
        return os.environ[name]
    except KeyError:
        raise RuntimeError(f"Missing required env var '{name}' for LLM_PROVIDER='{_PROVIDER}'.")


LLM_TIMEOUT = float(os.environ.get("LLM_TIMEOUT", "30"))


def get_client() -> anthropic.Anthropic | openai.OpenAI:
    global _client
    if _client is None:
        if _PROVIDER == "anthropic":
            _client = anthropic.Anthropic(
                api_key=_require_env("ANTHROPIC_API_KEY"),
                timeout=LLM_TIMEOUT,
            )
        else:
            _client = openai.OpenAI(
                base_url=os.environ.get("LLM_BASE_URL", "https://integrate.api.nvidia.com/v1"),
                api_key=_require_env("LLM_API_KEY") if os.environ.get("LLM_API_KEY") else _require_env("NVIDIA_API_KEY"),
                timeout=LLM_TIMEOUT,
            )
    return _client


def load_knowledge(lang: str | None = None) -> str:
    code = (lang or "it").strip().lower()[:2]
    path = f"knowledge/{code}.txt"
    try:
        content = Path(path).read_text(encoding="utf-8").strip()
        if content:
            return content
        raise FileNotFoundError(path)
    except FileNotFoundError:
        if code != "it":
            logger.warning("Knowledge file not found for %s, falling back to 'it'.", code)
            return load_knowledge("it")
        logger.warning("Knowledge file not found: %s", path)
        return ""


def build_system_prompt(
    config: dict,
    knowledge: str,
    free_ranges: list[dict] | None = None,
    detected_lang: str | None = None,
) -> str:
    client_name = config["client"]["name"]
    modules = config.get("modules", {})
    persona = config.get("bot_persona", {})
    name = persona.get("name", "Giulia")
    tone = persona.get("tone", "cordiale-professionale")
    is_ai = persona.get("declares_as_ai", True)

    if detected_lang:
        lang_instruction = (
            f"Reply naturally in the guest's language (detected: {detected_lang}; supported: IT/EN/ES/FR/DE). "
            "If the guest writes in a different language, immediately match their language. DO NOT machine-translate."
        )
    else:
        lang_instruction = (
            "Detect the guest's language directly from their message (IT/EN/ES/FR/DE) and reply naturally in that language. "
            "NEVER force Italian if the guest writes in English, Spanish, French, German, or another language. DO NOT machine-translate."
        )

    lines = [
        f"You are {name}, the virtual assistant for {client_name}.",
        f"Tone: {tone}.",
        "Speak in the first person as the assistant, never impersonate a human host.",
        "FORMAT: Use WhatsApp formatting only. Bold with *single asterisks* (not **double**). Italics with _underscores_. No markdown headings, no #, no ``` or backticks.",
        lang_instruction,
        "Be concise (maximum 3-4 paragraphs). Do not use emojis unless appropriate for the tone.",
    ]

    if is_ai:
        lines.append("Explicitly state you are a virtual assistant (not a human host) early in the conversation and if asked.")

    lines += [
        "",
        "KNOWLEDGE BASE:",
        knowledge,
    ]

    if modules.get("booking"):
        booking = config.get("booking", {})
        today_str = f"Today is {datetime.now(ROME_TZ).date().isoformat()}."
        checkin_time = booking.get("checkin_time", "15:00")
        checkout_time = booking.get("checkout_time", "10:00")
        free_cancel_days = booking.get("cancellation_policy", {}).get("free_cancellation_days_before", 7)

        ranges_text = "None"
        if free_ranges:
            ranges_text = "\n".join(f"- From {r['start']} to {r['end']}" for r in free_ranges)

        lines += [
            "",
            "BOOKINGS (STAYS):",
            today_str,
            f"Check-in: {checkin_time}, Check-out: {checkout_time}",
            f"Max guests: {booking.get('max_guests', 2)}",
            f"Cancellation policy: free cancellation up to {free_cancel_days} days before check-in.",
            "",
            f"Pre-calculated free dates for stays:\n{ranges_text}",
            "IMPORTANT: ONLY offer dates that fall completely within ONE of the pre-calculated free ranges above. Do not merge disjoint date ranges. Check-in must be >= start, checkout must be <= end.",
            f"IMPORTANT NOTE ON SAME-DAY TURNOVER: Since check-out is in the morning ({checkout_time}) and check-in is in the afternoon ({checkin_time}), the check-out date of a previous stay is completely FREE and VALID as the check-in date for a new stay!",
            "",
            "To quote and book a stay, you need:",
            "1. Check-in date",
            "2. Check-out date",
            "3. Number of guests (1 or 2)",
            "4. Full name",
            "",
            "IMPORTANT about the booking flow (instant Stripe checkout inside WhatsApp):",
            "- Always write out dates with the full month name in the guest's language (e.g., '10 settembre 2026', '10 September 2026') instead of numeric formats.",
            f"- Whenever you summarize or mention stay dates, always remind the guest of check-in ({checkin_time}) and check-out ({checkout_time}).",
            "- Ask one thing per message and keep replies brief.",
            "- Do NOT calculate or invent prices yourself. The server computes the exact quote (nights, cleaning, city tax, >=7 nights discount, 30% deposit).",
            "- Step 1 (quote/recap): Once you have ALL 4 data points (checkin, checkout, guests, full name), reply briefly and append this single-line JSON at the end:",
            '{"intent": "booking_preview", "checkin": "<YYYY-MM-DD>", "checkout": "<YYYY-MM-DD>", '
            '"guests": <number>, "user_name": "<full name>", "lang": "<it|en|es|fr|de>"}',
            "- The server sends the exact quote and asks whether the guest wants to pay 100% now or a 30% deposit by card.",
            "- Step 2 (Stripe checkout link): ONLY after the quote recap was shown AND the guest picks full payment (100% -> \"stripe\") or 30% deposit (\"deposit\") in a LATER message, reply briefly and append this single-line JSON at the end:",
            '{"intent": "booking_checkout", "checkin": "<YYYY-MM-DD>", "checkout": "<YYYY-MM-DD>", '
            '"guests": <number>, "user_name": "<full name>", "pay_mode": "stripe"|"deposit", "lang": "<it|en|es|fr|de>"}',
            "- NEVER claim the booking is already confirmed before payment completes. Once paid via the Stripe link, confirmation is instant.",
            "- If the guest declines or wants different dates, do NOT emit booking_checkout.",
            "",
            "CANCELLATIONS, MODIFICATIONS & FRIENDS / CONVENTIONS (HOST HANDOFF):",
            "- If the guest wants to CANCEL an existing booking, MODIFY dates of an existing booking, or mentions being a friend of the hosts / military convention / armed forces / special convention rate, do NOT attempt to cancel/modify or invent discounts yourself.",
            "- Reply politely and append this single-line JSON at the end so the server looks up any booking and notifies the hosts (Maria and Armando):",
            '{"intent": "host_handoff", "reason": "cancellation"|"modification"|"convention", "details": "<short summary>", "lang": "<it|en|es|fr|de>"}',
            "",
            "IMPORTANT: Put the JSON in plain text on a single line at the end, never inside code blocks.",
        ]

    return "\n".join(lines)


def extract_intent(response: str) -> tuple[dict | None, str]:
    """
    Look for any intent JSON block in the LLM response.
    Returns (intent_dict, visible_text) — strips the JSON from user-visible text.
    """
    search_target = re.sub(r'```(?:json)?\s*', '', response)
    pattern = re.compile(r'\{[^{}]*"intent"\s*:\s*"[^"]*"[^{}]*\}', re.DOTALL)
    match = pattern.search(search_target)
    if not match:
        return None, response
    try:
        intent = json.loads(match.group())
    except json.JSONDecodeError:
        return None, response
    visible = response[:response.find(match.group())].strip()
    visible = re.sub(r'```\s*(json)?\s*$', '', visible, flags=re.MULTILINE).strip()
    return intent, visible


# Backward-compatible alias
extract_booking_intent = extract_intent


def get_ai_response(
    user_message: str,
    history: list[dict],
    config: dict,
    knowledge: str,
    free_ranges: list[dict] | None = None,
    detected_lang: str | None = None,
) -> str:
    system_prompt = build_system_prompt(config, knowledge, free_ranges, detected_lang)
    messages = history + [{"role": "user", "content": user_message}]
    client = get_client()
    model = _model()
    if _PROVIDER == "anthropic":
        resp = client.messages.create(
            model=model,
            max_tokens=MAX_TOKENS,
            system=system_prompt,
            messages=messages,
        )
        return resp.content[0].text
    openai_messages = [{"role": "system", "content": system_prompt}] + messages
    resp = client.chat.completions.create(
        model=model,
        max_tokens=MAX_TOKENS,
        temperature=1,
        messages=openai_messages,
    )
    return resp.choices[0].message.content or ""
