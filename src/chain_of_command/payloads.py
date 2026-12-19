"""The JSON shapes of a run, shared by the MCP tools (get_result, get_claims) and `coc show --json`, so scripts and
MCP clients see one format. No MCP import here: the CLI uses this without loading the SDK."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from .models import ClaimStatus, RunPhase

if TYPE_CHECKING:
    from .orchestrator import RunState


def summary(st: RunState) -> dict[str, Any]:
    base: dict[str, Any] = {"run_id": st.run_id, "status": st.phase.value}
    if st.phase == RunPhase.DONE and st.result:
        r = st.result
        base.update(
            mode=r.mode,
            answer=r.answer,
            supported_claims=len(r.supported_claims),
            gaps=len(r.gaps),
            questions_asked=len(r.questions_asked),
            rounds=r.rounds,
            tokens=r.usage.total_tokens,
            cost_usd=round(r.usage.cost_usd, 4),
            hint="Call get_claims for each claim's quoted evidence, or get_trace for the audit trail.",
        )
    elif st.phase == RunPhase.NEEDS_INPUT:
        qs = {q.id: q for q in st.questions}
        base.update(
            questions=[{"id": qid, "text": qs[qid].text, "why": qs[qid].why} for qid in st.pending_question_ids],
            next="Call answer_questions with this run_id and {question_id: answer}. Leave an answer empty to decline; "
                 "declined questions are reported as gaps, never guessed.",
        )
    elif st.phase == RunPhase.FAILED:
        base["error"] = st.error
    elif st.phase == RunPhase.CANCELLED:
        base["note"] = "The run was cancelled before it finished. get_claims shows what was verified until then."
    return base


def result_payload(st: RunState) -> dict[str, Any]:
    """Final answer plus every gap, contradiction, web source and search (get_result)."""
    if not st.result:
        return summary(st)
    r = st.result
    return {**summary(st), "gap_list": [g.model_dump() for g in r.gaps],
            "contradictions": [c.model_dump() for c in r.contradictions],
            "web_sources": [{"id": d.id, "title": d.title, "url": d.url, "query": d.query}
                            for d in st.documents if d.query is not None],
            "searches": [s.model_dump() for s in st.searches],
            "usage_by_role": {k: v.model_dump() for k, v in st.usage_by_role.items()}}


def claims_payload(st: RunState, status: str | None = None) -> dict[str, Any]:
    """Every claim with its quoted evidence and review notes (get_claims). Raises ValueError for an unknown status."""
    claims = st.claims
    if status:
        want = ClaimStatus(status)
        claims = [c for c in claims if c.status == want]
    urls = {d.id: d.url for d in st.documents if d.url}
    out = [c.model_dump(mode="json") for c in claims]
    for c in out:
        for s in c["sources"]:
            if s["doc_id"] in urls:
                s["url"] = urls[s["doc_id"]]
    return {"run_id": st.run_id, "count": len(out), "claims": out}
