"""An unusable model answer must never be mistaken for "this report has no segment"."""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from skills.beta_alpha.analysis import chain_extract

PROMPT = "提取环节 {report_text}"


def wired(monkeypatch, answer):
    store = SimpleNamespace(
        extraction_text=Mock(return_value={"content_text": "正文"}), replace_segments=Mock()
    )
    monkeypatch.setattr(chain_extract, "chain_store", store)
    monkeypatch.setattr(
        chain_extract, "get_extract_llm", lambda: SimpleNamespace(invoke=Mock(return_value=answer))
    )
    return store


@pytest.mark.parametrize("answer", ["", "先分析一下这份研报……", '{"segments": "上游"}'])
def test_an_unusable_answer_keeps_the_stored_segments(monkeypatch, answer):
    store = wired(monkeypatch, answer)
    assert chain_extract.extract_chain(7, PROMPT) == 0
    store.replace_segments.assert_not_called()


def test_an_unusable_answer_is_retried_when_the_caller_asks(monkeypatch):
    wired(monkeypatch, "")
    with pytest.raises(RuntimeError, match="链抽取失败"):
        chain_extract.extract_chain(7, PROMPT, retry_errors=True)


def test_an_explicit_empty_list_still_replaces_the_old_rows(monkeypatch):
    store = wired(monkeypatch, '{"segments": []}')
    assert chain_extract.extract_chain(7, PROMPT) == 0
    store.replace_segments.assert_called_once_with(7, [])
