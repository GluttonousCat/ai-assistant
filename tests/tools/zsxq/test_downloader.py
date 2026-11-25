# -*- encoding: utf-8 -*-
"""tools/zsxq/downloader unit tests: temporary SQLite and download directory, no network"""
from __future__ import annotations

import os
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from tools.zsxq import downloader
from tools.zsxq.downloader import FileDownloader


@pytest.fixture
def downloader_(tmp_path):
    instance = FileDownloader("cookie", "1", db_path=str(tmp_path / "files.db"),
                              download_dir=str(tmp_path / "downloads"))
    yield instance
    instance.close()


def _write(path, size):
    with open(path, "wb") as f:
        f.write(b"x" * size)
    return path


def test_same_name_file_of_another_size_gets_its_own_copy(downloader_):
    # The sanitizer drops the colon, so both names map to the same file name.
    first = _write(os.path.join(downloader_.download_dir, "高盛-英伟达目标价.pdf"), 100)
    assert downloader_._local_path(1, "高盛-英伟达：目标价.pdf", 100) == first
    other = downloader_._local_path(2, "高盛-英伟达目标价.pdf", 200)
    assert other == os.path.join(downloader_.download_dir, "2_高盛-英伟达目标价.pdf")
    assert not os.path.exists(other) and os.path.getsize(first) == 100


def test_failed_download_waits_longer_after_each_failure(downloader_):
    db = downloader_.db
    db.add_file(1, None, "a.pdf", 10)
    db.add_file(2, None, "b.pdf", 10)
    db.commit()
    db.update_status(1, "failed")
    db.update_status(2, "failed")
    assert db.get_retry_files() == []          # just failed: wait at least an hour
    db.cursor.execute("UPDATE files SET download_time = datetime('now', '-2 hours') WHERE file_id = 1")
    db.cursor.execute("UPDATE files SET download_time = datetime('now', '-13 hours'), fail_count = 2 "
                      "WHERE file_id = 2")
    db.commit()
    assert [row[0] for row in db.get_retry_files()] == [2, 1]     # longest-waiting first
    db.cursor.execute("UPDATE files SET fail_count = 9 WHERE file_id = 1")
    db.commit()
    assert [row[0] for row in db.get_retry_files()] == [2]        # the ninth failure waits the capped week


def test_retry_downloads_what_is_due_and_records_its_own_path(downloader_, monkeypatch):
    db = downloader_.db
    db.add_file(7, None, "a.pdf", 3)
    db.commit()
    db.update_status(7, "failed")
    db.cursor.execute("UPDATE files SET download_time = datetime('now', '-2 hours') WHERE file_id = 7")
    db.commit()
    monkeypatch.setattr(downloader_, "download_file", lambda info: True)
    assert downloader_.download_retry(limit=3) == {"total": 1, "success": 1, "failed": 0}
    row = db.get_file_by_id(7)
    assert (row["download_status"], row["local_path"]) == (
        "completed", os.path.join(downloader_.download_dir, "a.pdf"))
    assert downloader_.download_retry(limit=3) == {"total": 0, "success": 0, "failed": 0}


def test_replaced_download_is_requested_again_without_touching_its_replacement(downloader_):
    db = downloader_.db
    db.add_file(1, None, "a.pdf", 10)
    db.add_file(2, None, "a.pdf", 20)
    db.add_file(3, None, "b.pdf", 5)
    db.commit()
    shared = _write(os.path.join(downloader_.download_dir, "a.pdf"), 20)     # file 2 replaced file 1
    own = _write(os.path.join(downloader_.download_dir, "3_b.pdf"), 5)
    db.update_status(1, "completed", shared)
    db.update_status(2, "completed", shared)
    db.update_status(3, "completed", own)
    assert downloader_.requeue_replaced() == 1
    assert db.get_file_by_id(1)["download_status"] == "failed"
    assert db.get_file_by_id(2)["download_status"] == "completed"
    assert db.get_file_by_id(3)["download_status"] == "completed"
    assert downloader_.requeue_replaced() == 0


def test_failed_download_logs_its_reason(downloader_, monkeypatch):
    logger = Mock()
    monkeypatch.setattr(downloader, "logger", logger)
    monkeypatch.setattr(downloader_, "get_download_url", lambda file_id: "https://example.invalid/file")
    monkeypatch.setattr(downloader_, "session", SimpleNamespace(get=lambda *args, **kwargs: SimpleNamespace(status_code=404)))
    assert downloader_.download_file({"file": {"id": 5, "name": "a.pdf", "size": 10}}) is False
    assert "file_id=5" in logger.warning.call_args.args[0]
    assert "HTTP 404" in logger.warning.call_args.args[0]
