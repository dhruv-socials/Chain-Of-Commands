"""Model layer. One interface, three implementations:

- LiteLLMClient: any real provider (Anthropic, OpenAI, Gemini, Bedrock, Ollama, vLLM ...).
- ScriptedLLM: per-role Python functions, for tests.
- DemoLLM (in demo.py): a rule-based fake that exercises every feature without API keys.
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Protocol

from .models import Usage

if TYPE_CHECKING:
    from .config import Settings


@dataclass
class LLMReply:
    text: str
    usage: Usage


class LLMClient(Protocol):
    async def complete(self, *, role: str, model: str, system: str, user: str, temperature: float | None = None) -> LLMReply: ...


def completion_kwargs(*, model: str, system: str, user: str, temperature: float | None, max_tokens: int | None,
                      extra_params: dict[str, Any] | None, max_retries: int, timeout: float) -> dict[str, Any]:
    """Keyword arguments for one LiteLLM call. Sampling and length options are sent only when set, because
    current Claude models reject sampling parameters with a 400 error."""
    kw: dict[str, Any] = dict(extra_params or {})
    kw.update(
        model=model,
        messages=[{"role": "system", "content": system}, {"role": "user", "content": user}],
        num_retries=max_retries,
        timeout=timeout,
    )
    if temperature is not None:
        kw["temperature"] = temperature
    if max_tokens:
        kw["max_tokens"] = max_tokens
    return kw


class LiteLLMClient:
    """Calls any model LiteLLM supports. Install with `pip install chain-of-command[llm]`."""

    def __init__(self, max_retries: int = 2, timeout: float = 300, max_tokens: int | None = 16_000,
                 extra_params: dict[str, Any] | None = None):
        try:
            import litellm  # noqa: F401
        except ImportError as e:  # pragma: no cover - depends on install
            raise RuntimeError("LiteLLM is not installed. Run: pip install 'chain-of-command[llm]'") from e
        self.max_retries = max_retries
        self.timeout = timeout
        self.max_tokens = max_tokens
        self.extra_params = dict(extra_params or {})

    async def complete(self, *, role: str, model: str, system: str, user: str, temperature: float | None = None) -> LLMReply:
        import litellm

        resp = await litellm.acompletion(**completion_kwargs(
            model=model, system=system, user=user, temperature=temperature, max_tokens=self.max_tokens,
            extra_params=self.extra_params, max_retries=self.max_retries, timeout=self.timeout,
        ))
        text = resp.choices[0].message.content or ""
        u = getattr(resp, "usage", None)
        try:
            cost = float(litellm.completion_cost(completion_response=resp) or 0.0)
        except Exception:  # cost tables do not cover every model (e.g. local ones)
            cost = 0.0
        usage = Usage(
            input_tokens=getattr(u, "prompt_tokens", 0) or 0,
            output_tokens=getattr(u, "completion_tokens", 0) or 0,
            calls=1,
            cost_usd=cost,
        )
        return LLMReply(text=text, usage=usage)


Handler = Callable[[str, str], str | dict | Awaitable[str | dict]]


class ScriptedLLM:
    """Test double: `handlers[role](system, user)` returns the reply (str or dict -> JSON)."""

    def __init__(self, handlers: dict[str, Handler], tokens_per_call: int = 100):
        self.handlers = handlers
        self.tokens_per_call = tokens_per_call
        self.calls: list[tuple[str, str]] = []
        self.temperatures: list[float | None] = []

    async def complete(self, *, role: str, model: str, system: str, user: str, temperature: float | None = None) -> LLMReply:
        self.calls.append((role, user))
        self.temperatures.append(temperature)
        if role not in self.handlers:
            raise KeyError(f"ScriptedLLM has no handler for role {role!r}")
        out = self.handlers[role](system, user)
        if hasattr(out, "__await__"):
            out = await out  # type: ignore[misc]
        text = out if isinstance(out, str) else json.dumps(out)
        half = self.tokens_per_call // 2
        return LLMReply(text=text, usage=Usage(input_tokens=half, output_tokens=half, calls=1))


# ---------------------------------------------------------------- JSON helpers

_FENCE = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL)


def parse_json(text: str) -> Any:
    """Parse the first JSON object or array in a model reply (tolerates code fences and chatter)."""
    m = _FENCE.search(text)
    if m:
        text = m.group(1)
    text = text.strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    for opener, closer in (("{", "}"), ("[", "]")):
        start = text.find(opener)
        if start == -1:
            continue
        depth = 0
        in_str = False
        esc = False
        for i in range(start, len(text)):
            ch = text[i]
            if in_str:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == '"':
                    in_str = False
                continue
            if ch == '"':
                in_str = True
            elif ch == opener:
                depth += 1
            elif ch == closer:
                depth -= 1
                if depth == 0:
                    return json.loads(text[start : i + 1])
    raise ValueError(f"No JSON found in model reply: {text[:200]!r}")


# ---------------------------------------------------------------- budget


class BudgetExceeded(Exception):
    pass


class Meter:
    """Wraps an LLMClient: charges every call to a run's budget and records usage per role.

    Calls made at the same time (parallel workers) each reserve their estimated cost while they run, so they
    cannot all pass the budget check before any of them is charged. The token cap can then be overshot only by
    the estimation error, not by a whole round of calls."""

    def __init__(self, client: LLMClient, max_tokens: int, max_seconds: float, reserve: float = 0.0):
        self.client = client
        self.max_tokens = max_tokens
        self.max_seconds = max_seconds
        self.reserve_tokens = int(max_tokens * reserve)
        self.started = time.monotonic()
        self.usage = Usage()
        self.by_role: dict[str, Usage] = {}
        self.in_flight = 0  # tokens reserved by calls that have not returned yet

    @property
    def remaining(self) -> int:
        return self.max_tokens - self.usage.total_tokens

    def estimate(self, role: str, system: str, user: str) -> int:
        """Expected tokens of one call: the prompt (about 4 characters a token) plus the average reply so far
        for this role, else for any role, else nothing (no history yet)."""
        past = self.by_role.get(role)
        if not past or not past.calls:
            past = self.usage
        reply = past.output_tokens // past.calls if past.calls else 0
        return (len(system) + len(user)) // 4 + 1 + reply

    def check(self, *, final: bool = False, estimate: int = 0) -> None:
        """Raise BudgetExceeded when out of tokens or time. Non-final calls may not touch the reserve, counting
        what calls in flight and this call are expected to use. The final call may use everything left."""
        if final:
            if self.remaining <= 0:
                raise BudgetExceeded(f"token budget exhausted ({self.usage.total_tokens}/{self.max_tokens})")
            return
        if self.remaining <= self.reserve_tokens or self.remaining - self.in_flight - estimate < self.reserve_tokens:
            raise BudgetExceeded(f"token budget exhausted ({self.usage.total_tokens}/{self.max_tokens})")
        if time.monotonic() - self.started > self.max_seconds:
            raise BudgetExceeded(f"time budget exhausted ({self.max_seconds}s)")

    async def complete(self, *, role: str, model: str, system: str, user: str, temperature: float | None = None, final: bool = False) -> LLMReply:
        estimate = 0 if final else self.estimate(role, system, user)
        self.check(final=final, estimate=estimate)
        self.in_flight += estimate
        try:
            reply = await self.client.complete(role=role, model=model, system=system, user=user, temperature=temperature)
        finally:
            self.in_flight -= estimate
        self.usage.add(reply.usage)
        self.by_role.setdefault(role, Usage()).add(reply.usage)
        return reply

    async def json(self, *, role: str, model: str, system: str, user: str, temperature: float | None = None, final: bool = False, retries: int = 1) -> Any:
        """Call and parse JSON, retrying once with a reminder if the reply is not valid JSON."""
        last_err: Exception | None = None
        for attempt in range(retries + 1):
            prompt = user if attempt == 0 else user + "\n\nYour previous reply was not valid JSON. Reply with JSON only."
            reply = await self.complete(role=role, model=model, system=system, user=prompt, temperature=temperature, final=final)
            try:
                return parse_json(reply.text)
            except (ValueError, json.JSONDecodeError) as e:
                last_err = e
        raise ValueError(f"{role} did not return valid JSON: {last_err}")


def make_llm(name: str | None = None, settings: "Settings | None" = None) -> LLMClient:
    """The model client for a name: "litellm" (real providers) or "demo" (offline). Default: $COC_LLM, else litellm."""
    import os

    from .config import Settings

    name = name or os.environ.get("COC_LLM", "litellm")
    if name == "demo":
        from .demo import DemoLLM

        return DemoLLM()
    if name != "litellm":
        raise ValueError(f"unknown llm {name!r}: use 'litellm' or 'demo'")
    models = (settings or Settings()).models
    return LiteLLMClient(max_tokens=models.max_tokens, extra_params=models.extra_params)
