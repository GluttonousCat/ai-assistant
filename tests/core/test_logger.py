"""A bucket file keeps its records when another process blocks rotation."""

import logging
import time
from logging.handlers import TimedRotatingFileHandler

from core import logger as log
from core.logger import BucketFileHandler

NAME = "core.test_rotation"


def attached(path):
    handler = BucketFileHandler(
        str(path), when="S", interval=3600, backupCount=3, encoding="utf-8", delay=True
    )
    handler.setFormatter(logging.Formatter("%(message)s"))
    logger = logging.getLogger(NAME)
    logger.setLevel(logging.INFO)
    logger.propagate = False
    logger.addHandler(handler)
    return logger, handler


def detached(logger, handler):
    logger.removeHandler(handler)
    handler.close()


def lines(path):
    return path.read_text(encoding="utf-8").splitlines()


def test_blocked_rotation_keeps_writing_and_retries_later(tmp_path, capsys):
    path = tmp_path / "jobs.log"
    logger, handler = attached(path)
    try:
        logger.info("before")
        attempts = []

        def refuse(source, dest):
            attempts.append(dest)
            raise PermissionError(32, "another process holds the file")

        handler.rotate = refuse
        handler.rolloverAt = int(time.time()) - 1
        logger.info("kept 1")
        logger.info("kept 2")
        assert len(attempts) == 1
        assert lines(path) == ["before", "kept 1", "kept 2"]
        err = capsys.readouterr().err
        assert "Logging error" not in err
        assert err.count("still held by another process") == 1

        handler._retry_at = 0
        logger.info("kept 3")
        assert len(attempts) == 2
        assert capsys.readouterr().err == ""

        del handler.rotate
        handler._retry_at = 0
        logger.info("after")
        rotated = sorted(p for p in tmp_path.iterdir() if p.name.startswith("jobs.log."))
        assert [lines(p) for p in rotated] == [["before", "kept 1", "kept 2", "kept 3"]]
        assert lines(path) == ["after"]
        assert "rotation resumed" in capsys.readouterr().err
    finally:
        detached(logger, handler)


def test_unexpected_rotation_error_is_reported_without_losing_the_record(
    tmp_path, capsys
):
    path = tmp_path / "jobs.log"
    logger, handler = attached(path)
    try:
        logger.info("before")

        def broken(source, dest):
            raise ValueError("bad namer")

        handler.rotate = broken
        handler.rolloverAt = int(time.time()) - 1
        logger.info("kept")
        assert lines(path)[-1] == "kept"
        assert "Logging error" in capsys.readouterr().err
    finally:
        detached(logger, handler)


def test_bucket_setup_installs_the_retrying_handler(tmp_path, monkeypatch):
    monkeypatch.setattr(log._LogManager, "_buckets", {})
    monkeypatch.setattr(log, "_project_root", lambda: tmp_path)
    monkeypatch.setattr(
        log, "_settings", lambda: {"level": "INFO", "dir": "logs", "backup_count": 30}
    )
    name = "wiring_probe_bucket"
    logger = log.get_logger(name)
    try:
        files = [h for h in logger.handlers if isinstance(h, logging.FileHandler)]
        assert len(files) == 1 and isinstance(files[0], BucketFileHandler)
        assert (tmp_path / "logs" / f"{name}.log").is_file()
    finally:
        for handler in list(logger.handlers):
            logger.removeHandler(handler)
            handler.close()
