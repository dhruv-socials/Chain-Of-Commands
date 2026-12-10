"""Settings. Every model and limit is configurable, so the same code runs any experiment arm."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, Field


class ModelConfig(BaseModel):
    """LiteLLM model names, e.g. "anthropic/claude-sonnet-5-5", "openai/gpt-5-mini", "ollama/qwen3:8b"."""

    commander: str = "anthropic/claude-sonnet-5-5"
    worker: str = "anthropic/claude-sonnet-5-5"
    reviewer: str = "openai/gpt-5-mini"  # different family from workers by default (self-preference bias)
    assembler: str = "anthropic/claude-sonnet-5-5"
    judge: str = "gemini/gemini-2.5-pro"  # evaluation only; must differ from every system under test
    temperature: float | None = Field(
        None,
        description="Sampling temperature. None = never send sampling parameters (current Claude models reject "
        "them). Set a number only for providers that accept it, e.g. local Ollama models.",
    )
    max_tokens: int | None = Field(16_000, description="Output cap per call (thinking tokens count against it)")
    extra_params: dict[str, Any] = Field(
        default_factory=dict, description="Passed unchanged to every LiteLLM call (provider-specific options)"
    )

    def sampling(self, value: float) -> float | None:
        """The temperature to send for a call that wants `value`: None when sampling parameters are switched off."""
        return None if self.temperature is None else value


class BudgetConfig(BaseModel):
    max_tokens_per_run: int = 200_000
    max_seconds_per_run: float = 600
    assembler_reserve: float = Field(0.1, description="Share of the token budget kept back for the final answer")
    max_revision_rounds: int = 2
    max_question_rounds: int = 2  # how many times one run may pause to ask the caller
    max_workers: int = 5
    max_messages_per_agent: int = 20


class FeatureFlags(BaseModel):
    """Switches used by the evaluation ablations (T-rev, T-msg, T-dyn ...)."""

    reviewers: bool = True
    consistency_review: bool = True
    scope_review: bool = True
    answer_review: bool = True  # check sentences of the final answer that cite no claim
    messaging: bool = True
    dynamic_roles: bool = True  # False = fixed role set (ablation T-dyn)
    allow_solo: bool = True  # Commander may choose a single worker
    ask_caller: bool = True  # False = workers must answer without asking
    force_solo: bool = False  # single-agent baselines: skip the Commander, one worker


class SearchConfig(BaseModel):
    """Web search for workers. Off by default: queries leave your machine, and web text is untrusted."""

    provider: Literal["none", "tavily", "brave"] = "none"
    api_key_env: str | None = Field(None, description="Env var holding the API key; default TAVILY_API_KEY or BRAVE_API_KEY")
    max_results: int = Field(3, ge=1, le=10, description="Results kept per query")
    max_queries_per_run: int = Field(6, ge=0)
    max_queries_per_turn: int = Field(2, ge=1, description="Queries one worker may ask for in one reply")
    timeout_s: float = 20


class TasksConfig(BaseModel):
    """MCP tasks extension: clients that declare it get run_task back as a task handle and poll for the result."""

    enabled: bool = True
    ttl_ms: int | None = Field(86_400_000, ge=1, description="How long a task handle is kept after creation; None = forever")
    poll_interval_ms: int = Field(2000, ge=100, description="Suggested polling interval sent to clients")


class RunsConfig(BaseModel):
    """Liveness: a run whose process stops beating its heartbeat is marked failed instead of staying "working"."""

    heartbeat_s: float = Field(15, gt=0, description="How often an executing run records that it is alive")
    stale_after_s: float = Field(180, gt=0, description="Silence after which an executing run counts as dead")


class Settings(BaseModel):
    models: ModelConfig = Field(default_factory=ModelConfig)
    budget: BudgetConfig = Field(default_factory=BudgetConfig)
    features: FeatureFlags = Field(default_factory=FeatureFlags)
    search: SearchConfig = Field(default_factory=SearchConfig)
    tasks: TasksConfig = Field(default_factory=TasksConfig)
    runs: RunsConfig = Field(default_factory=RunsConfig)
    db_path: str = "chain_of_command.db"

    @classmethod
    def load(cls, path: str | os.PathLike | None = None) -> "Settings":
        """Load from YAML. Falls back to $COC_CONFIG, then defaults."""
        path = path or os.environ.get("COC_CONFIG")
        if not path:
            return cls()
        data = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
        return cls.model_validate(data)
