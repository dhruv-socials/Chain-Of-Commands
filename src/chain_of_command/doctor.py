"""`coc doctor`: check that this machine can run real tasks before spending anything on them."""

from __future__ import annotations

import importlib.util
import os
from dataclasses import dataclass
from pathlib import Path

from .config import Settings
from .search import DEFAULT_KEY_ENV

# Environment variables LiteLLM reads per provider prefix. Any one of a tuple's entries is enough.
PROVIDER_KEYS: dict[str, tuple[str, ...]] = {
    "anthropic": ("ANTHROPIC_API_KEY",),
    "openai": ("OPENAI_API_KEY",),
    "gemini": ("GEMINI_API_KEY", "GOOGLE_API_KEY"),
    "mistral": ("MISTRAL_API_KEY",),
    "groq": ("GROQ_API_KEY",),
    "cohere": ("COHERE_API_KEY",),
    "deepseek": ("DEEPSEEK_API_KEY",),
    "xai": ("XAI_API_KEY",),
    "openrouter": ("OPENROUTER_API_KEY",),
    "together_ai": ("TOGETHERAI_API_KEY", "TOGETHER_API_KEY"),
    "azure": ("AZURE_API_KEY",),
    "bedrock": ("AWS_ACCESS_KEY_ID", "AWS_PROFILE"),
    "vertex_ai": ("GOOGLE_APPLICATION_CREDENTIALS",),
}
NO_KEY = {"ollama", "ollama_chat", "lm_studio", "hosted_vllm"}  # local servers


@dataclass
class Check:
    name: str
    status: str  # "ok", "warn" or "fail"
    detail: str


def _provider(model: str) -> str:
    return model.split("/", 1)[0] if "/" in model else "openai"  # LiteLLM treats a bare name as OpenAI


def key_check(role: str, model: str, *, eval_only: bool = False) -> Check:
    name = f"key for {role}"
    provider = _provider(model)
    if provider in NO_KEY:
        return Check(name, "ok", f"{model} (local, no key needed)")
    envs = PROVIDER_KEYS.get(provider)
    if envs is None:
        return Check(name, "warn", f"{model}: unknown provider {provider!r}, cannot check its key")
    if any(os.environ.get(e, "").strip() for e in envs):
        return Check(name, "ok", f"{model} ({' or '.join(envs)} set)")
    missing = f"{model}: set {' or '.join(envs)}"
    return Check(name, "warn", missing + " (only `coc eval` uses the judge)") if eval_only else Check(name, "fail", missing)


def run_checks(config: str | None, overrides: list[str] | None = None) -> tuple[Settings | None, list[Check]]:
    checks: list[Check] = []
    src = Settings.source(config)
    try:
        settings = Settings.load(config)
        if overrides:
            settings = settings.with_overrides(list(overrides))
    except Exception as e:  # unreadable YAML, a value pydantic rejects, or a bad -c override
        checks.append(Check("config", "fail", f"{src}: {e}".replace("\n", " ")))
        return None, checks
    checks.append(Check("config", "ok", str(src) if src else "no config file, using defaults (run `coc init`)"))

    if importlib.util.find_spec("litellm") is None:
        checks.append(Check("litellm", "fail", "not installed: pip install 'chain-of-command[llm]'"))
    else:
        checks.append(Check("litellm", "ok", "installed"))

    m = settings.models
    for role in ("commander", "worker", "reviewer", "assembler"):
        checks.append(key_check(role, getattr(m, role)))
    checks.append(key_check("judge", m.judge, eval_only=True))

    s = settings.search
    if s.provider == "none":
        checks.append(Check("web search", "ok", "off"))
    else:
        env = s.api_key_env or DEFAULT_KEY_ENV[s.provider]
        ok = bool(os.environ.get(env, "").strip())
        checks.append(Check("web search", "ok" if ok else "fail", f"{s.provider} ({env} {'set' if ok else 'not set'})"))

    try:
        from .store import RunStore

        path = settings.database()
        s = RunStore(path).stats()
        n = s["runs"]
        size = f"{s['size'] / 1_048_576:.1f} MB" if s["size"] >= 1_048_576 else f"{s['size'] / 1024:.0f} KB"
        checks.append(Check("database", "ok", f"{path} ({n} run{'s' * (n != 1)}, {size}, schema {s['schema']})"))
    except Exception as e:
        checks.append(Check("database", "fail", f"{e}"))
    return settings, checks


async def ping(settings: Settings) -> list[Check]:
    """One tiny request per distinct model the team uses (and the judge), to prove keys and model names work."""
    from .llm import LiteLLMClient

    client = LiteLLMClient(max_retries=0, timeout=60, max_tokens=64, extra_params=settings.models.extra_params)
    m = settings.models
    models: dict[str, list[str]] = {}
    for role in ("commander", "worker", "reviewer", "assembler", "judge"):
        models.setdefault(getattr(m, role), []).append(role)
    out = []
    for model, roles in models.items():
        try:
            reply = await client.complete(role="ping", model=model, system="Reply with the single word OK.", user="ping")
            out.append(Check(f"ping {model}", "ok", f"{', '.join(roles)}: replied {reply.text.strip()[:20]!r}"))
        except Exception as e:  # any provider error: wrong key, unknown model, no network
            out.append(Check(f"ping {model}", "fail", f"{', '.join(roles)}: {type(e).__name__}: {str(e)[:200]}"))
    return out


def example_config() -> str:
    return (Path(__file__).parent / "config.example.yaml").read_text(encoding="utf-8")
