from core.ai import build_system_prompt, detect_language, extract_booking_intent


def test_extract_booking_intent_present():
    response = (
        'Perfetto, preparo il link. '
        '{"intent": "booking_checkout", "checkin": "2026-06-10", "checkout": "2026-06-13", '
        '"guests": 2, "user_name": "Jane", "pay_mode": "deposit", "lang": "it"}'
    )
    intent, visible = extract_booking_intent(response)
    assert intent is not None
    assert intent["intent"] == "booking_checkout"
    assert intent["pay_mode"] == "deposit"
    assert "intent" not in visible
    assert "Perfetto" in visible


def test_extract_booking_intent_absent():
    response = "Hi, how can I help you?"
    intent, visible = extract_booking_intent(response)
    assert intent is None
    assert visible == response


def test_build_system_prompt_core_only():
    config = {
        "client": {"name": "Test B&B"},
        "modules": {"booking": False},
    }
    prompt = build_system_prompt(config, "Address: Via Roma 1")
    assert "Test B&B" in prompt
    assert "Address: Via Roma 1" in prompt
    assert "booking_checkout" not in prompt


def test_build_system_prompt_never_forces_italian_when_lang_unknown():
    config = {
        "client": {"name": "B&B Roma"},
        "modules": {"booking": True},
        "booking": {"max_guests": 2},
    }
    prompt = build_system_prompt(config, "knowledge", detected_lang=None)
    assert "Respond in this language code: it" not in prompt
    assert "NEVER force Italian" in prompt
    assert "booking_preview" in prompt
    assert "booking_checkout" in prompt
    assert "host_handoff" in prompt


def test_detect_language_first_message_all_five_languages():
    assert detect_language("Hi, is the room available from May 10 to 13?") == "en"
    assert detect_language("Hola, ¿tienen disponibilidad para 2 personas?") == "es"
    assert detect_language("Bonjour, la chambre est disponible en juin ?") == "fr"
    assert detect_language("Hallo, ist das Zimmer für 2 Personen frei?") == "de"
    assert detect_language("Ciao, avete disponibilità per 2 persone?") == "it"


def test_detect_language_ambiguous_uses_fallback():
    assert detect_language("10-13", fallback=None) is None
    assert detect_language("2", fallback="en") == "en"
