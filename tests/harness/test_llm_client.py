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
