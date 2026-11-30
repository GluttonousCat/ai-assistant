from __future__ import annotations

import asyncio
import json
import logging
from types import SimpleNamespace

import aiohttp
import pytest


@pytest.fixture
def quiet_bridge_logger(monkeypatch):
    """Fake "online" lines must not land in the production job log."""
    logger = logging.getLogger("jobs.runtime.wecom_bot")
    monkeypatch.setattr(logger, "level", logger.level)
    logger.setLevel(logging.CRITICAL)


def test_bridge_answer_follows_replaced_deltas(monkeypatch):
    """The WeCom bubble is rebuilt from deltas, so a replaced answer must drop the narration before it."""
    from harness import loop
    from workflows.runtime.wecom_bot import WecomBotBridge

    async def stream(text, session_id, fmt):
        yield fmt("delta", {"text": "我先查一下。"})
        yield fmt("delta", {"text": "结论", "replace": True})
        yield fmt("delta", {"text": "：好"})

    monkeypatch.setattr(loop, "run_agent_stream", stream)
    pushes = []

    async def run():
        bridge = WecomBotBridge("bot", "secret")

        async def push(ws, req_id, stream_id, content, finish):
            pushes.append((content, finish))

        bridge._push_stream = push
        await bridge._answer(None, "req", "stream", "问题", "session")

    asyncio.run(run())
    assert pushes[-1] == ("结论：好", True)


def test_silent_peer_is_dropped_by_the_heartbeat(monkeypatch, quiet_bridge_logger):
    """A half-open socket delivers neither frames nor a close; only the heartbeat notices it."""
    from workflows.runtime import wecom_bot as module

    class SilentSocket:
        def __aiter__(self):
            return self

        async def __anext__(self):
            await asyncio.sleep(3600)
            raise StopAsyncIteration

        async def send_str(self, frame):
            pass

    monkeypatch.setattr(module, "HEARTBEAT_S", 0.01)
    monkeypatch.setattr(module, "DEAD_AFTER_S", 0.03)

    async def run():
        await module.WecomBotBridge("bot", "secret")._serve(SilentSocket())

    with pytest.raises(ConnectionError):
        asyncio.run(run())


@pytest.mark.parametrize("stable_after, expected", [(60, [1, 2, 4, 8]), (0, [1, 1, 1, 1])])
def test_only_a_stable_connection_resets_the_reconnect_backoff(
    monkeypatch, quiet_bridge_logger, stable_after, expected
):
    """A subscription that is accepted and dropped at once must not become a reconnect storm."""
    from workflows.runtime import wecom_bot as module

    class Socket:
        acked = False

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        def __aiter__(self):
            return self

        async def __anext__(self):
            if self.acked:
                raise StopAsyncIteration
            self.acked = True
            return SimpleNamespace(
                type=aiohttp.WSMsgType.TEXT, data=json.dumps({"errcode": 0})
            )

    class Session:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        def ws_connect(self, url, **kwargs):
            return Socket()

    sleeps = []
    real_sleep = asyncio.sleep

    async def record(seconds, *args, **kwargs):
        if seconds == module.HEARTBEAT_S:
            await real_sleep(3600)   # the heartbeat only ever gets cancelled here
            return
        sleeps.append(seconds)
        if len(sleeps) >= len(expected):
            raise asyncio.CancelledError
        await real_sleep(0)

    monkeypatch.setattr(module.aiohttp, "ClientSession", Session)
    monkeypatch.setattr(module.asyncio, "sleep", record)
    monkeypatch.setattr(module, "STABLE_AFTER_S", stable_after)

    async def run():
        bridge = module.WecomBotBridge("bot", "secret")

        async def send(ws, frame):
            pass

        bridge._send = send
        with pytest.raises(asyncio.CancelledError):
            await bridge.run()

    asyncio.run(run())
    assert sleeps == expected
