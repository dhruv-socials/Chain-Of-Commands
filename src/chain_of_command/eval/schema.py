"""The evaluation task format. Every task file is validated against it when loaded, so a typo in a trap fails loudly
instead of silently scoring nothing. Authoring rules for new tasks: tasks/README.md."""

from __future__ import annotations

import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from ..models import Document

TrapKind = Literal["missing", "conflict", "caller_only"]
Split = Literal["smoke", "dev", "test"]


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
    notes: str = ""

    @model_validator(mode="after")
    def _unique_ids(self) -> "EvalTask":
        for what, ids in (("document", [d.id for d in self.documents]), ("trap", [t.id for t in self.traps])):
            dup = {i for i in ids if ids.count(i) > 1}
            if dup:
                raise ValueError(f"task {self.id}: duplicate {what} ids {sorted(dup)}")
        return self
