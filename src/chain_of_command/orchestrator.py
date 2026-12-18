"""The run loop: plan -> work -> review -> revise (bounded) -> [pause for caller questions] -> assemble.

All state lives in RunState and is saved after every step, so a run can pause for questions
and resume in a later MCP request (the 2026-07-28 spec is stateless).
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable

from pydantic import BaseModel, Field

from .agents import assemble, consistency_review, evidence_review, make_plan, run_worker, scope_review
from .agents.worker import WorkerOutput
from .bus import MessageBus
from .config import Settings
from .evidence import EvidenceStore, SearchProvider, normalize
from .ledger import ClaimLedger
from .llm import BudgetExceeded, LLMClient, Meter
from .models import (
    Claim,
    ClaimStatus,
    Contradiction,
    Document,
    Gap,
    Message,
    MessageType,
    Plan,
    ACTIVE_PHASES,
    Question,
    TERMINAL_PHASES,
    RunPhase,
    RunResult,
    SearchRecord,
    Subtask,
    Usage,
)
from .store import RunStore

ProgressFn = Callable[[str, float, str], Awaitable[None]]

STOPPED = "The server stopped before this run finished."


class RunState(BaseModel):
    run_id: str
    task: str
    owner: str | None = None  # the authenticated principal that started the run (None on stdio)
    phase: RunPhase = RunPhase.PLANNING
    plan: Plan | None = None
    documents: list[Document] = Field(default_factory=list)
    claims: list[Claim] = Field(default_factory=list)
    messages: list[Message] = Field(default_factory=list)
    questions: list[Question] = Field(default_factory=list)
    pending_question_ids: list[str] = Field(default_factory=list)
    answers: dict[str, str | None] = Field(default_factory=dict)
    round: int = 0
    feedback: dict[str, list[str]] = Field(default_factory=dict)
    rerun: list[str] = Field(default_factory=list)
    question_rounds: int = 0
    contradictions: list[Contradiction] = Field(default_factory=list)
    uncovered: dict[str, str] = Field(default_factory=dict)
    searches: list[SearchRecord] = Field(default_factory=list)
    budget_note: str | None = None
    usage: Usage = Field(default_factory=Usage)
    usage_by_role: dict[str, Usage] = Field(default_factory=dict)
    elapsed_s: float = 0.0
    error: str | None = None
    result: RunResult | None = None


class Orchestrator:
    def __init__(self, llm: LLMClient, settings: Settings | None = None, store: RunStore | None = None,
                 search: SearchProvider | None = None):
        self.llm = llm
        self.settings = settings or Settings()
        self.store = store or RunStore(self.settings.database())
        self.search = search  # None = workers cannot search the web

    # ------------------------------------------------------------------ public API

    def create(self, task: str, documents: list[Document] | None = None, owner: str | None = None) -> str:
        run_id = self.store.new_run_id()
        st = RunState(run_id=run_id, task=task, owner=owner, documents=list(documents or []))
        self._save(st)
        self.store.log(run_id, "created", task=task, documents=[d.id for d in st.documents])
        return run_id

    def state(self, run_id: str) -> RunState | None:
        raw = self.store.load(run_id)
        return RunState.model_validate(raw) if raw else None

    async def run(self, task: str, documents: list[Document] | None = None, progress: ProgressFn | None = None,
                  owner: str | None = None) -> RunState:
        run_id = self.create(task, documents, owner=owner)
        return await self.advance(run_id, progress=progress)

    async def advance(self, run_id: str, answers: dict[str, str | None] | None = None, progress: ProgressFn | None = None) -> RunState:
        """Run until DONE, FAILED or NEEDS_INPUT. `answers` maps question id -> answer (None = declined)."""
        st = self.state(run_id)
        if st is None:
            raise KeyError(f"unknown run {run_id}")
        if st.phase in TERMINAL_PHASES:
            return st
        if st.phase == RunPhase.NEEDS_INPUT:
            if answers is None:
                return st
            self._apply_answers(st, answers)
        # The heartbeat is a plain asyncio task, not an anyio task group: a task group would wrap the run's own
        # exceptions in an ExceptionGroup.
        hb = asyncio.ensure_future(self._heartbeat(run_id))
        try:
            return await self._execute(st, progress)
        finally:
            hb.cancel()

    async def _execute(self, st: RunState, progress: ProgressFn | None) -> RunState:
        run_id = st.run_id
        cfg = self.settings
        meter = Meter(self.llm, cfg.budget.max_tokens_per_run, cfg.budget.max_seconds_per_run, cfg.budget.assembler_reserve)
        meter.usage = st.usage.model_copy()
        meter.by_role = {r: u.model_copy() for r, u in st.usage_by_role.items()}
        meter.max_seconds = max(0.0, cfg.budget.max_seconds_per_run - st.elapsed_s)
        t0 = time.monotonic() - st.elapsed_s  # so elapsed_s = now - t0 across pauses
        evidence = EvidenceStore(st.documents)
        ledger = ClaimLedger(st.claims)
        bus = MessageBus(cfg.budget.max_messages_per_agent, messages=st.messages)

        async def report(msg: str, frac: float) -> None:
            if progress:
                try:
                    await progress(st.phase.value, frac, msg)
                except Exception:
                    pass

        try:
            if st.phase == RunPhase.PLANNING:
                await report("Commander is planning", 0.05)
                st.plan = await make_plan(st.task, evidence.all(), meter, cfg, web_search=self.search is not None)
                st.phase = RunPhase.WORKING
                self.store.log(run_id, "plan", "commander", plan=st.plan.model_dump())
                self._sync(st, ledger, bus, meter, t0)

            if st.phase in (RunPhase.WORKING, RunPhase.NEEDS_INPUT):
                st.phase = RunPhase.WORKING
                paused = await self._work_loop(st, evidence, ledger, bus, meter, t0, report)
                if paused:
                    return st
        except BudgetExceeded as e:
            st.budget_note = str(e)
            self.store.log(run_id, "budget_exceeded", note=str(e))
        except Exception as e:  # keep the run inspectable rather than losing it
            st.phase = RunPhase.FAILED
            st.error = f"{type(e).__name__}: {e}"
            self.store.log(run_id, "failed", error=st.error)
            self._sync(st, ledger, bus, meter, t0)
            return st

        await report("Writing the final answer", 0.9)
        st.phase = RunPhase.ASSEMBLING
        await self._finish(st, evidence, ledger, bus, meter, t0)
        await report("Done", 1.0)
        return st

    def cancel(self, run_id: str) -> bool:
        """Mark a run cancelled. Final: the store ignores later saves of it, so a round still in flight
        cannot bring it back. Returns False when the run is unknown or already finished."""
        st = self.state(run_id)
        if st is None or st.phase in TERMINAL_PHASES:
            return False
        st.phase = RunPhase.CANCELLED
        st.pending_question_ids = []
        self._save(st)
        self.store.log(run_id, "cancelled")
        return True

    async def _heartbeat(self, run_id: str) -> None:
        while True:
            self.store.touch(run_id)
            await asyncio.sleep(self.settings.runs.heartbeat_s)

    def reap_if_stale(self, st: RunState) -> RunState:
        """A run that is executing but whose process stopped beating its heartbeat is marked failed."""
        if st.phase not in ACTIVE_PHASES:
            return st
        alive = self.store.last_alive(st.run_id)
        if alive is not None and time.time() - alive > self.settings.runs.stale_after_s:
            self.interrupt(st.run_id, STOPPED)
            return self.state(st.run_id) or st
        return st

    def reap_stale(self) -> list[str]:
        """Mark every dead run failed (called when a server starts)."""
        dead = self.store.stale_runs(self.settings.runs.stale_after_s)
        for run_id in dead:
            self.interrupt(run_id, STOPPED)
        return dead

    def interrupt(self, run_id: str, reason: str) -> bool:
        """Mark a run failed because its execution was cut off (e.g. the server stopped mid-run)."""
        st = self.state(run_id)
        if st is None or st.phase in TERMINAL_PHASES:
            return False
        st.phase = RunPhase.FAILED
        st.error = reason
        self._save(st)
        self.store.log(run_id, "interrupted", reason=reason)
        return True

    # ------------------------------------------------------------------ the loop

    async def _work_loop(self, st: RunState, evidence: EvidenceStore, ledger: ClaimLedger, bus: MessageBus,
                         meter: Meter, t0: float, report) -> bool:
        """Returns True if the run paused for caller input."""
        cfg = self.settings
        assert st.plan is not None
        subtasks = {s.id: s for s in st.plan.subtasks}
        names = list(subtasks)

        while True:
            if st.round == 0 and not st.claims:
                active = names
            else:
                active = [n for n in names if n in st.rerun or st.feedback.get(n)]
            if not active:
                break

            await report(f"Round {st.round}: {len(active)} worker(s) running", min(0.8, 0.15 + 0.2 * st.round))
            for n in active:
                withdrawn = ledger.withdraw_author(n)  # a rerun replaces the worker's unverified claims
                if withdrawn:
                    self.store.log(st.run_id, "withdrawn", n, round=st.round, claim_ids=withdrawn)
            results = await asyncio.gather(*[
                run_worker(task=st.task, subtask=subtasks[n], teammates=[m for m in names if m != n], evidence=evidence,
                           ledger=ledger, feedback=st.feedback.get(n, []), inbox=bus.render_inbox(n),
                           revision=st.round, meter=meter, settings=cfg, searches_left=self._searches_left(st),
                           past_searches=[s for s in st.searches if s.requested_by == n])
                for n in active
            ], return_exceptions=True)
            # One worker's failure must not throw away its teammates' finished (and paid-for) work.
            outputs: list[WorkerOutput] = []
            budget_exc: BudgetExceeded | None = None
            crashes: list[Exception] = []
            for n, res in zip(active, results):
                if isinstance(res, BudgetExceeded):
                    budget_exc = budget_exc or res
                elif isinstance(res, Exception):
                    crashes.append(res)
                    outputs.append(WorkerOutput(subtask_id=n, error=f"{type(res).__name__}: {res}"))
                elif isinstance(res, BaseException):
                    raise res
                else:
                    outputs.append(res)
            if crashes and len(crashes) == len(active):
                raise crashes[0]  # every worker failed (bad key, unknown model...): fail the run visibly
            st.feedback = {}
            st.rerun = []

            new_ids: list[str] = []
            new_questions: list[Question] = []
            known = {normalize(c.text) for c in ledger.supported()}
            for out in outputs:
                if out.error:
                    self.store.log(st.run_id, "worker_error", out.subtask_id, error=out.error)
                for c in out.claims:
                    key = normalize(c.text)
                    if key in known:  # already verified; workers are told not to repeat findings
                        continue
                    known.add(key)
                    ledger.add(c)
                    new_ids.append(c.id)
                for mtype, to, body in out.messages:
                    msg = bus.send(mtype, out.subtask_id, to, body, round=st.round)
                    if msg:
                        self.store.log(st.run_id, "message", out.subtask_id, round=st.round, to=to, type=mtype.value, body=body)
                        if to != "*" and mtype in (MessageType.CHALLENGE, MessageType.REQUEST_INFO) and st.round < cfg.budget.max_revision_rounds:
                            st.rerun.append(to)
                new_questions += self._dedupe_questions(st, out.questions)
                self.store.log(st.run_id, "worker_output", out.subtask_id, round=st.round,
                               claims=[c.model_dump() for c in out.claims], questions=[q.model_dump() for q in out.questions],
                               notes=out.notes)

            if budget_exc is not None:  # keep what was produced (it becomes "unverified"), then stop
                raise budget_exc

            await report(f"Round {st.round}: reviewing {len(new_ids)} claim(s)", min(0.85, 0.25 + 0.2 * st.round))
            verdicts = await evidence_review(new_ids, ledger, evidence, meter, cfg)
            for v in verdicts:
                self.store.log(st.run_id, "verdict", "evidence_reviewer", claim_id=v.claim_id, supported=v.supported,
                               reason=v.reason, stage=v.stage)
                if not v.supported:
                    c = ledger.get(v.claim_id)
                    if c:
                        st.feedback.setdefault(c.author, []).append(f'Claim "{c.text}" was rejected: {v.reason}.')
                        bus.send(MessageType.VERDICT, "evidence_reviewer", c.author, f"[{c.id}] rejected: {v.reason}", round=st.round)

            await self._run_searches(st, outputs, evidence, subtasks, report)

            if new_questions and st.question_rounds >= cfg.budget.max_question_rounds:
                for q in new_questions:  # asked too often: record as unanswered instead of pausing again
                    st.questions.append(q)
                    st.answers[q.id] = None
                new_questions = []
            if new_questions and cfg.features.ask_caller:
                st.question_rounds += 1
                st.questions += new_questions
                st.pending_question_ids = [q.id for q in new_questions]
                st.rerun = sorted(set(st.rerun) | {q.asked_by for q in new_questions})
                st.phase = RunPhase.NEEDS_INPUT
                for q in new_questions:
                    self.store.log(st.run_id, "question", q.asked_by, question=q.model_dump())
                self._sync(st, ledger, bus, meter, t0)
                return True

            st.contradictions = await consistency_review(ledger, meter, cfg)
            for k in st.contradictions:
                self.store.log(st.run_id, "contradiction", "consistency_reviewer", **k.model_dump())
                for cid, other in ((k.claim_a, k.claim_b), (k.claim_b, k.claim_a)):
                    c, o = ledger.get(cid), ledger.get(other)
                    if c and o:
                        ledger.set_status(cid, ClaimStatus.DISPUTED, f"conflicts with {other}: {k.explanation}")
                        st.feedback.setdefault(c.author, []).append(
                            f'Your claim "{c.text}" conflicts with "{o.text}" ({k.explanation}). Re-check your sources; keep it only if the evidence is clear.')

            st.uncovered = await scope_review(st.task, st.plan, ledger, meter, cfg)
            if st.uncovered:
                self.store.log(st.run_id, "scope", "scope_reviewer", uncovered=st.uncovered)
                req_owner = {rid: s.id for s in st.plan.subtasks for rid in s.requirement_ids}
                texts = {r.id: r.text for r in st.plan.requirements}
                for rid, missing in st.uncovered.items():
                    owner = req_owner.get(rid, names[0])
                    st.feedback.setdefault(owner, []).append(f'Requirement "{texts.get(rid, rid)}" is not covered yet: {missing}.')

            self._sync(st, ledger, bus, meter, t0)
            if not st.feedback and not st.rerun:
                break
            if st.round >= cfg.budget.max_revision_rounds:
                for author in list(st.feedback):
                    bus.send(MessageType.ESCALATE, author, "commander", "revision limit reached", round=st.round)
                self.store.log(st.run_id, "revision_limit", round=st.round, open_feedback=st.feedback)
                break
            st.round += 1
        return False

    # ------------------------------------------------------------------ web search

    def _searches_left(self, st: RunState) -> int | None:
        """None = search not configured. 0 in the last round too: results would arrive after the last worker turn."""
        if self.search is None:
            return None
        if st.round >= self.settings.budget.max_revision_rounds:
            return 0
        return max(0, self.settings.search.max_queries_per_run - len(st.searches))

    async def _run_searches(self, st: RunState, outputs: list[WorkerOutput], evidence: EvidenceStore,
                            subtasks: dict[str, Subtask], report) -> None:
        """Run the searches workers asked for. Results become citable documents, and each worker that got
        results runs again next round to use them. Failures are logged, never fatal."""
        requests = [(out.subtask_id, q) for out in outputs for q in out.searches]
        if not requests or self.search is None:
            return
        cfg = self.settings.search
        done = {normalize(s.query) for s in st.searches}
        todo: list[tuple[str, str]] = []
        for who, q in requests:
            key = normalize(q)
            reason = None
            if st.round >= self.settings.budget.max_revision_rounds:
                reason = "no revision round left to use the results"
            elif key in done:
                reason = "already searched in this run"
            elif len(st.searches) + len(todo) >= cfg.max_queries_per_run:
                reason = "search limit for this run reached"
            if reason:
                self.store.log(st.run_id, "search_skipped", who, query=q, reason=reason)
                continue
            done.add(key)
            todo.append((who, q))
        if not todo:
            return

        await report(f"Round {st.round}: {len(todo)} web search(es)", min(0.85, 0.25 + 0.2 * st.round))
        results = await asyncio.gather(*[self.search.search(q, cfg.max_results) for _, q in todo], return_exceptions=True)
        known_urls = {d.url: d.id for d in st.documents if d.url}
        for (who, q), res in zip(todo, results):
            rec = SearchRecord(query=q, requested_by=who, round=st.round)
            if isinstance(res, BaseException) and not isinstance(res, Exception):
                raise res
            if isinstance(res, Exception):
                rec.error = f"{type(res).__name__}: {res}"[:300]
            else:
                for doc in res[: cfg.max_results]:
                    if doc.url and doc.url in known_urls:  # same page found again: reuse it
                        if known_urls[doc.url] not in rec.doc_ids:
                            rec.doc_ids.append(known_urls[doc.url])
                        continue
                    doc = doc.model_copy(update={"id": self._new_web_id(st), "kind": "web", "query": q})
                    st.documents.append(doc)
                    evidence.add(doc)
                    if doc.url:
                        known_urls[doc.url] = doc.id
                    rec.doc_ids.append(doc.id)
            if rec.doc_ids:
                contract = subtasks[who].contract
                if contract.doc_ids:  # an empty list already means "every document"
                    contract.doc_ids += [d for d in rec.doc_ids if d not in contract.doc_ids]
                if who not in st.rerun:
                    st.rerun.append(who)
            st.searches.append(rec)
            docs = {d.id: d for d in st.documents}
            self.store.log(st.run_id, "search", who, query=q, round=st.round, error=rec.error,
                           results=[{"id": i, "title": docs[i].title, "url": docs[i].url} for i in rec.doc_ids])

    @staticmethod
    def _new_web_id(st: RunState) -> str:
        used = {d.id for d in st.documents}
        n = sum(1 for d in st.documents if d.query is not None) + 1
        while f"web{n}" in used:
            n += 1
        return f"web{n}"

    # ------------------------------------------------------------------ helpers

    def _dedupe_questions(self, st: RunState, qs: list[Question]) -> list[Question]:
        seen = {normalize(q.text) for q in st.questions}
        out = []
        for q in qs:
            key = normalize(q.text)
            if q.blocking and key not in seen:
                seen.add(key)
                q.id = f"q{len(st.questions) + len(out) + 1}"
                out.append(q)
        return out

    def _apply_answers(self, st: RunState, answers: dict[str, str | None]) -> None:
        by_id = {q.id: q for q in st.questions}
        for qid in st.pending_question_ids:
            ans = answers.get(qid)
            ans = ans.strip() if isinstance(ans, str) else None
            st.answers[qid] = ans or None
            q = by_id.get(qid)
            if q and ans:
                # the caller's answer becomes citable evidence
                st.documents.append(Document(id=f"answer_{qid}", title=f"Caller answer: {q.text}", kind="user_answer",
                                             text=f"Question: {q.text}\nAnswer from the caller: {ans}"))
            self.store.log(st.run_id, "answer", "caller", question_id=qid, answered=bool(ans))
        st.pending_question_ids = []

    def _sync(self, st: RunState, ledger: ClaimLedger, bus: MessageBus, meter: Meter, t0: float) -> None:
        st.claims = ledger.all()
        st.messages = bus.messages
        st.usage = meter.usage.model_copy()
        st.usage_by_role = {r: u.model_copy() for r, u in meter.by_role.items()}
        st.elapsed_s = time.monotonic() - t0
        self._save(st)

    def _save(self, st: RunState) -> None:
        self.store.save(st.run_id, st.task, st.phase.value, st.model_dump(mode="json"), owner=st.owner)

    def _gaps(self, st: RunState, ledger: ClaimLedger) -> list[Gap]:
        gaps: list[Gap] = []
        for q in st.questions:
            if q.id in st.answers and st.answers[q.id] is None:
                gaps.append(Gap(kind="unanswered_question", text=f"{q.text} (not answered, so it was not assumed)", ref=q.id))
        for c in ledger.by_status(ClaimStatus.REJECTED, ClaimStatus.UNVERIFIED):
            gaps.append(Gap(kind="unverified_claim", text=f'"{c.text}" ({c.review_notes[-1] if c.review_notes else "unsupported"})', ref=c.id))
        disputed = {c.id: c for c in ledger.by_status(ClaimStatus.DISPUTED)}
        for k in st.contradictions:
            if k.claim_a in disputed and k.claim_b in disputed:
                gaps.append(Gap(kind="dispute", text=f'Sources disagree: "{disputed[k.claim_a].text}" vs "{disputed[k.claim_b].text}". {k.explanation}', ref=f"{k.claim_a},{k.claim_b}"))
        texts = {r.id: r.text for r in (st.plan.requirements if st.plan else [])}
        for rid, missing in st.uncovered.items():
            gaps.append(Gap(kind="uncovered_requirement", text=f"{texts.get(rid, rid)}: {missing}", ref=rid))
        if st.budget_note:
            gaps.append(Gap(kind="budget", text=f"The run stopped early ({st.budget_note}); some work may be incomplete."))
        return gaps

    async def _finish(self, st: RunState, evidence: EvidenceStore, ledger: ClaimLedger, bus: MessageBus, meter: Meter, t0: float) -> None:
        for c in ledger.by_status(ClaimStatus.REJECTED, ClaimStatus.PENDING):
            ledger.set_status(c.id, ClaimStatus.UNVERIFIED)
        gaps = self._gaps(st, ledger)
        supported = ledger.supported()
        answer, stats = await assemble(st.task, supported, gaps, st.questions, meter, self.settings, documents=st.documents)
        self._sync(st, ledger, bus, meter, t0)
        st.result = RunResult(
            run_id=st.run_id, answer=answer, mode=st.plan.mode if st.plan else "solo", supported_claims=supported,
            gaps=gaps, contradictions=st.contradictions, questions_asked=st.questions, rounds=st.round + 1, usage=st.usage,
        )
        st.phase = RunPhase.DONE
        self.store.log(st.run_id, "result", "assembler", claims=ledger.stats(), gaps=len(gaps), **stats,
                       tokens=st.usage.total_tokens, cost_usd=round(st.usage.cost_usd, 6))
        self._save(st)
