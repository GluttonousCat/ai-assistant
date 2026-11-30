"""Controlled vocabulary of the report market field: the one definition every writer shares.

Stored rows keep the spelling they were saved with (older rows say 台股); readers map it.
"""
from __future__ import annotations

from typing import Optional, Tuple

# "行业" is a market of its own: deep extraction files industry surveys there.
MARKETS: Tuple[str, ...] = (
    "A股", "H股", "TW股", "日股", "韩股", "美股", "欧洲股", "东南亚股",
    "宏观", "商品", "行业", "其他",
)
# The file-name pass has no body to tell an industry survey by, so it files them under 其他.
FILE_NAME_MARKETS: Tuple[str, ...] = tuple(market for market in MARKETS if market != "行业")
FILE_NAME_MARKET_ALIASES = {"行业": "其他"}
# Spellings that older rows and some models still use.
MARKET_ALIASES = {"台股": "TW股", "HK股": "H股", "港股": "H股"}


def normalize_market(value, allowed=MARKETS, extra_aliases=None) -> Optional[str]:
    """The canonical label for a model value, or None when it is outside the vocabulary."""
    text = str(value or "").strip()
    text = {**MARKET_ALIASES, **(extra_aliases or {})}.get(text, text)
    return text if text in allowed else None
