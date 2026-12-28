import re


def normalize_phone(phone: str) -> str:
    """
    Normalize phone numbers for WhatsApp API.
    Forces IT country code (39) for local numbers starting with '3' (9-10 digits)
    without an explicit international prefix ('+' or '00').
    """
    if not phone:
        return phone

    trimmed = phone.strip()
    if not trimmed:
        return ""

    has_intl_prefix = trimmed.startswith("+") or trimmed.startswith("00")
    digits = re.sub(r"\D", "", trimmed)
    if not digits:
        return ""

    if trimmed.startswith("00"):
        digits = digits[2:]

    if not has_intl_prefix and digits.startswith("3") and len(digits) in (9, 10):
        return "39" + digits

    return digits
