"""The MCP server (spec 2026-07-28, Python SDK mcp>=2.3).

Tools
- run_task          start a task; returns the verified answer, or asks the caller questions first
- answer_questions  fallback for clients without elicitation support
- get_status / get_result / get_claims / get_trace / list_runs   inspect any run

When the team needs information it does not have, run_task returns an `input_required` result
(Multi Round-Trip Request) with one form per question. The client shows the forms, then retries the
call with the answers; the run id travels in the sealed `request_state`.

Clients that declare the MCP tasks extension get run_task back as a task instead (see tasks.py).
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from mcp.server.mcpserver import Context, MCPServer
from mcp_types import ElicitRequest, ElicitRequestFormParams, InputRequiredResult
from pydantic import BaseModel, Field, ValidationError

from . import __version__
from .config import Settings
from .llm import make_llm  # noqa: F401  (re-exported: older code imports it from here)
from .models import Document, RunPhase
from .orchestrator import Orchestrator, RunState
from .payloads import claims_payload, result_payload, summary
from .search import make_search
from .tasks import LIFESPAN_KEY, RunTasks, principal
from .store import RunStore

INSTRUCTIONS = """Chain of Command runs a reviewed team of AI agents on a task and returns an answer in which every
factual claim is backed by a quoted source, with anything unverified listed as a gap.
Use run_task for substantial, multi-part research or analysis tasks, and pass the source documents' text.
If the team needs facts that are not in the documents, it asks you instead of guessing.
Use get_claims to see every claim with its evidence, and get_trace for the full audit trail.
If web search is configured, workers may search for public facts; web results are quoted and checked like any document.
Clients that support the MCP tasks extension get run_task back as a task: poll it instead of waiting."""


class DocumentIn(BaseModel):
    title: str = Field("", description="Short name of the document")
    text: str = Field(description="Full text the team may quote from")
    id: str | None = Field(None, description="Optional stable id; generated if missing")
    url: str | None = None


class RunTaskArgs(BaseModel):
    task: str
    documents: list[DocumentIn] | None = None


def _to_documents(docs: list[DocumentIn] | None) -> list[Document]:
    out: list[Document] = []
    used: set[str] = set()
    for i, d in enumerate(docs or []):
        did = (d.id or f"doc{i + 1}").strip() or f"doc{i + 1}"
        if did in used:
            did = f"{did}_{i + 1}"
        used.add(did)
        out.append(Document(id=did, title=d.title, text=d.text, url=d.url, kind="web" if d.url else "document"))
    return out


def _elicitation_supported(ctx: Context) -> bool:
    try:
        caps = ctx.client_capabilities
    except Exception:
        return False
    el = getattr(caps, "elicitation", None) if caps else None
    if el is None:
        return False
    form = getattr(el, "form", None)
    url = getattr(el, "url", None)
    return form is not None or url is None  # an empty elicitation capability means form mode


def _question_forms(st: RunState, question_ids: list[str]) -> dict[str, ElicitRequest]:
    """One elicitation form per question; used for input_required results and for task inputRequests."""
    qs = {q.id: q for q in st.questions}
    requests = {}
    for qid in question_ids:
        q = qs[qid]
        requests[qid] = ElicitRequest(
            params=ElicitRequestFormParams(
                message=f"Chain of Command needs this to avoid guessing: {q.text}"
                        + (f" ({q.why})" if q.why else "") + " Leave empty to skip. Never enter passwords or keys here.",
                requested_schema={
                    "type": "object",
                    "properties": {"answer": {"type": "string", "title": q.text[:120], "description": q.why[:300]}},
                    "required": [],
                },
            )
        )
    return requests


def _questions_as_input_required(st: RunState) -> InputRequiredResult:
    return InputRequiredResult(input_requests=_question_forms(st, st.pending_question_ids), request_state=st.run_id)


def _answers_from_responses(responses: dict[str, Any]) -> dict[str, str | None]:
    answers: dict[str, str | None] = {}
    for qid, resp in responses.items():
        action = getattr(resp, "action", None)
        content = getattr(resp, "content", None) or {}
        val = content.get("answer") if action == "accept" else None
        answers[qid] = str(val) if val not in (None, "") else None
    return answers


def build_server(orchestrator: Orchestrator) -> MCPServer:
    orch = orchestrator

    def start_run(arguments: dict[str, Any]) -> str | None:
        try:
            args = RunTaskArgs.model_validate(arguments)
        except ValidationError:
            return None
        return orch.create(args.task, _to_documents(args.documents), owner=principal())

    def visible(run_id: str) -> RunState | None:
        """The run, unless it belongs to another authenticated caller (then it looks exactly like a missing run)."""
        st = orch.state(run_id)
        if st is None or (st.owner is not None and st.owner != principal()):
            return None
        return orch.reap_if_stale(st)  # a run whose process died shows as failed, not "working" forever

    tasks = None
    if orch.settings.tasks.enabled:
        tasks = RunTasks(orch, orch.settings.tasks, tool="run_task", start=start_run, summarize=summary,
                         input_requests=_question_forms)

    @asynccontextmanager
    async def lifespan(_server: MCPServer) -> AsyncIterator[dict[str, Any]]:
        orch.reap_stale()  # runs left mid-way by a process that died
        if tasks is None:
            yield {}
            return
        async with tasks.running() as task_group:  # background runs live (and stop) with the server
            yield {LIFESPAN_KEY: task_group}

    mcp = MCPServer("chain-of-command", instructions=INSTRUCTIONS, version=__version__,
                    extensions=[tasks] if tasks else None, lifespan=lifespan)

    async def _progress(ctx: Context):
        async def fn(phase: str, frac: float, msg: str) -> None:
            await ctx.report_progress(frac, 1.0, f"[{phase}] {msg}")
        return fn

    @mcp.tool()
    async def run_task(task: str, ctx: Context, documents: list[DocumentIn] | None = None) -> dict | InputRequiredResult:
        """Run a reviewed multi-agent team on a task.

        Pass every source document's text in `documents`; factual claims must quote them.
        Returns the answer with claim citations like [c3] and a list of gaps. If the team needs
        information that is not in the documents, it asks for it instead of guessing.
        Clients that support the MCP tasks extension get a task handle at once and poll for the result.
        """
        if ctx.request_state:  # retry of an earlier call that asked questions
            run_id = ctx.request_state
            if visible(run_id) is None:
                return {"error": f"unknown run {run_id}"}
            answers = _answers_from_responses(dict(ctx.input_responses or {}))
            st = await orch.advance(run_id, answers=answers, progress=await _progress(ctx))
        else:
            st = await orch.run(task, _to_documents(documents), progress=await _progress(ctx), owner=principal())
        if st.phase == RunPhase.NEEDS_INPUT and _elicitation_supported(ctx):
            return _questions_as_input_required(st)
        return summary(st)

    @mcp.tool()
    async def answer_questions(run_id: str, answers: dict[str, str], ctx: Context) -> dict:
        """Answer the questions a run asked (for clients that cannot show forms). Empty answer = declined."""
        st = visible(run_id)
        if st is None:
            return {"error": f"unknown run {run_id}"}
        if st.phase != RunPhase.NEEDS_INPUT:  # never let answers restart a run that is not waiting for them
            return {**summary(st), "error": "This run is not waiting for answers"}
        st = await orch.advance(run_id, answers={k: (v or None) for k, v in answers.items()}, progress=await _progress(ctx))
        return summary(st)

    @mcp.tool()
    async def get_status(run_id: str) -> dict:
        """Current phase of a run, with any questions waiting for an answer."""
        st = visible(run_id)
        if st is None:
            return {"error": f"unknown run {run_id}"}
        out = summary(st)
        out.pop("answer", None)
        out.update(round=st.round, claims=len(st.claims), tokens=st.usage.total_tokens)
        return out

    @mcp.tool()
    async def get_result(run_id: str) -> dict:
        """Final answer plus every gap (unverified claims, disputes, unanswered questions, uncovered requirements)."""
        st = visible(run_id)
        if st is None:
            return {"error": f"unknown run {run_id}"}
        return result_payload(st)

    @mcp.tool()
    async def get_claims(run_id: str, status: str | None = None) -> dict:
        """Every claim in the ledger with its quoted evidence and review notes. Filter by status:
        supported, rejected, unverified, disputed, withdrawn."""
        st = visible(run_id)
        if st is None:
            return {"error": f"unknown run {run_id}"}
        try:
            return claims_payload(st, status)
        except ValueError:
            return {"error": f"unknown status {status}"}

    @mcp.tool()
    async def get_trace(run_id: str, kinds: list[str] | None = None, limit: int = 200) -> dict:
        """The audit trail: plan, worker outputs, verdicts, messages, questions, answers, result.
        Optional `kinds` filter, e.g. ["verdict", "message"]."""
        if visible(run_id) is None:
            return {"error": f"unknown run {run_id}"}
        events = orch.store.events(run_id, kinds=kinds, limit=max(1, min(limit, 2000)))
        return {"run_id": run_id, "events": events}

    @mcp.tool()
    async def list_runs(limit: int = 20) -> dict:
        """Most recent runs (only your own when the server authenticates callers)."""
        return {"runs": orch.store.list_runs(max(1, min(limit, 200)), owner=principal(), everyone=False)}

    return mcp


def main(config: str | None = None, llm: str | None = None, overrides: list[str] | None = None) -> None:
    settings = Settings.load(config)
    if overrides:
        settings = settings.with_overrides(list(overrides))
    orch = Orchestrator(make_llm(llm, settings), settings, RunStore(settings.database()), search=make_search(settings.search))
    build_server(orch).run("stdio")


if __name__ == "__main__":
    main()
