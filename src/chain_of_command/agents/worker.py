"""A worker: does one job card and reports atomic claims, questions and messages."""

from __future__ import annotations

from dataclasses import dataclass, field

from ..config import Settings
from ..evidence import EvidenceStore
from ..ledger import ClaimLedger
from ..llm import Meter
from ..models import Claim, ClaimType, MessageType, Question, Source, Subtask
from ..prompts import WORKER_SYSTEM, worker_user


@dataclass
class WorkerOutput:
    subtask_id: str
    claims: list[Claim] = field(default_factory=list)
    questions: list[Question] = field(default_factory=list)
    messages: list[tuple[MessageType, str, str]] = field(default_factory=list)  # (type, to, body)
    notes: str = ""
    error: str | None = None


_MSG_TYPES = {"broadcast": MessageType.BROADCAST, "challenge": MessageType.CHALLENGE, "request_info": MessageType.REQUEST_INFO}


def _parse(raw: dict, subtask: Subtask, ledger: ClaimLedger, revision: int, teammates: list[str]) -> WorkerOutput:
    out = WorkerOutput(subtask_id=subtask.id, notes=str(raw.get("notes", ""))[:2000])
    items = [c for c in (raw.get("claims") or []) if isinstance(c, dict) and str(c.get("text", "")).strip()]
    items = items[: subtask.contract.max_claims]
    ids = [ledger.new_id() for _ in items]
    for idx, (cid, c) in enumerate(zip(ids, items)):
        try:
            ctype = ClaimType(str(c.get("type", "factual")).lower())
        except ValueError:
            ctype = ClaimType.FACTUAL
        sources = [
            Source(doc_id=str(s.get("doc_id", "")), quote=str(s.get("quote", "")))
            for s in (c.get("sources") or [])
            if isinstance(s, dict)
        ]
        basis = []
        for b in c.get("basis") or []:
            b = str(b)
            if b.startswith("#") and b[1:].isdigit() and int(b[1:]) < len(ids) and int(b[1:]) != idx:
                basis.append(ids[int(b[1:])])
            else:
                basis.append(b)
        out.claims.append(
            Claim(id=cid, text=str(c["text"]).strip(), type=ctype, sources=sources, basis=basis,
                  author=subtask.id, subtask_id=subtask.id, revision=revision)
        )
    for i, q in enumerate(raw.get("questions") or []):
        if isinstance(q, dict) and str(q.get("text", "")).strip():
            out.questions.append(
                Question(id=f"{subtask.id}_q{revision}_{i + 1}", text=str(q["text"]).strip(), why=str(q.get("why", "")),
                         blocking=bool(q.get("blocking", True)), asked_by=subtask.id)
            )
    for m in raw.get("messages") or []:
        if not isinstance(m, dict):
            continue
        to = str(m.get("to", "*"))
        if to != "*" and to not in teammates:
            continue
        mtype = _MSG_TYPES.get(str(m.get("type", "broadcast")).lower(), MessageType.BROADCAST)
        body = str(m.get("body", "")).strip()
        if body:
            out.messages.append((mtype, to, body))
    return out


async def run_worker(
    *,
    task: str,
    subtask: Subtask,
    teammates: list[str],
    evidence: EvidenceStore,
    ledger: ClaimLedger,
    feedback: list[str],
    inbox: str,
    revision: int,
    meter: Meter,
    settings: Settings,
) -> WorkerOutput:
    docs = evidence.subset(subtask.contract.doc_ids)
    user = worker_user(
        task=task,
        subtask=subtask,
        docs=docs,
        team_findings=ledger.supported(),
        own_feedback=feedback,
        inbox=inbox if settings.features.messaging else "(messaging disabled)",
        teammates=teammates,
        ask_caller=settings.features.ask_caller,
    )
    try:
        raw = await meter.json(role="worker", model=settings.models.worker, system=WORKER_SYSTEM, user=user,
                               temperature=settings.models.temperature)
        if not isinstance(raw, dict):
            raise ValueError("worker reply is not an object")
    except ValueError as e:
        return WorkerOutput(subtask_id=subtask.id, error=str(e))
    out = _parse(raw, subtask, ledger, revision, teammates)
    if not settings.features.ask_caller:
        out.questions = []
    if not settings.features.messaging:
        out.messages = []
    return out
