"""One market vocabulary: canonical spellings everywhere, legacy spellings mapped."""
import pytest

from tools.finance.report_vocab import FILE_NAME_MARKETS, FILE_NAME_MARKET_ALIASES, MARKETS, normalize_market


@pytest.mark.parametrize("value, expected", [
    ("台股", "TW股"), ("HK股", "H股"), (" 港股 ", "H股"), ("A股", "A股"), ("行业", "行业"),
    ("半导体", None), ("", None), (None, None),
])
def test_legacy_spellings_map_to_the_canonical_one(value, expected):
    assert normalize_market(value) == expected


def test_the_file_name_pass_files_industry_surveys_under_other():
    assert "行业" not in FILE_NAME_MARKETS and "TW股" in FILE_NAME_MARKETS
    assert set(MARKETS) - set(FILE_NAME_MARKETS) == {"行业"}
    assert normalize_market("行业", FILE_NAME_MARKETS, FILE_NAME_MARKET_ALIASES) == "其他"
    assert normalize_market("行业", FILE_NAME_MARKETS) is None
