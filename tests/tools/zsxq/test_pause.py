# -*- encoding: utf-8 -*-
"""The gate in front of the group's servers: no network, the pause file under a temporary folder."""
from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace

import pytest
import requests

from core.offpeak import local_time
from tools.zsxq import pause
from tools.zsxq.crawler import ZSXQCrawler
from tools.zsxq.downloader import FileDownloader


@pytest.fixture
def cookie(monkeypatch):
    """The cookie the pause recognises; change it to stand for the owner's fix."""
    current = SimpleNamespace(value="cookie-a")
    monkeypatch.setattr(pause, "get_config", lambda: SimpleNamespace(zsxq_cookie=current.value))
    return current


def _network(monkeypatch, status):
    """Replace the network: every request answers with ``status`` (a number, or one
    number per request in turn) and is counted."""
    sent = []

    def answer(self, method, url, **kwargs):
        sent.append(url)
        response = requests.Response()
        response.status_code = status.pop(0) if isinstance(status, list) else status
        return response

    monkeypatch.setattr(requests.Session, "request", answer)
    return sent


def test_one_refused_answer_stops_every_further_request(monkeypatch, cookie):
    sent = _network(monkeypatch, 401)
    pause.ZSXQSession().get("https://api.zsxq.com/v2/groups/1/files", params={"count": 20})
    held = pause.state()
    assert held["reason"] == "HTTP 401 GET /v2/groups/1/files" and held["cookie"] == pause._digest()
    assert "cookie-a" not in pause._file().read_text(encoding="utf-8")      # only a digest is kept
    for url in ("https://api.zsxq.com/v2/files/1/download_url", "https://files.zsxq.com/report.pdf"):
        with pytest.raises(pause.Paused):
            pause.ZSXQSession().get(url)                                     # a crawler started later reads the same file
    assert len(sent) == 1
    pause.ZSXQSession().get("https://example.com/elsewhere")                 # other servers are not ours to avoid
    assert len(sent) == 2


def test_only_a_refused_account_pauses(monkeypatch, cookie):
    _network(monkeypatch, 500)
    pause.ZSXQSession().get("https://api.zsxq.com/v2/groups/1/topics")
    assert pause.state() is None
    for status in (401, 403, 405):
        _network(monkeypatch, status)
        pause.ZSXQSession().get("https://api.zsxq.com/v2/groups/1/topics")
        assert pause.state()["reason"] == f"HTTP {status} GET /v2/groups/1/topics"
        pause.resume()


def test_the_pause_ends_with_a_new_cookie_its_time_or_a_hand(monkeypatch, cookie):
    record = pause.pause("手动暂停")
    assert pause.state() == record and record["until"] is None
    assert pause.pause("再次暂停")["since"] == record["since"]                # when it began stays
    cookie.value = "cookie-b"
    assert pause.state() is None and not pause._file().exists()              # the cookie was replaced: back to work
    cookie.value = "cookie-a"
    soon = (local_time() + timedelta(hours=1)).isoformat()
    assert pause.pause("HTTP 401 GET /x", until=soon)["until"] == soon and pause.state()
    pause.pause("HTTP 401 GET /x", until=(local_time() - timedelta(minutes=1)).isoformat())
    assert pause.state() is None                                            # its time was up
    pause.pause("HTTP 401 GET /x")
    assert pause.resume()["reason"] == "HTTP 401 GET /x" and pause.state() is None
    assert pause.resume() is None


def test_crawler_and_downloader_ask_nothing_and_fail_no_file(tmp_path, monkeypatch, cookie):
    sent = _network(monkeypatch, 200)
    pause.pause("手动暂停")
    crawler = ZSXQCrawler("cookie-a", "1", db_path=str(tmp_path / "topics.db"))
    assert crawler.fetch_topics() is None and crawler.fetch_comments(1) is None
    downloader = FileDownloader("cookie-a", "1", db_path=str(tmp_path / "files.db"),
                                download_dir=str(tmp_path / "downloads"))
    downloader.db.add_file(1, None, "a.pdf", 10)
    downloader.db.commit()
    assert downloader.fetch_file_list() is None and downloader.get_download_url(1) is None
    assert downloader.download_pending(1)["paused"] is True and downloader.download_retry()["paused"] is True
    assert downloader.db.get_stats() == {"files": 1, "pending": 1, "completed": 0, "failed": 0}
    assert sent == []
    downloader.close()


def test_manual_crawl_and_download_routes_wait_with_the_scheduled_ones(cookie):
    from fastapi import HTTPException

    from api.router import zsxq_open

    assert zsxq_open() is None
    pause.pause("HTTP 401 GET /v2/groups/1/files")
    with pytest.raises(HTTPException) as refused:
        zsxq_open()
    assert refused.value.status_code == 423 and "星球请求已暂停" in refused.value.detail
