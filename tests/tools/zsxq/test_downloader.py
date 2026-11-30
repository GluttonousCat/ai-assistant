# -*- encoding: utf-8 -*-
"""tools/zsxq/downloader unit tests: temporary SQLite and download directory, no network"""
from __future__ import annotations

import os
import sqlite3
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
    assert db.get_stats() == {"files": 2, "pending": 0, "completed": 0, "failed": 2}
    assert db.count_by_status("failed") == 2
    assert db.get_retry_files() == []          # just failed: wait at least an hour
    db.cursor.execute("UPDATE files SET download_time = datetime('now', '-2 hours') WHERE file_id = 1")
    db.cursor.execute("UPDATE files SET download_time = datetime('now', '-13 hours'), fail_count = 2 "
                      "WHERE file_id = 2")
    db.commit()
    assert [row[0] for row in db.get_retry_files()] == [2, 1]     # longest-waiting first
    db.cursor.execute("UPDATE files SET fail_count = 9 WHERE file_id = 1")
    db.commit()
    assert [row[0] for row in db.get_retry_files()] == [2]        # the ninth failure waits the capped week


def test_file_store_lists_what_one_day_added_newest_first(downloader_):
    db = downloader_.db
    db.add_file(1, None, "a.pdf", 10, create_time="2026-11-30T08:00:00+08:00")
    db.add_file(2, None, "b.pdf", 2048, create_time="2026-11-30T09:00:00+08:00")
    db.add_file(3, None, "c.pdf", 5, create_time="2026-11-29T09:00:00+08:00")
    db.commit()
    added = db.get_files_added_on("2026-11-30")
    assert [(row["file_id"], row["name"], row["size"]) for row in added] == [(2, "b.pdf", 2048), (1, "a.pdf", 10)]


def test_retry_downloads_what_is_due_and_records_its_own_path(downloader_, monkeypatch):
    db = downloader_.db
    db.add_file(7, None, "a.pdf", 3)
    db.commit()
    db.update_status(7, "failed")
    db.cursor.execute("UPDATE files SET download_time = datetime('now', '-2 hours') WHERE file_id = 7")
    db.commit()
    monkeypatch.setattr(downloader_, "download_file", lambda info: None)
    assert downloader_.download_retry(limit=3) == {"total": 1, "success": 1, "failed": 0}
    row = db.get_file_by_id(7)
    assert (row["download_status"], row["local_path"]) == (
        "completed", os.path.join(downloader_.download_dir, "a.pdf"))
    assert downloader_.download_retry(limit=3) == {"total": 0, "success": 0, "failed": 0}


def test_failed_retry_stays_on_record_with_its_reason(downloader_, monkeypatch):
    db = downloader_.db
    db.add_file(8, None, "b.pdf", 4)
    db.commit()
    db.update_status(8, "failed", error="HTTP 503")
    db.cursor.execute("UPDATE files SET download_time = datetime('now', '-2 hours') WHERE file_id = 8")
    db.commit()
    monkeypatch.setattr(downloader_, "download_file", lambda info: "file_id=8 b.pdf HTTP 404")
    assert downloader_.download_retry(limit=3) == {"total": 1, "success": 0, "failed": 1}
    row = db.get_file_by_id(8)
    assert (row["download_status"], row["fail_count"], row["last_error"]) == ("failed", 2, "file_id=8 b.pdf HTTP 404")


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
    assert (db.get_file_by_id(1)["download_status"], db.get_file_by_id(1)["last_error"]) == (
        "failed", "文件被同名下载替换，重新下载")
    assert db.get_file_by_id(2)["download_status"] == "completed"
    assert db.get_file_by_id(3)["download_status"] == "completed"
    assert downloader_.requeue_replaced() == 0


def test_failed_download_logs_its_reason(downloader_, monkeypatch):
    logger = Mock()
    monkeypatch.setattr(downloader, "logger", logger)
    monkeypatch.setattr(downloader_, "get_download_url", lambda file_id: "https://example.invalid/file")
    monkeypatch.setattr(downloader_, "session", SimpleNamespace(get=lambda *args, **kwargs: SimpleNamespace(status_code=404)))
    reason = downloader_.download_file({"file": {"id": 5, "name": "a.pdf", "size": 10}})
    assert reason == "file_id=5 a.pdf HTTP 404"
    assert logger.warning.call_args.args[0] == f"下载失败: {reason}"


def test_database_from_before_the_failure_columns_gets_them(tmp_path):
    from storage.sqlite.files import FilesDatabase

    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE files (file_id INTEGER PRIMARY KEY, topic_id INTEGER, name TEXT, size INTEGER, "
                 "hash TEXT, download_count INTEGER DEFAULT 0, create_time TEXT, "
                 "download_status TEXT DEFAULT 'pending', local_path TEXT, download_time TIMESTAMP, "
                 "created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)")
    conn.commit()
    conn.close()
    db = FilesDatabase(str(path))
    db.add_file(1, None, "a.pdf", 10)
    db.commit()
    db.update_status(1, "failed", error="HTTP 404")
    assert (db.get_file_by_id(1)["fail_count"], db.get_file_by_id(1)["last_error"]) == (1, "HTTP 404")


def test_progress_reaches_the_tools_log_instead_of_print(downloader_, monkeypatch, capsys):
    """The monitor page reads the bucket logs; print only reached the stdout capture."""
    seen = Mock()
    monkeypatch.setattr(downloader, "logger", seen)
    callback = Mock()

    downloader_.log_callback = callback
    downloader_.log("📥 话题附件: 研报.pdf")
    seen.info.assert_called_once_with("📥 话题附件: 研报.pdf")
    callback.assert_called_once_with("📥 话题附件: 研报.pdf")
    assert capsys.readouterr().out == ""
