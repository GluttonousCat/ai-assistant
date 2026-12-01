"""History replays the question that was asked, and only the caller's own conversations."""
import json
import os
from types import SimpleNamespace

from harness.caller import Caller, as_caller
from harness.mcp.tools.entity import get_session_history


def write_turn(root, name, question, answer, modified):
    path = root / "logs" / "trajectories" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    records = [
        {"event": "turn_start", "session": name.split("_")[0], "text": question,
         "ts": "2026-11-30T09:00:00.000"},
        {"event": "delta", "data": {"text": answer}, "ts": "2026-11-30T09:00:02.000"},
    ]
    path.write_text(
        "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records), encoding="utf-8"
    )
    os.utime(path, (modified, modified))


def three_conversations(tmp_path, monkeypatch):
    from core import config

    monkeypatch.setattr(config, "get_config", lambda: SimpleNamespace(root_dir=str(tmp_path)))
    base = 1_800_000_000
    write_turn(tmp_path, "user-1-a_20261130_090000_000000.jsonl", "茅台怎么样", "长期看好", base)
    write_turn(tmp_path, "user-2-b_20261130_090100_000000.jsonl", "别人的问题", "别人的回答", base + 10)
    write_turn(tmp_path, "group-chat_20261130_090200_000000.jsonl", "群里的问题", "群里的回答", base + 20)


def test_the_turn_start_text_is_the_question(tmp_path, monkeypatch):
    three_conversations(tmp_path, monkeypatch)

    local = get_session_history()
    assert [(t["question"], t["answer_brief"]) for t in local["turns"]] == [
        ("群里的问题", "群里的回答"),
        ("别人的问题", "别人的回答"),
        ("茅台怎么样", "长期看好"),
    ]
    assert get_session_history(keyword="茅台")["count"] == 1


def test_web_accounts_and_chats_only_see_their_own_turns(tmp_path, monkeypatch):
    three_conversations(tmp_path, monkeypatch)

    with as_caller(Caller(scope="user-1-", role="user")):
        mine = get_session_history()
    assert [t["question"] for t in mine["turns"]] == ["茅台怎么样"]

    with as_caller(Caller(scope="user-2-", role="user")):
        theirs = get_session_history()
    assert [t["question"] for t in theirs["turns"]] == ["别人的问题"]

    with as_caller(Caller(scope="group-chat_")):
        chat = get_session_history()
    assert [t["question"] for t in chat["turns"]] == ["群里的问题"]
