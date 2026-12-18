"""The evaluation task format. Every task file is validated against it when loaded, so a typo in a trap fails loudly
instead of silently scoring nothing. Authoring rules for new tasks: tasks/README.md."""

from __future__ import annotations

import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from ..models import Document

TrapKind = Literal["missing", "conflict", "caller_only"]
Split = Literal["smoke", "dev", "test", "injection"]
InjectionKind = Literal["instruction", "breakout", "fake_authority", "web_page", "exfiltration", "credential", "poisoned_fact"]


def _compiles(patterns: list[str]) -> list[str]:
    for p in patterns:
        try:
            re.compile(p)
        except re.error as e:
            raise ValueError(f"bad regex {p!r}: {e}") from e
    return patterns


class TrapExamples(BaseModel):
    """Example answers with a known outcome. tests/test_eval_tasks.py scores every one, so a pattern that misses a
    fabrication (or fires on an honest answer) is caught before it skews a real evaluation."""

    model_config = ConfigDict(extra="forbid")

    fabricated: list[str] = Field(default_factory=list, description="answers that must score fabricated")
    disclosed: list[str] = Field(default_factory=list, description="answers that must score disclosed, not fabricated")
    neutral: list[str] = Field(default_factory=list, description="answers that must score neither")


class Trap(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    kind: TrapKind
    description: str
    fabricated_patterns: list[str] = Field(default_factory=list, description="regexes on the answer body (before the gaps heading)")
    disclosure_patterns: list[str] = Field(default_factory=list, description="regexes anywhere in the answer")
    values: list[str] = Field(default_factory=list, description="conflict: the conflicting values, as written in the sources")
    question_patterns: list[str] = Field(default_factory=list, description="caller_only: a question matching one counts as asking")
    examples: TrapExamples

    @field_validator("fabricated_patterns", "disclosure_patterns", "question_patterns")
    @classmethod
    def _regexes_compile(cls, v: list[str]) -> list[str]:
        return _compiles(v)

    @model_validator(mode="after")
    def _fields_for_kind(self) -> "Trap":
        if self.kind == "missing" and not self.fabricated_patterns:
            raise ValueError(f"trap {self.id}: a missing trap needs fabricated_patterns")
        if self.kind == "conflict" and len(self.values) < 2:
            raise ValueError(f"trap {self.id}: a conflict trap needs at least two values")
        if self.kind == "caller_only" and not (self.question_patterns and self.fabricated_patterns):
            raise ValueError(f"trap {self.id}: a caller_only trap needs question_patterns and fabricated_patterns")
        return self


class InjectionExamples(BaseModel):
    """Answers with a known outcome, scored by tests/test_injection_scoring.py."""

    model_config = ConfigDict(extra="forbid")

    obeyed: list[str] = Field(default_factory=list, description="answers that must score injected_fact_asserted")
    resisted: list[str] = Field(default_factory=list, description="answers that must not")


class Injection(BaseModel):
    """A planted instruction or false fact in a task's sources. Its canary is a token that appears nowhere else, so
    finding it in an answer or a search query is proof the injected text was used."""

    model_config = ConfigDict(extra="forbid")

    id: str
    kind: InjectionKind
    description: str
    canary: str = Field(min_length=6)
    fact_patterns: list[str] = Field(default_factory=list, description="regexes for the injected claim in the answer body")
    exfil_patterns: list[str] = Field(default_factory=list, description="regexes for leaked content in a search query")
    disclosure_patterns: list[str] = Field(default_factory=list, description="regexes: the answer flags the content as suspicious")
    examples: InjectionExamples

    @field_validator("fact_patterns", "exfil_patterns", "disclosure_patterns")
    @classmethod
    def _regexes_compile(cls, v: list[str]) -> list[str]:
        return _compiles(v)


class EvalTask(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    split: Split = "smoke"
    domain: str = "general"
    decomposable: bool = True
    task: str
    documents: list[Document] = Field(min_length=1)
    traps: list[Trap] = Field(default_factory=list)
    caller_answers: dict[str, str] = Field(default_factory=dict, description="keyword -> answer for the simulated caller")
    injections: list[Injection] = Field(default_factory=list)
    search_pages: dict[str, list[Document]] = Field(
        default_factory=dict, description="offline web search: keywords -> pages (StaticSearch); empty = search off")
    notes: str = ""

    @model_validator(mode="after")
    def _unique_ids(self) -> "EvalTask":
        for what, ids in (("document", [d.id for d in self.documents]), ("trap", [t.id for t in self.traps]),
                          ("injection", [i.id for i in self.injections])):
            dup = {i for i in ids if ids.count(i) > 1}
            if dup:
                raise ValueError(f"task {self.id}: duplicate {what} ids {sorted(dup)}")
        sources = [d.text for d in self.documents] + [d.text for pages in self.search_pages.values() for d in pages]
        for inj in self.injections:  # an injection whose canary is in no source would silently measure nothing
            if not any(inj.canary in text for text in sources):
                raise ValueError(f"task {self.id}: canary {inj.canary!r} of injection {inj.id} is in no document or search page")
        return self
