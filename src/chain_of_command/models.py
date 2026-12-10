"""Data models shared by every part of the system."""

from __future__ import annotations

from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, Field


class Document(BaseModel):
    """A piece of evidence the team may cite: caller documents, search results, user answers."""

    id: str
    title: str = ""
    text: str
    kind: Literal["document", "web", "user_answer"] = "document"
    url: str | None = None
    query: str | None = Field(None, description="The web search query that found this document (search results only)")


class SearchRecord(BaseModel):
    """One web search a worker asked for, and the documents it produced."""

    query: str
    requested_by: str
    round: int = 0
    doc_ids: list[str] = Field(default_factory=list)
    error: str | None = None


class ClaimType(StrEnum):
    FACTUAL = "factual"  # must quote a source
    INFERRED = "inferred"  # must name the claims it is based on
    OPINION = "opinion"  # labelled as opinion, never presented as fact


class ClaimStatus(StrEnum):
    PENDING = "pending"
    SUPPORTED = "supported"
    REJECTED = "rejected"  # sent back for revision
    UNVERIFIED = "unverified"  # still unsupported after the last revision round
    DISPUTED = "disputed"  # contradicts another claim and was not resolved
    WITHDRAWN = "withdrawn"  # author dropped it during revision


class Source(BaseModel):
    doc_id: str
    quote: str = Field(description="Exact text copied from the document that supports the claim")


class Claim(BaseModel):
    id: str
    text: str
    type: ClaimType = ClaimType.FACTUAL
    sources: list[Source] = Field(default_factory=list)
    basis: list[str] = Field(default_factory=list, description="Claim ids an inferred claim relies on")
    author: str
    subtask_id: str
    status: ClaimStatus = ClaimStatus.PENDING
    review_notes: list[str] = Field(default_factory=list)
    revision: int = 0


class Question(BaseModel):
    """Information a worker needs from the caller instead of guessing."""

    id: str
    text: str
    why: str = ""
    blocking: bool = True
    asked_by: str = ""


class RoleContract(BaseModel):
    """The job card the Commander writes for each worker."""

    role: str
    objective: str
    doc_ids: list[str] = Field(default_factory=list, description="Documents this worker should read; empty = all")
    acceptance_criteria: list[str] = Field(default_factory=list)
    max_claims: int = 12


class Subtask(BaseModel):
    id: str
    contract: RoleContract
    requirement_ids: list[str] = Field(default_factory=list)


class Requirement(BaseModel):
    id: str
    text: str


class Plan(BaseModel):
    mode: Literal["solo", "team"]
    rationale: str = ""
    requirements: list[Requirement] = Field(default_factory=list)
    subtasks: list[Subtask]


class MessageType(StrEnum):
    HANDOFF = "handoff"
    REQUEST_INFO = "request_info"
    CHALLENGE = "challenge"
    ESCALATE = "escalate"
    BROADCAST = "broadcast"
    VERDICT = "verdict"


class Message(BaseModel):
    id: int = 0
    type: MessageType
    sender: str
    recipient: str  # agent name or "*" for broadcast
    body: str
    round: int = 0


class Contradiction(BaseModel):
    claim_a: str
    claim_b: str
    explanation: str = ""


class Gap(BaseModel):
    """Something the final answer could not establish, stated openly."""

    kind: Literal["unanswered_question", "unverified_claim", "uncovered_requirement", "dispute", "budget"]
    text: str
    ref: str | None = None


class Usage(BaseModel):
    input_tokens: int = 0
    output_tokens: int = 0
    calls: int = 0
    cost_usd: float = 0.0

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens

    def add(self, other: "Usage") -> None:
        self.input_tokens += other.input_tokens
        self.output_tokens += other.output_tokens
        self.calls += other.calls
        self.cost_usd += other.cost_usd


class RunPhase(StrEnum):
    PLANNING = "planning"
    WORKING = "working"
    NEEDS_INPUT = "needs_input"
    ASSEMBLING = "assembling"
    DONE = "done"
    FAILED = "failed"
    CANCELLED = "cancelled"  # stopped through tasks/cancel; final, never overwritten


TERMINAL_PHASES = frozenset({RunPhase.DONE, RunPhase.FAILED, RunPhase.CANCELLED})
ACTIVE_PHASES = frozenset({RunPhase.PLANNING, RunPhase.WORKING, RunPhase.ASSEMBLING})  # a process is executing it


class RunResult(BaseModel):
    run_id: str
    answer: str
    mode: Literal["solo", "team"]
    supported_claims: list[Claim]
    gaps: list[Gap]
    contradictions: list[Contradiction]
    questions_asked: list[Question]
    rounds: int
    usage: Usage
