"""Terminal view of a run for `coc demo`, `coc run`, `coc show` and `coc answer`.

The view reads the run's event log (the same audit trail `get_trace` serves) and prints each new event as it
happens: the plan, every verdict, searches, messages, contradictions. Then it shows the answer and a summary.
`replay` prints a finished or paused run from the same log, so a past run looks the way it did live.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable
from contextlib import AbstractContextManager, nullcontext
from typing import Any

from rich.console import Console
from rich.markdown import Markdown
from rich.panel import Panel
from rich.status import Status
from rich.table import Table
from rich.text import Text
from rich.tree import Tree

from . import __version__
from .evidence import normalize
from .models import TERMINAL_PHASES, ClaimStatus, Document, Question, RunPhase
from .orchestrator import Orchestrator, RunState

from .style import ACCENT, BAD, OK, WARN, symbols_for

_ROUND = re.compile(r"^Round (\d+): \d+ worker")


def _short(text: str, n: int = 110) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= n else text[: n - 1] + "…"


def _tokens(n: int) -> str:
    return f"{n / 1000:.1f}k" if n >= 1000 else str(n)


class RunView:
    """Prints a run as it happens. Call `header`, then `progress()` as the orchestrator's progress callback inside
    `working()`, then `flush()` and `result()`."""

    def __init__(self, console: Console, orch: Orchestrator, *, replay: bool = False):
        self.console = console
        self.orch = orch
        self.replay = replay  # printing a stored run: rounds and questions come from the log, not from progress
        self.answers: dict[str, str | None] = {}  # replay: the caller's answers, which the log does not hold
        self.run_id: str | None = None
        self._seen = 0
        self._round: int | None = None
        self._claims: dict[str, str] = {}
        self._roles: dict[str, str] = {}
        self._status: Status | None = None
        self._verified: set[str] = set()  # normalised texts of verified claims
        self._uncovered: dict[str, str] = {}
        self.sym = symbols_for(console)

    # ------------------------------------------------------------------ header and progress

    def header(self, task: str, documents: list[Document], model: str | None = None, run: str | None = None) -> None:
        grid = Table.grid(padding=(0, 2))
        grid.add_column(style="dim", no_wrap=True)
        grid.add_column()
        grid.add_row("Task", Text(task, style="bold"))
        grid.add_row("Sources", Text(", ".join(d.title or d.id for d in documents) or "none"))  # titles are data, not markup
        if model:
            grid.add_row("Models", Text(model))
        if run:
            grid.add_row("Run", Text(run))
        self.console.print(Panel(grid, title=f"[bold {ACCENT}]Chain of Command[/]", title_align="left",
                                 subtitle=f"[dim]v{__version__}[/]", subtitle_align="right", border_style=ACCENT,
                                 padding=(1, 2)))

    def working(self) -> AbstractContextManager[Any]:
        """A spinner with the current step; events are printed above it. No spinner in a pipe or a recording
        (the SVG for the README), where its frames would end up in the output."""
        if self.console.record or not self.console.is_terminal:
            self._status = None
            return nullcontext()
        self._status = self.console.status("Starting", spinner="dots", spinner_style=ACCENT)
        return self._status

    def _round_rule(self, n: int) -> None:
        if n != self._round:
            self._round = n
            self.console.rule(Text(f"Round {n}", style="dim"), style="dim", align="left")

    def progress(self) -> Callable[[str, float, str], Awaitable[None]]:
        async def report(phase: str, frac: float, message: str) -> None:
            self.flush()
            m = _ROUND.match(message)
            if m:
                self._round_rule(int(m.group(1)))
            if self._status is not None:
                self._status.update(Text.assemble((message, "bold"), (f"  {frac:.0%}", "dim")))
        return report

    # ------------------------------------------------------------------ events

    def flush(self) -> None:
        """Print every event logged since the last call."""
        if self.run_id is None:
            return
        events = self.orch.store.events(self.run_id, limit=1_000_000)
        for ev in events[self._seen:]:
            self._event(ev)
        self._seen = len(events)

    def _line(self, icon: str, style: str, label: str, text: str | Text, note: str | None = None) -> None:
        grid = Table.grid(padding=(0, 1))
        grid.add_column(width=2, no_wrap=True)
        grid.add_column(width=5, no_wrap=True, style="dim")
        grid.add_column(ratio=1)
        grid.add_row(Text(icon, style=style), Text(label), text if isinstance(text, Text) else Text(text))
        if note:
            grid.add_row("", "", Text(note, style="dim"))
        self.console.print(grid)

    def _event(self, ev: dict[str, Any]) -> None:
        kind, agent = ev["kind"], ev.get("agent") or ""
        if self.replay and ev.get("round") is not None and kind != "revision_limit":
            self._round_rule(int(ev["round"]))  # live, the rule comes from the progress messages
        if kind == "plan":
            self._plan(ev["plan"])
        elif kind == "worker_output":
            claims = ev.get("claims", [])
            for c in claims:
                self._claims[c["id"]] = c["text"]
            known = sum(1 for c in claims if normalize(c["text"]) in self._verified)
            n, q = len(claims) - known, len(ev.get("questions", []))
            what = [f"{n} new claim{'s' * (n != 1)}"] + ([f"{known} already verified"] if known else [])
            what += [f"{q} question{'s' * (q != 1)}"] if q else []
            role = self._roles.get(agent, "")
            self._line(self.sym["dot"], ACCENT, agent, Text.assemble((role, ACCENT), ("  " + ", ".join(what), "dim")))
        elif kind == "worker_error":
            self._line(self.sym["warn"], BAD, agent, Text("worker failed", style=BAD), _short(ev.get("error", ""), 160))
        elif kind == "verdict":
            cid, text = ev["claim_id"], _short(self._claims.get(ev["claim_id"], ""))
            sym = self.sym
            if ev.get("stage") == "skipped":
                self._line(sym["skip"], "dim", cid, Text(text, style="dim"), "not reviewed")
            elif ev["supported"]:
                self._verified.add(normalize(self._claims.get(cid, "")))
                self._line(sym["ok"], f"bold {OK}", cid, text)
            else:
                self._line(sym["bad"], f"bold {BAD}", cid, Text(text, style=BAD), ev.get("reason"))
        elif kind == "withdrawn":
            self._line(self.sym["redo"], "dim", agent, Text(f"revising, withdrew {', '.join(ev['claim_ids'])}", style="dim"))
        elif kind == "message":
            to = "everyone" if ev["to"] == "*" else ev["to"]
            body = Text.assemble((f"{agent} {self.sym['arrow']} {to} ", "bold"), (f"({ev['type']}) ", "dim"),
                                 _short(ev["body"], 90))
            self._line(self.sym["msg"], ACCENT, "", body)
        elif kind == "search":
            found = ev.get("error") or (", ".join(r["id"] for r in ev.get("results", [])) or "nothing found")
            body = Text.assemble(("searched ", "dim"), (f"\"{_short(ev['query'], 70)}\"", "bold"),
                                 (f" {self.sym['arrow']} ", "dim"), found)
            self._line(self.sym["web"], ACCENT, agent, body)
        elif kind == "search_skipped":
            self._line(self.sym["web"], "dim", agent,
                       Text(f"skipped \"{_short(ev['query'], 60)}\": {ev['reason']}", style="dim"))
        elif kind == "contradiction":
            self._line(self.sym["warn"], f"bold {WARN}", "",
                       Text(f"{ev['claim_a']} conflicts with {ev['claim_b']}", style=WARN), ev.get("explanation"))
        elif kind == "scope":
            uncovered = ev.get("uncovered") or {}
            for rid, missing in uncovered.items():
                if self._uncovered.get(rid) != missing:  # only what changed since the last round
                    self._line(self.sym["skip"], WARN, rid, Text("not covered yet", style=WARN), _short(missing, 140))
            self._uncovered = dict(uncovered)
        elif kind == "revision_limit":
            self._line(self.sym["stop"], "dim", "", Text("revision limit reached, finishing with what is verified", style="dim"))
        elif kind == "budget_exceeded":
            self._line(self.sym["stop"], WARN, "", Text("budget reached, finishing with what is verified", style=WARN),
                       ev.get("note"))
        elif kind in ("failed", "interrupted"):
            self._line(self.sym["warn"], BAD, "", Text(_short(ev.get("error") or ev.get("reason") or kind, 200), style=BAD))
        elif kind == "question" and self.replay:
            q = ev.get("question") or {}
            self.console.print()
            self.console.print(Text.assemble((self.sym["q"] + " ", f"bold {ACCENT}"), ("The team asked: ", "bold"),
                                             q.get("text", "")))
            if q.get("why"):
                self.console.print(Text(f"  {q['why']}", style="dim"))
        elif kind == "answer" and self.replay:
            ans = self.answers.get(ev.get("question_id", "")) if ev.get("answered") else None
            self.console.print(Text.assemble((f"  {self.sym['prompt']} ", ACCENT), ans or "(declined)"))
            self.console.print()
        # created, result, task_*, and live questions and answers (asked through `ask`): shown elsewhere

    def _plan(self, plan: dict[str, Any]) -> None:
        subtasks, reqs = plan.get("subtasks", []), plan.get("requirements", [])
        for s in subtasks:
            self._roles[s["id"]] = s["contract"]["role"].replace("_", " ")
        n = len(subtasks)
        sep = self.sym["sep"]
        tree = Tree(Text.assemble(("Plan  ", "bold"), (plan.get("mode", ""), f"bold {ACCENT}"),
                                  (f" {sep} {n} worker{'s' * (n != 1)} {sep} {len(reqs)} requirements", "dim")),
                    guide_style="dim")
        for s in subtasks:
            ids = " ".join(s.get("requirement_ids", []))
            tree.add(Text.assemble((s["id"], "bold"), "  ", (self._roles[s["id"]], ACCENT), (f"  {ids}", "dim"),
                                   ("\n" + _short(s["contract"]["objective"], 100), "dim")))
        self.console.print(tree)

    # ------------------------------------------------------------------ questions and result

    def ask(self, question: Question, auto_answer: str | None) -> str | None:
        self.console.print()
        self.console.print(Text.assemble((self.sym["q"] + " ", f"bold {ACCENT}"), ("The team asks: ", "bold"), question.text))
        if question.why:
            self.console.print(Text(f"  {question.why}", style="dim"))
        if auto_answer is not None:
            self.console.print(Text.assemble((f"  {self.sym['prompt']} ", ACCENT), auto_answer or "(declined)",
                                             ("  auto", "dim")))
            return auto_answer or None
        answer = self.console.input(f"  [{ACCENT}]{self.sym['prompt']}[/] [dim](empty to decline)[/] ").strip()
        return answer or None

    def result(self, st: RunState) -> None:
        self.console.print()
        if st.phase != RunPhase.DONE or st.result is None:
            self.console.print(Panel(Text(st.error or "no result", style=BAD), title=f"Run {st.phase.value}",
                                     title_align="left", border_style=BAD))
            return
        r = st.result
        self.console.print(Panel(Markdown(r.answer), title="[bold]Answer[/]", title_align="left", border_style=ACCENT,
                                 padding=(1, 2)))
        counts = {s: sum(1 for c in st.claims if c.status == s) for s in ClaimStatus}
        sym = self.sym
        parts = [Text(f"{sym['ok']} {counts[ClaimStatus.SUPPORTED]} verified", style=f"bold {OK}")]
        for status, icon, style in ((ClaimStatus.REJECTED, sym["bad"], BAD), (ClaimStatus.UNVERIFIED, sym["q"], WARN),
                                    (ClaimStatus.DISPUTED, sym["warn"], WARN), (ClaimStatus.WITHDRAWN, sym["redo"], "dim")):
            if counts[status]:
                parts.append(Text(f"{icon} {counts[status]} {status.value}", style=style))
        n_q, n_s = len(st.questions), len(st.searches)
        parts.append(Text(f"{r.rounds} round{'s' * (r.rounds != 1)}", style="dim"))
        if n_q:
            parts.append(Text(f"{n_q} question{'s' * (n_q != 1)}", style="dim"))
        if n_s:
            parts.append(Text(f"{n_s} search{'es' * (n_s != 1)}", style="dim"))
        parts.append(Text(f"{_tokens(r.usage.total_tokens)} tokens", style="dim"))
        if r.usage.cost_usd:
            parts.append(Text(f"${r.usage.cost_usd:.4f}", style="dim"))
        self.console.print(Text(f"  {sym['sep']}  ", style="dim").join(parts))
        self.console.print(Text(f"Inspect every claim and step: coc show {st.run_id} --claims --trace", style="dim"))


class NoInput(Exception):
    """The caller asked never to be prompted (--no-input): a question pauses the run instead."""


def _ask_pending(view: RunView, st: RunState, auto_answer: str | None, no_input: bool = False) -> dict[str, str | None]:
    if no_input and auto_answer is None:
        raise NoInput
    questions = {q.id: q for q in st.questions}
    answers = {qid: view.ask(questions[qid], auto_answer) for qid in st.pending_question_ids}
    view.console.print()
    return answers


async def _drive(view: RunView, answers: dict[str, str | None] | None, auto_answer: str | None,
                 no_input: bool = False) -> RunState:
    """Advance the run, asking the caller whenever it pauses, until it finishes; then print the result."""
    while True:
        with view.working():
            try:
                st = await view.orch.advance(view.run_id, answers=answers, progress=view.progress())
            except asyncio.CancelledError:  # Ctrl+C: record it now, so the run doesn't look alive until it goes stale
                view.orch.interrupt(view.run_id, "Stopped from the terminal (Ctrl+C).")
                raise
            view.flush()
        if st.phase != RunPhase.NEEDS_INPUT:
            break
        try:
            answers = _ask_pending(view, st, auto_answer, no_input)
        except (EOFError, KeyboardInterrupt, NoInput):  # the run is saved and waits; nothing is lost
            if no_input:  # nobody saw the questions: show them with the way to answer
                questions = {q.id: q for q in st.questions}
                for qid in st.pending_question_ids:
                    view.console.print(Text.assemble((view.sym["q"] + " ", f"bold {ACCENT}"),
                                                     ("The team asks: ", "bold"), questions[qid].text))
            view.console.print(Text.assemble(("\nPaused. ", f"bold {WARN}"),
                                             (f"Answer later with: coc answer {st.run_id}", "dim")))
            return st
    view.result(st)
    return st


async def watch(console: Console, orch: Orchestrator, task: str, documents: list[Document], *, model: str,
                auto_answer: str | None = None, no_input: bool = False) -> RunState:
    """Run a task in the terminal: header, live narrative, questions, answer, summary. With no_input, a question
    pauses the run instead of prompting (unless auto_answer answers it)."""
    view = RunView(console, orch)
    view.header(task, documents, model)
    view.run_id = orch.create(task, documents)
    return await _drive(view, None, auto_answer, no_input)


async def resume(console: Console, orch: Orchestrator, run_id: str, *, model: str,
                 auto_answer: str | None = None, no_input: bool = False) -> RunState:
    """Continue a run that is waiting for the caller: ask its open questions, then run it to the end."""
    st = orch.state(run_id)
    if st is None:
        raise LookupError(f"no run {run_id!r}")
    if st.phase != RunPhase.NEEDS_INPUT:
        raise ValueError(f"run {run_id} is {st.phase.value}, not waiting for answers")
    view = RunView(console, orch)
    view.header(st.task, st.documents, model, run=run_id)
    view.run_id = run_id
    view._seen = len(orch.store.events(run_id, limit=1_000_000))  # the history is in `coc show`
    view._claims = {c.id: c.text for c in st.claims}
    try:
        answers = _ask_pending(view, st, auto_answer, no_input)
    except (EOFError, KeyboardInterrupt, NoInput):
        view.console.print(Text("\nNothing answered; the run still waits.", style="dim"))
        return st
    return await _drive(view, answers, auto_answer, no_input)


async def stream_json(orch: Orchestrator, emit: Callable[[dict[str, Any]], None], *, run_id: str,
                      answers: dict[str, str | None] | None = None, auto_answer: str | None = None,
                      skip_history: bool = False) -> RunState:
    """Headless run for scripts (`coc run --json`): every new event as {"type": "event", "event": {...}}, then
    {"type": "result", "result": {...}} in the shape of the MCP get_result tool. Never prompts: a question is
    answered with auto_answer when given, otherwise the run pauses and the result lists the questions."""
    from .payloads import result_payload

    seen = len(orch.store.events(run_id, limit=1_000_000)) if skip_history else 0

    def flush() -> None:
        nonlocal seen
        events = orch.store.events(run_id, limit=1_000_000)
        for ev in events[seen:]:
            emit({"type": "event", "event": ev})
        seen = len(events)

    async def progress(_phase: str, _frac: float, _message: str) -> None:
        flush()

    while True:
        try:
            st = await orch.advance(run_id, answers=answers, progress=progress)
        except asyncio.CancelledError:
            orch.interrupt(run_id, "Stopped from the terminal (Ctrl+C).")
            raise
        flush()
        if st.phase == RunPhase.NEEDS_INPUT and auto_answer is not None:
            answers = {qid: auto_answer or None for qid in st.pending_question_ids}
            continue
        break
    emit({"type": "result", "result": result_payload(st)})
    return st


def replay(console: Console, orch: Orchestrator, run_id: str, *, claims: bool = False) -> RunState:
    """Print a stored run as the live view showed it: header, narrative, then the answer or its open questions."""
    st = orch.state(run_id)
    if st is None:
        raise LookupError(f"no run {run_id!r}")
    view = RunView(console, orch, replay=True)
    view.answers = dict(st.answers)
    view.header(st.task, st.documents, run=f"{run_id} {view.sym['sep']} {st.phase.value}")
    view.run_id = run_id
    view.flush()
    if st.phase == RunPhase.NEEDS_INPUT:
        n = len(st.pending_question_ids)
        console.print(Text.assemble((f"Waiting for {n} answer{'s' * (n != 1)}. ", f"bold {WARN}"),
                                    (f"Answer with: coc answer {run_id}", "dim")))
    elif st.phase in TERMINAL_PHASES:
        view.result(st)
    else:
        console.print(Text(f"\nRun is {st.phase.value}.", style="dim"))
    if claims:
        claims_table(console, st)
    return st


def claims_table(console: Console, st: RunState) -> None:
    """Every claim of a run with its status, evidence and review notes."""
    style = {ClaimStatus.SUPPORTED: OK, ClaimStatus.REJECTED: BAD, ClaimStatus.DISPUTED: WARN, ClaimStatus.UNVERIFIED: WARN}
    t = Table(title="Claims", title_justify="left", show_lines=True, expand=True)
    t.add_column("Id", no_wrap=True)
    t.add_column("Status", no_wrap=True)
    t.add_column("Claim", ratio=2)
    t.add_column("Evidence", ratio=2)
    for c in st.claims:
        evidence = "\n".join(f"{s.doc_id}: \"{_short(s.quote, 160)}\"" for s in c.sources)
        if c.basis:
            evidence = (evidence + "\n" if evidence else "") + "from " + ", ".join(c.basis)
        notes = "\n".join(_short(n, 160) for n in c.review_notes)
        t.add_row(Text(c.id), Text(c.status.value, style=style.get(c.status, "dim")),
                  Text.assemble(c.text, (f"\n{c.type.value}, by {c.author}", "dim")),
                  Text.assemble(evidence, (("\n" + notes) if notes else "", "dim")))
    console.print(t if st.claims else Text("No claims.", style="dim"))

