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


def test_extract_intent_fenced_json_without_index_mismatch():
    response = (
        "Certo, controllo subito!\n"
        "```json\n"
        '{"intent": "booking_preview", "checkin": "2026-07-10", "checkout": "2026-07-13", '
        '"guests": 2, "user_name": "Mario Rossi", "lang": "it"}\n'
        "```"
    )
    intent, visible = extract_booking_intent(response)
    assert intent is not None
    assert intent["intent"] == "booking_preview"
    assert visible == "Certo, controllo subito!"
    assert "{" not in visible and "```" not in visible


def test_extract_intent_rejects_missing_or_invalid_required_fields():
    bad_cases = [
        'Dimmi le date. {"intent": "booking_preview", "checkin": "2026-07-10"}',
        'Controllo. {"intent": "booking_preview", "checkin": "2026-02-31", "checkout": "2026-03-02"}',
        'Procedo. {"intent": "booking_checkout", "checkin": "2026-07-10", "checkout": "2026-07-13"}',
        'Avviso gli host. {"intent": "host_handoff", "reason": "unknown_reason"}',
        'Ok. {"intent": "bogus_intent"}',
    ]
    for resp in bad_cases:
        intent, visible = extract_booking_intent(resp)
        assert intent is None
        assert "intent" not in visible


def test_merge_consecutive_user_messages_for_anthropic(mocker):
    from core import ai as ai_mod

    fake_client = mocker.MagicMock()
    fake_client.messages.create.return_value = mocker.MagicMock(
        content=[mocker.MagicMock(text="Ciao!")]
    )
    mocker.patch.object(ai_mod, "_PROVIDER", "anthropic")
    mocker.patch.object(ai_mod, "get_client", return_value=fake_client)

    history = [
        {"role": "assistant", "content": "Proactive note"},
        {"role": "user", "content": "Primo messaggio"},
        {"role": "user", "content": "Secondo messaggio"},
    ]
    out = ai_mod.get_ai_response(
        user_message="Terzo messaggio",
        history=history,
        config={"client": {"name": "B&B Roma"}, "modules": {"booking": False}},
        knowledge="",
    )
    assert out == "Ciao!"
    sent_messages = fake_client.messages.create.call_args.kwargs["messages"]
    assert sent_messages == [
        {"role": "user", "content": "Primo messaggio\nSecondo messaggio\nTerzo messaggio"}
    ]


def test_get_ai_response_switches_intro_prompt_after_first_turn(mocker):
    from core import ai as ai_mod

    fake_client = mocker.MagicMock()
    fake_client.messages.create.return_value = mocker.MagicMock(
        content=[mocker.MagicMock(text="Ciao!")]
    )
    mocker.patch.object(ai_mod, "_PROVIDER", "anthropic")
    mocker.patch.object(ai_mod, "get_client", return_value=fake_client)
    cfg = {
        "client": {"name": "B&B Roma"},
        "modules": {"booking": False},
        "bot_persona": {"name": "Giulia", "declares_as_ai": True},
    }

    ai_mod.get_ai_response("Ciao", [], cfg, "")
    first_system = fake_client.messages.create.call_args.kwargs["system"]
    assert "first reply ONLY" in first_system

    ai_mod.get_ai_response(
        "Quanto costa?",
        [{"role": "user", "content": "Ciao"}, {"role": "assistant", "content": "Ciao! Sono Giulia."}],
        cfg,
        "",
    )
    later_system = fake_client.messages.create.call_args.kwargs["system"]
    assert "DO NOT repeat your greeting" in later_system

