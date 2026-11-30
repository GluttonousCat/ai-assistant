"""
LLM client wrapper.
- Eliminates the clash between the old infra/openai.py ChatOpenAI class name and langchain_openai.ChatOpenAI
- api_key / base_url / model are all read from core.config
- Supports multi-model routing: model chosen by "purpose"; configuration in config.yaml llm.models

config.yaml structure:
    llm:
      enable_thinking: true            # global default for the thinking switch (deep thinking = strongest reasoning; when enabled, max_tokens must be generous)
      max_tokens: 32768                # global output budget (shared by thinking and body text; do not set it small)
      models:
        default:   {model: xxx}          # fallback (required)
        agent:     {model: xxx}          # Skill/Agent reasoning (high performance)
        extract:   {model: xxx}          # structured extraction of research reports
        nl2sql:    {model: xxx, enable_thinking: false, max_tokens: 4096}
                                         # purpose-level override of the switch and of the output budget
        vision:    {model: xxx, enable_thinking: false}   # purpose-level override of the thinking switch
        embedding: {model: xxx}          # vectors (reserved)
      # Each purpose may override api_key/base_url (defaults to .env OPENAI_API_KEY/OPENAI_BASE_URL)

Injection (handled uniformly by the client; business code no longer passes either):
    enable_thinking: explicit kwargs > llm.models.<purpose>.enable_thinking > global llm.enable_thinking > True
    max_tokens:      explicit kwargs > llm.models.<purpose>.max_tokens > global llm.max_tokens
A purpose may only take a small budget together with thinking switched off: a thinking model
spends the budget on reasoning first and returns empty content (docs/agents/llm_models.md).

Purpose -> scenario mapping (code selects by semantics, unaware of concrete model names):
    agent    : FinQuerySkill SQL generation / result interpretation, ReportSkill synthesis / Q&A, intent recognition L2
    extract  : ReportSkill structured extraction (long-text JSON output)
    vision   : image-only PDF page recognition (OCR fallback)
    default  : everything else
"""
from __future__ import annotations

import time
from typing import Any, Callable, Dict, Iterator, List, Optional, Union

from openai import APIConnectionError, InternalServerError, OpenAI, RateLimitError
from openai.types.chat import ChatCompletionMessage

from core.config import get_config
from core.metrics import record as metrics_record
from core.offpeak import check_model_window

MessageList = List[Dict[str, Any]]

# Provider faults that clear on their own.
_TRANSIENT = (APIConnectionError, InternalServerError, RateLimitError)
_TRANSIENT_RETRIES = 4


class LLMClient:

    def __init__(
        self,
        model: Optional[str] = None,
        api_key: Optional[str] = None,
        base_url: Optional[str] = None,
        timeout: float = 30.0,
        max_retries: int = 1,
        purpose: Optional[str] = None,
    ):
        config = get_config()
        # Explicit model parameter wins; then purpose-based routing; finally default
        if model:
            self.model = model
        else:
            self.model = config.llm_model_for(purpose or "default")
        self.purpose = purpose or "default"
        override = config.llm_model_override(purpose or "default")
        self.client = OpenAI(
            api_key=(override.get("api_key") if override else None)
            or api_key or config.openai_api_key,
            base_url=(override.get("base_url") if override else None)
            or base_url or config.openai_base_url,
            timeout=timeout,
            max_retries=max_retries,
        )

    # ---------- Default kwargs (thinking switch + output budget) ----------
    def _default_kwargs(self) -> Dict[str, Any]:
        """
        Thinking and token budget are injected uniformly here:
        - enable_thinking: purpose override > global llm.enable_thinking > default on (strongest thinking)
        - max_tokens: purpose override > global llm.max_tokens (the budget is shared by thinking and
          body text; a thinking model needs it generous — a too-small budget once let thinking exhaust
          it and yield empty content; see docs/agents/llm_models.md)
        """
        cfg = get_config()
        kw: Dict[str, Any] = {}
        mt = cfg.get(f"llm.models.{self.purpose}.max_tokens") or cfg.get("llm.max_tokens")
        if mt:
            # Tolerance: accept thousands separators (config once contained "32,768")
            kw["max_tokens"] = int(str(mt).replace(",", "").strip())
        et = cfg.get(f"llm.models.{self.purpose}.enable_thinking")
        if et is None:
            et = cfg.get("llm.enable_thinking", True)
        kw["extra_body"] = {"enable_thinking": bool(et)}
        return kw

    @staticmethod
    def _normalize(input_data: Union[str, MessageList]) -> MessageList:
        if isinstance(input_data, str):
            return [{"role": "user", "content": input_data}]
        return input_data

    def _tracked(self, stream: bool, **create_kwargs):
        """create() with monitoring instrumentation: latency / success / tokens (core.metrics; exceptions swallowed so business flow is unaffected)."""
        t0 = time.time()
        merged = {**self._default_kwargs(), **create_kwargs}
        # Background work keeps the SDK retries off so a call cannot outlive its window;
        # a transient provider fault is retried below, every try gated by the window again.
        background = check_model_window()
        client = self.client.with_options(max_retries=0) if background else self.client
        attempt = 0
        while True:
            try:
                response = client.chat.completions.create(
                    model=self.model, stream=stream, **merged)
                break
            except Exception as e:
                if not (background and attempt < _TRANSIENT_RETRIES and isinstance(e, _TRANSIENT)):
                    self._meter(t0, ok=False)
                    raise
                time.sleep(min(60, 5 * 2 ** attempt))
                attempt += 1
                check_model_window()
        usage = getattr(response, "usage", None)
        if stream:
            # A stream is metered at its end: usage and real latency are only known there.
            return self._metered(response, t0)
        self._meter(t0, usage)
        return response

    def _meter(self, t0: float, usage: Any = None, ok: bool = True) -> None:
        metrics_record("llm", purpose=self.purpose, ok=ok,
                       ms=int((time.time() - t0) * 1000),
                       pt=getattr(usage, "prompt_tokens", 0) or 0,
                       ct=getattr(usage, "completion_tokens", 0) or 0)

    def _metered(self, response, t0: float):
        """Iterate a response stream and meter it once it ends; usage rides on the last chunk."""
        usage = None
        try:
            for chunk in response:
                usage = getattr(chunk, "usage", None) or usage
                yield chunk
        except BaseException:
            self._meter(t0, usage, ok=False)
            raise
        self._meter(t0, usage)

    def invoke(self, input_data: Union[str, MessageList], **kwargs) -> str:
        """Synchronous call, returns text."""
        messages = self._normalize(input_data)
        response = self._tracked(stream=False, messages=messages, **kwargs)
        return response.choices[0].message.content or ""

    def stream_with_tools(self, messages: MessageList, tools: List[Dict],
                          on_text: Callable[[str], None], **kwargs) -> ChatCompletionMessage:
        """Streaming function-calling call: text deltas reach on_text as they arrive; returns the finished message.

        stream_options matters: without it a provider sends no usage for a stream.
        """
        text, calls = [], {}
        for chunk in self._tracked(stream=True, messages=messages, tools=tools,
                                   stream_options={"include_usage": True}, **kwargs):
            if not chunk.choices:
                continue
            delta = chunk.choices[0].delta
            if delta.content:
                text.append(delta.content)
                on_text(delta.content)
            for call in delta.tool_calls or ():
                # A call's id and name come once, its arguments arrive as fragments.
                part = calls.setdefault(call.index, {"id": call.id, "name": "", "arguments": ""})
                part["id"] = call.id or part["id"]
                part["name"] += getattr(call.function, "name", None) or ""
                part["arguments"] += getattr(call.function, "arguments", None) or ""
        return ChatCompletionMessage.model_validate({
            "role": "assistant", "content": "".join(text) or None,
            "tool_calls": [{"id": part["id"], "type": "function",
                            "function": {"name": part["name"], "arguments": part["arguments"]}}
                           for _, part in sorted(calls.items())] or None})

    def stream(self, input_data: Union[str, MessageList], **kwargs) -> Iterator[str]:
        """Streaming call, yields text chunks (reasoning blocks of thinking models are skipped automatically; body text only).

        Usage is requested like in stream_with_tools: without stream_options a provider sends
        none for a stream and the call would be metered with zero tokens.
        """
        messages = self._normalize(input_data)
        kwargs.setdefault("stream_options", {"include_usage": True})
        response = self._tracked(stream=True, messages=messages, **kwargs)
        for chunk in response:
            content = chunk.choices[0].delta.content if chunk.choices else None
            if content:
                yield content


def get_agent_llm(**kwargs) -> LLMClient:
    """Agent/Skill reasoning purpose (high-performance model)."""
    kwargs.setdefault("timeout", 120.0)
    return LLMClient(purpose="agent", **kwargs)


def get_extract_llm(**kwargs) -> LLMClient:
    """Structured-extraction purpose."""
    kwargs.setdefault("timeout", 120.0)
    return LLMClient(purpose="extract", **kwargs)


def get_nl2sql_llm(**kwargs) -> LLMClient:
    """Fast-lane NL2SQL purpose (config disables thinking + small budget: emits a single SELECT, seconds-level)."""
    kwargs.setdefault("timeout", 30.0)
    return LLMClient(purpose="nl2sql", **kwargs)


def get_analysis_llm(**kwargs) -> LLMClient:
    """Short analysis purposes such as reading a report's metadata from its file name."""
    kwargs.setdefault("timeout", 120.0)
    return LLMClient(purpose="analysis", **kwargs)


def get_vision_llm(**kwargs) -> LLMClient:
    """Vision purpose (image-only PDF OCR)."""
    kwargs.setdefault("timeout", 180.0)
    return LLMClient(purpose="vision", **kwargs)
