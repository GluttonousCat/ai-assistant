"""Resolve verified concept memberships from Eastmoney's catalog and stock profiles."""

from concurrent.futures import ThreadPoolExecutor
import re

import requests
from bs4 import BeautifulSoup

from core.logger import get_logger

logger = get_logger(__name__)
_CATALOG = "https://data.eastmoney.com/center/"
_PROFILE = "https://emweb.securities.eastmoney.com/PC_HSF10/CoreConception/PageAjax"
_TIMEOUT = (4, 8)
_NON_THEMES = re.compile(
    r"昨日|最近|近[期日]|^20\d{2}|重仓|增仓|减仓|新进|[大小中微]盘|风格|^MSCI|罗素|^上证\d|^深证\d|"
    r"^中证\d|^HS\d|^QFII|^GDR|^AB股|^AH股|^创[业指].*[综成]|^深成|^科创板做市|标准普尔|破(净|发|增发)|"
    r"融资融券|[沪深]股通|股权[集中分散]|连续亏损|百元股|低价股|[高低]市[盈净]率|"
    r"题材股|东方财富热股|专精特新|趋势股|超跌股|反转股|高成长股"
)


def is_theme(name):
    return bool(name and (name == "近期摘帽" or not _NON_THEMES.search(name)))


def fetch_catalog():
    response = requests.get(_CATALOG, timeout=_TIMEOUT)
    response.raise_for_status()
    page = BeautifulSoup(response.content, "html.parser")
    tabs = [tab.get_text(strip=True) for tab in page.select(".bkselectorpop .pop_slider li")]
    sections = page.select(".bkselectorpop > .pop-cont")
    if "概念" not in tabs or len(tabs) != len(sections):
        raise ValueError("Missing Eastmoney concept catalog section")
    names = {link.get_text(strip=True) for link in sections[tabs.index("概念")].select('a[href^="/bkzj/BK"]')}
    if len(names) < 100:
        raise ValueError("Incomplete Eastmoney concept catalog")
    return {name for name in names if is_theme(name)}


def profile_concepts(payload, ts_code, catalog):
    rows = payload.get("ssbk")
    if not isinstance(rows, list) or not rows or any(row["SECUCODE"] != ts_code for row in rows):
        raise ValueError("Missing or mismatched Eastmoney stock profile")
    return list(dict.fromkeys(row["BOARD_NAME"] for row in rows if row["BOARD_NAME"] in catalog))


def fetch_memberships(codes):
    catalog = fetch_catalog()

    def fetch(code):
        symbol, exchange = code.split(".")
        try:
            response = requests.get(_PROFILE, params={"code": exchange + symbol}, timeout=_TIMEOUT)
            response.raise_for_status()
            return code, profile_concepts(response.json(), code, catalog)
        except (requests.RequestException, TypeError, ValueError, KeyError) as error:
            logger.debug("概念归属未取得 %s %s", code, type(error).__name__)
            return code, None

    with ThreadPoolExecutor(max_workers=6) as pool:
        return {code: tags for code, tags in pool.map(fetch, sorted(codes)) if tags is not None}
