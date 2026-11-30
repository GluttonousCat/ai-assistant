"""The file-name pass reads, calls the model, then writes: no connection is held in between."""
from types import SimpleNamespace
from unittest.mock import Mock

from tools.finance import report_meta_analysis as metadata


def answer(text):
    return Mock(choices=[Mock(message=Mock(content=text))])


def wired(monkeypatch, events, reply):
    def read(report_id):
        events.append("read")
        return {"report_id": report_id, "file_name": "高盛-半导体展望.pdf"}

    def create(**kwargs):
        events.append("model")
        return answer(reply)

    def save(report_id, fields):
        events.append(("save", fields))

    client = Mock()
    client.chat.completions.create.side_effect = create
    monkeypatch.setattr(metadata, "ensure_meta_columns", lambda: None)
    monkeypatch.setattr(
        metadata, "get_config",
        lambda: SimpleNamespace(openai_api_key="key", get=lambda key, default=None: default),
    )
    monkeypatch.setattr(metadata, "_get_llm", lambda: (client, "model"))
    monkeypatch.setattr(metadata, "check_model_window", lambda: False)
    monkeypatch.setattr(metadata.report_analysis, "file_name_source", read)
    monkeypatch.setattr(metadata.report_analysis, "save_file_meta", save)


def test_the_model_runs_between_two_short_transactions(monkeypatch):
    events = []
    wired(monkeypatch, events, '{"title": "半导体展望", "org": "高盛", "industry": "半导体"}')

    assert metadata.analyze_report_meta(7) is True
    assert events[0] == "read" and events[1] == "model"
    saved = events[2]
    assert saved[0] == "save" and saved[1]["title"] == "半导体展望" and saved[1]["org_name"] == "高盛"


def test_an_unparsable_answer_writes_nothing(monkeypatch):
    events = []
    wired(monkeypatch, events, "")

    assert metadata.analyze_report_meta(7) is False
    assert events == ["read", "model"]
