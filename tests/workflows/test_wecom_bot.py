from __future__ import annotations

import asyncio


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
