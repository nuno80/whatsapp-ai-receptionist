from core.phone import normalize_phone


def test_italy_adds_country_code():
    assert normalize_phone("3331234567") == "393331234567"
    assert normalize_phone("340123456") == "39340123456"

def test_removes_plus_and_zeros():
    assert normalize_phone("+393331234567") == "393331234567"
    assert normalize_phone("00393331234567") == "393331234567"

def test_handles_spaces():
    assert normalize_phone("+39 333 123 4567") == "393331234567"


def test_international_numbers_starting_with_3_not_corrupted():
    assert normalize_phone("+32 470 12345") == "3247012345"
    assert normalize_phone("0032 2 123 45 67") == "3221234567"
    assert normalize_phone("+36 20 123 456") == "3620123456"
    assert normalize_phone("+353 87 12345") == "3538712345"
    assert normalize_phone("003538712345") == "3538712345"


def test_empty_and_whitespace():
    assert normalize_phone("") == ""
    assert normalize_phone("   ") == ""
    assert normalize_phone("+- ") == ""
