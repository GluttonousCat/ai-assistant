"""Local files: any path for the machine's owner and local clients, the platform's own directories for the rest."""
from types import SimpleNamespace

import pytest

from harness.caller import Caller, as_caller
from harness.mcp.spec import ToolError
from harness.mcp.tools import reports


def platform(tmp_path, monkeypatch, readable_roots=()):
    from core import config

    def get(key, default=None):
        return list(readable_roots) if key == "agent.sandbox.readable_roots" else default

    monkeypatch.setattr(
        config, "get_config", lambda: SimpleNamespace(root_dir=str(tmp_path), get=get)
    )
    inside = tmp_path / "output" / "note.txt"
    inside.parent.mkdir()
    inside.write_text("平台内的文件", encoding="utf-8")
    outside = tmp_path / "docs" / "internal.md"
    outside.parent.mkdir()
    outside.write_text("内部文档里的真实地址" * 30, encoding="utf-8")
    return inside, outside


def test_owner_and_local_clients_keep_reading_any_file(tmp_path, monkeypatch):
    _, outside = platform(tmp_path, monkeypatch)

    assert reports.extract_document(str(outside))["file"] == "internal.md"
    with as_caller(Caller(scope="user-1-", role="admin")):
        assert reports.extract_document(str(outside))["chars"] > 200


def test_other_accounts_stay_inside_the_platform(tmp_path, monkeypatch):
    inside, outside = platform(tmp_path, monkeypatch)

    with as_caller(Caller(scope="user-5-", role="user")):
        assert reports.extract_document(str(inside))["excerpt"] == "平台内的文件"
        with pytest.raises(ToolError, match="output"):
            reports.extract_document(str(outside))
        with pytest.raises(ToolError, match="output"):
            reports.extract_pdf_tables(str(outside))


def test_configured_roots_extend_the_reachable_files(tmp_path, monkeypatch):
    extra = tmp_path / "shared"
    extra.mkdir()
    shared = extra / "report.txt"
    shared.write_text("共享目录里的文件", encoding="utf-8")
    platform(tmp_path, monkeypatch, readable_roots=(str(extra),))

    with as_caller(Caller(scope="user-5-", role="user")):
        assert reports.extract_document(str(shared))["excerpt"] == "共享目录里的文件"
