import pytest
from pathlib import Path
from config.loader import load_config, ConfigError

MINIMAL_CONFIG = """
client:
  name: "Test Client"
  timezone: "Europe/Rome"
modules:
  booking: false
  reminders: false
"""


def test_load_minimal_config(tmp_path):
    f = tmp_path / "config.yaml"
    f.write_text(MINIMAL_CONFIG)
    config = load_config(f)
    assert config["client"]["name"] == "Test Client"
    assert config["modules"]["booking"] is False


def test_env_var_substitution(tmp_path, monkeypatch):
    monkeypatch.setenv("MY_TOKEN", "abc123")
    f = tmp_path / "config.yaml"
    f.write_text('token: "${MY_TOKEN}"')
    config = load_config(f)
    assert config["token"] == "abc123"


def test_missing_env_var_raises(tmp_path):
    f = tmp_path / "config.yaml"
    f.write_text('token: "${NONEXISTENT_VAR_XYZ}"')
    with pytest.raises(ConfigError, match="NONEXISTENT_VAR_XYZ"):
        load_config(f)


def test_file_not_found_raises():
    with pytest.raises(ConfigError):
        load_config(Path("/nonexistent/config.yaml"))


REAL_CONFIG = Path(__file__).resolve().parent.parent / "config.yaml"


def _load_real_config(monkeypatch, host_phones: str | None = "Maria:+393331111111,Armando:+393332222222"):
    monkeypatch.delenv("WHATSAPP_PHONE_NUMBER_ID", raising=False)
    monkeypatch.delenv("WHATSAPP_VERIFY_TOKEN", raising=False)
    if host_phones is None:
        monkeypatch.delenv("HOST_PHONES", raising=False)
    else:
        monkeypatch.setenv("HOST_PHONES", host_phones)
    return load_config(REAL_CONFIG)


def test_config_yaml_has_bnb_roma_schema(monkeypatch):
    config = _load_real_config(monkeypatch)

    assert config["client"]["timezone"] == "Europe/Rome"
    assert config["bot_persona"]["name"] == "Giulia"
    assert config["bot_persona"]["declares_as_ai"] is True

    hosts = config["hosts"]
    assert hosts == [
        {"phone": "+393331111111", "name": "Maria"},
        {"phone": "+393332222222", "name": "Armando"},
    ]

    booking = config["booking"]
    assert booking["max_guests"] == 2
    assert booking["checkin_time"] == "15:00"
    assert booking["checkout_time"] == "10:00"
    assert booking["cancellation_policy"]["free_cancellation_days_before"] == 7

    # Dead whatsapp keys & hardcoded host phone numbers removed
    assert "whatsapp" not in config
    raw_yaml = REAL_CONFIG.read_text(encoding="utf-8")
    assert "3392937505" not in raw_yaml
    assert "3666820068" not in raw_yaml

    # Obsolete Google Calendar / local pricing / OTA / payment config removed
    assert "calendar_id" not in booking
    assert "calendar_owner_email" not in booking
    assert "pricing_periods" not in booking
    assert "minimum_stay_periods" not in booking
    assert "payment_mode" not in config
    assert "deposit_percentage" not in config
    assert "payments" not in config
    assert "ota" not in config
    assert config["reminders"]["hours_before"] == 48


def test_config_yaml_hosts_env_unset_and_plain_numbers(monkeypatch):
    empty_cfg = _load_real_config(monkeypatch, host_phones=None)
    assert empty_cfg["hosts"] == []

    plain_cfg = _load_real_config(monkeypatch, host_phones="+39 333 1111111, +39 333 2222222")
    assert plain_cfg["hosts"] == [
        {"phone": "+39 333 1111111", "name": "Host 1"},
        {"phone": "+39 333 2222222", "name": "Host 2"},
    ]


def test_load_config_reads_utf8_and_env_defaults(tmp_path, monkeypatch):
    monkeypatch.delenv("OPT_VAR", raising=False)
    f = tmp_path / "config.yaml"
    f.write_text('client:\n  name: "B&B Prati — Città Eterna"\nopt: "${OPT_VAR:-fallback}"\n', encoding="utf-8")
    cfg = load_config(f)
    assert cfg["client"]["name"] == "B&B Prati — Città Eterna"
    assert cfg["opt"] == "fallback"
