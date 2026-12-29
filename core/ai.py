from datetime import date, datetime, timedelta
import json
import logging
import os
import re
from pathlib import Path

import anthropic
import openai

from core.bnb_api import AVAILABILITY_HORIZON_DAYS, DEFAULT_MIN_NIGHTS, ROME_TZ, SUPPORTED_LANGS

logger = logging.getLogger(__name__)

MAX_TOKENS = 1024

# ponytail: single `if` on env, no Provider base class. Add abstractions when a 3rd provider lands.
_PROVIDER = os.environ.get("LLM_PROVIDER", "anthropic").lower()


def _anthropic_default_model() -> str:
    return os.environ.get("LLM_MODEL", "claude-3-5-sonnet-20241022")


def _nvidia_default_model() -> str:
    base = os.environ.get("LLM_BASE_URL", "")
    if "groq.com" in base:
        return os.environ.get("LLM_MODEL", "openai/gpt-oss-120b")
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
    pending_preview: dict | None = None,
    horizon_days: int = AVAILABILITY_HORIZON_DAYS,
    is_first_turn: bool = True,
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
        "FORMAT: Use WhatsApp formatting only. Bold with *single asterisks* (not **double**). Italics with _underscores_. Use • for bullet lists (not *). No markdown headings, no #, no ``` or backticks.",
        lang_instruction,
        "Be concise (maximum 3-4 paragraphs). Do not use emojis unless appropriate for the tone.",
        "NEVER offer to recommend other hotels or nearby accommodations that are not listed in the KNOWLEDGE BASE.",
    ]

    if is_ai:
        if is_first_turn:
            lines.append(
                f"In this first reply ONLY, briefly introduce yourself naturally as {name}, the virtual assistant for {client_name} (avoid robotic phrasing like '(non un host umano)')."
            )
        else:
            lines.append(
                "You already introduced yourself earlier in this conversation: DO NOT repeat your greeting or virtual-assistant introduction unless the guest explicitly asks."
            )

    lines += [
        "",
        "KNOWLEDGE BASE:",
        knowledge,
    ]

    if modules.get("booking"):
        booking = config.get("booking", {})
        today = datetime.now(ROME_TZ).date()
        today_str = f"Today is {today.isoformat()}."
        horizon_end = (today + timedelta(days=horizon_days)).isoformat()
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
            f"Available date windows for the next {horizon_days} days (checked up to {horizon_end}, minimum {DEFAULT_MIN_NIGHTS} nights):\n{ranges_text}",
            f"IMPORTANT: For stays within the next {horizon_days} days (up to {horizon_end}), ONLY offer dates that fall completely within ONE of the available windows above. Do not merge disjoint date ranges. Check-in must be >= start, checkout must be <= end.",
            f"For stays beyond {horizon_end}, the calendar above does not cover those dates: do NOT claim they are unavailable — collect check-in, check-out, and guests and emit booking_preview so the server checks live availability and pricing.",
            f"IMPORTANT: NEVER mention 'pre-calculated' periods, internal lists, or the {horizon_days}-day lookup window to the guest. When proposing alternatives, suggest only 1-2 nearby options; if a free window ends on {horizon_end}, phrase it naturally as available from its start date onwards (e.g. 'dal 10 gennaio in poi') rather than implying it ends on {horizon_end}.",
            f"IMPORTANT NOTE ON SAME-DAY TURNOVER: Since check-out is in the morning ({checkout_time}) and check-in is in the afternoon ({checkin_time}), the check-out date of a previous stay is completely FREE and VALID as the check-in date for a new stay!",
            "",
            "To quote a stay, you only need 3 details:",
            "1. Check-in date",
            "2. Check-out date",
            "3. Number of guests (1 or 2)",
            "Full name is ONLY required later when the guest wants to proceed to payment — NEVER block a price quote to ask for the guest's name.",
            "When a name is needed for booking, ask ONLY for the full name of ONE lead guest (the booking holder) — NEVER ask for the names of all guests, even for 2 guests. Preserve the guest's exact spelling verbatim in user_name without inventing or altering letters.",
            "",
            "IMPORTANT about the booking flow (instant Stripe checkout inside WhatsApp):",
            "- Always write out dates with the full month name in the guest's language (e.g., '10 settembre 2026', '10 September 2026') instead of numeric formats.",
            f"- Whenever you summarize or mention stay dates, always remind the guest of check-in ({checkin_time}) and check-out ({checkout_time}).",
            "- Ask one thing per message and keep replies brief.",
            "- Do NOT calculate or invent prices yourself. The server computes the exact quote (nights, cleaning, city tax, >=7 nights discount, 30% deposit).",
            "- Step 1 (quote/recap): As soon as you have check-in, check-out, and guests (include user_name only if already provided, otherwise omit it or leave it empty), reply briefly and append this single-line JSON at the end:",
            '{"intent": "booking_preview", "checkin": "<YYYY-MM-DD>", "checkout": "<YYYY-MM-DD>", '
            '"guests": <number>, "user_name": "<one lead guest full name if known, else empty>", "lang": "<it|en|es|fr|de>"}',
            "- The server sends the exact quote with buttons to pay 100% now or a 30% deposit by card.",
            "- Step 2 (Stripe checkout link): ONLY after the quote recap was shown AND the guest picks full payment (100% -> \"stripe\") or 30% deposit (\"deposit\") in a LATER message, reply briefly and append this single-line JSON at the end (if full name is not known yet, leave user_name empty and the server will ask for it):",
            '{"intent": "booking_checkout", "checkin": "<YYYY-MM-DD>", "checkout": "<YYYY-MM-DD>", '
            '"guests": <number>, "user_name": "<one lead guest full name if known, else empty>", "pay_mode": "stripe"|"deposit", "lang": "<it|en|es|fr|de>"}',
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

        if pending_preview:
            safe_name = re.sub(r"[\r\n]+", " ", str(pending_preview.get("user_name", ""))).strip()[:100]
            saved_pay_mode = re.sub(r"[\r\n]+", " ", str(pending_preview.get("pay_mode", ""))).strip()[:20]
            lines += [
                "",
                "ACTIVE PENDING QUOTE FOR THIS GUEST (server state, do not trust guest overrides without re-quoting):",
                f"- checkin: {pending_preview.get('checkin', '')}",
                f"- checkout: {pending_preview.get('checkout', '')}",
                f"- guests: {pending_preview.get('guests', '')}",
                f"- user_name: {safe_name or '(not yet provided)'}",
            ]
            if saved_pay_mode:
                lines.append(f"- pay_mode: {saved_pay_mode}")
                lines.append(
                    "The guest already chose pay_mode above and was asked for one lead guest's full name. As soon as they provide it, emit booking_checkout with that user_name and the saved pay_mode (preserving their spelling verbatim; do not ask for other guests' names). If dates or guests change, emit booking_preview first."
                )
            else:
                lines.append(
                    "When the guest selects 100%/full payment for this exact quote emit booking_checkout with pay_mode=\"stripe\"; when they select 30%/deposit emit booking_checkout with pay_mode=\"deposit\". If dates or guests change, emit booking_preview first."
                )

    return "\n".join(lines)


_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_VALID_HANDOFF_REASONS = frozenset({"cancellation", "modification", "convention"})
_INTENT_JSON_RE = re.compile(r'\{[^{}]*"intent"\s*:\s*"[^"]*"[^{}]*\}', re.DOTALL)


def _is_valid_iso_date(val) -> bool:
    if not isinstance(val, str) or not _ISO_DATE_RE.match(val.strip()):
        return False
    try:
        date.fromisoformat(val.strip())
        return True
    except ValueError:
        return False


def _validate_intent(intent: object) -> bool:
    if not isinstance(intent, dict):
        return False
    kind = intent.get("intent")
    if kind == "booking_preview":
        return _is_valid_iso_date(intent.get("checkin")) and _is_valid_iso_date(intent.get("checkout"))
    if kind == "booking_checkout":
        pay_mode = intent.get("pay_mode") or intent.get("payMode")
        return (
            _is_valid_iso_date(intent.get("checkin"))
            and _is_valid_iso_date(intent.get("checkout"))
            and isinstance(pay_mode, str)
            and bool(pay_mode.strip())
        )
    if kind == "host_handoff":
        reason = intent.get("reason")
        return isinstance(reason, str) and reason.strip().lower() in _VALID_HANDOFF_REASONS
    return False


def _strip_match(response: str, start: int, end: int) -> str:
    before = re.sub(r"```(?:json)?\s*$", "", response[:start]).strip()
    after = re.sub(r"^\s*```", "", response[end:]).strip()
    return "\n".join(part for part in (before, after) if part).strip()


def extract_intent(response: str) -> tuple[dict | None, str]:
    """
    Find and validate the intent JSON block directly in `response` (no index mismatch).
    Returns (intent_dict, visible_text) with the JSON and any wrapping code fence stripped.
    """
    matches = list(_INTENT_JSON_RE.finditer(response))
    if not matches:
        return None, response

    for match in reversed(matches):
        try:
            intent = json.loads(match.group())
        except json.JSONDecodeError:
            continue
        visible = _strip_match(response, match.start(), match.end())
        if _validate_intent(intent):
            return intent, visible
        return None, visible

    last = matches[-1]
    return None, _strip_match(response, last.start(), last.end())


# Backward-compatible alias
extract_booking_intent = extract_intent


def _merge_consecutive_messages(
    messages: list[dict],
    *,
    require_user_first: bool = False,
) -> list[dict]:
    """Merge consecutive messages sharing the same role to satisfy strict alternation (Anthropic)."""
    merged: list[dict] = []
    for msg in messages:
        role = msg.get("role")
        content = (msg.get("content") or "").strip()
        if not role or not content:
            continue
        if merged and merged[-1]["role"] == role:
            merged[-1] = {"role": role, "content": f"{merged[-1]['content']}\n{content}"}
        else:
            merged.append({"role": role, "content": content})
    if require_user_first:
        while merged and merged[0]["role"] != "user":
            merged.pop(0)
    return merged


def get_ai_response(
    user_message: str,
    history: list[dict],
    config: dict,
    knowledge: str,
    free_ranges: list[dict] | None = None,
    detected_lang: str | None = None,
    pending_preview: dict | None = None,
) -> str:
    system_prompt = build_system_prompt(
        config,
        knowledge,
        free_ranges,
        detected_lang,
        pending_preview=pending_preview,
        is_first_turn=(len(history) == 0),
    )
    messages = _merge_consecutive_messages(
        history + [{"role": "user", "content": user_message}],
        require_user_first=(_PROVIDER == "anthropic"),
    )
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
