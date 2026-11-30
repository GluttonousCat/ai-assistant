from types import SimpleNamespace

import httpx
import pytest
from openai import APIConnectionError

from core import offpeak
from harness import llm

REQUEST = httpx.Request("POST", "http://example.invalid/chat/completions")


def client_answered_by(create, monkeypatch):
    monkeypatch.setattr(llm.time, "sleep", lambda seconds: None)
    client = llm.LLMClient(purpose="extract")
    fake = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    fake.with_options = lambda **options: fake
    client.client = fake
    return client


def test_background_call_retries_a_transient_fault_and_keeps_the_window_gate(monkeypatch):
    calls = []
    clock = [True]

    def create(**kwargs):
        calls.append(kwargs)
        clock[0] = len(calls) < 2          # the window closes during the second try
        raise APIConnectionError(request=REQUEST)

    monkeypatch.setattr(offpeak, "is_offpeak", lambda: clock[0])
    client = client_answered_by(create, monkeypatch)
    with offpeak.background_models():
        with pytest.raises(offpeak.OffPeakEnded):
            client.invoke("研报正文")
    assert len(calls) == 2                 # one retry, then the closed window stops the loop


def test_background_call_recovers_when_the_provider_comes_back(monkeypatch):
    calls = []

    def create(**kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise APIConnectionError(request=REQUEST)
        return SimpleNamespace(usage=None, choices=[SimpleNamespace(message=SimpleNamespace(content="ok"))])

    monkeypatch.setattr(offpeak, "is_offpeak", lambda: True)
    client = client_answered_by(create, monkeypatch)
    with offpeak.background_models():
        assert client.invoke("研报正文") == "ok"
    assert len(calls) == 2


def test_other_failures_and_foreground_calls_are_not_retried(monkeypatch):
    calls = []

    def create(**kwargs):
        calls.append(1)
        raise APIConnectionError(request=REQUEST)

    monkeypatch.setattr(offpeak, "is_offpeak", lambda: True)
    client = client_answered_by(create, monkeypatch)
    with pytest.raises(APIConnectionError):          # daytime: the SDK owns retries
        client.invoke("研报正文")
    assert len(calls) == 1


def _chunk(content=None, calls=(), usage=None):
    from openai.types.chat import ChatCompletionChunk
    return ChatCompletionChunk.model_validate({
        "id": "c", "object": "chat.completion.chunk", "created": 0, "model": "m",
        "choices": [{"index": 0, "delta": {"content": content, "tool_calls": list(calls)}, "finish_reason": None}],
        "usage": usage,
    })


def test_stream_with_tools_joins_tool_call_fragments_and_meters_usage(monkeypatch):
    from core import metrics

    seen, texts = [], []

    def create(**kwargs):
        seen.append(kwargs)
        return iter([
            _chunk("想"),                      # a narration fragment arrives first
            _chunk(calls=[{"index": 0, "id": "call_1", "type": "function",
                           "function": {"name": "query", "arguments": '{"a": '}}]),
            _chunk(calls=[{"index": 0, "function": {"arguments": "1}"}}]),
            _chunk(usage={"prompt_tokens": 120, "completion_tokens": 7,
                          "total_tokens": 127}),          # usage rides on the last chunk
        ])

    client = client_answered_by(create, monkeypatch)
    before = metrics.snapshot()["llm"].get("extract", {})
    message = client.stream_with_tools([{"role": "user", "content": "研报正文"}],
                                       [{"function": {"name": "query"}}], texts.append)
    [(call)] = message.tool_calls
    assert (message.content, texts) == ("想", ["想"])
    assert (call.id, call.function.name, call.function.arguments) == ("call_1", "query", '{"a": 1}')
    assert seen[0]["stream"] is True and seen[0]["stream_options"] == {"include_usage": True}
    after = metrics.snapshot()["llm"]["extract"]
    assert after["calls"] - before.get("calls", 0) == 1
    assert after["pt"] - before.get("pt", 0) == 120 and after["ct"] - before.get("ct", 0) == 7


def test_stream_cut_off_before_the_end_is_metered_as_a_failure(monkeypatch):
    from core import metrics

    def create(**kwargs):
        def chunks():
            yield _chunk("写了一半")
            raise APIConnectionError(request=REQUEST)
        return chunks()

    client = client_answered_by(create, monkeypatch)
    before = metrics.snapshot()["llm"].get("extract", {})
    with pytest.raises(APIConnectionError):
        "".join(client.stream("研报正文"))
    after = metrics.snapshot()["llm"]["extract"]
    assert after["fails"] - before.get("fails", 0) == 1


def test_a_text_stream_asks_for_usage_and_meters_it(monkeypatch):
    from core import metrics

    seen = []

    def create(**kwargs):
        seen.append(kwargs)
        return iter([
            _chunk("甲"),
            _chunk("乙"),
            _chunk(usage={"prompt_tokens": 3000, "completion_tokens": 20,
                          "total_tokens": 3020}),        # the usage chunk carries no choices
        ])

    client = client_answered_by(create, monkeypatch)
    before = metrics.snapshot()["llm"].get("extract", {})
    assert "".join(client.stream("研报正文")) == "甲乙"
    assert seen[0]["stream_options"] == {"include_usage": True}
    after = metrics.snapshot()["llm"]["extract"]
    assert after["pt"] - before.get("pt", 0) == 3000 and after["ct"] - before.get("ct", 0) == 20


def test_a_purpose_overrides_the_global_budget_and_thinking_switch(monkeypatch):
    values = {"llm.max_tokens": 32768, "llm.enable_thinking": True,
              "llm.models.nl2sql.max_tokens": 4096, "llm.models.nl2sql.enable_thinking": False}
    monkeypatch.setattr(llm, "get_config", lambda: SimpleNamespace(
        get=lambda key, default=None: values.get(key, default),
        llm_model_for=lambda purpose: "m", llm_model_override=lambda purpose: {},
        openai_api_key="key", openai_base_url="http://example.invalid/v1"))
    fast = llm.LLMClient(purpose="nl2sql")._default_kwargs()
    deep = llm.LLMClient(purpose="agent")._default_kwargs()
    assert (fast["max_tokens"], fast["extra_body"]) == (4096, {"enable_thinking": False})
    assert (deep["max_tokens"], deep["extra_body"]) == (32768, {"enable_thinking": True})
