import json
import re

from chain_of_command.config import Settings
from chain_of_command.demo import DemoLLM
from chain_of_command.llm import ScriptedLLM
from chain_of_command.models import ClaimStatus, Document, RunPhase
from chain_of_command.orchestrator import Orchestrator
from chain_of_command.store import RunStore

TASK = "Compare these vendors and recommend one within our budget."


async def test_team_asks_instead_of_guessing_then_resumes(demo_orch, vendor_docs):
    st = await demo_orch.run(TASK, vendor_docs)
    assert st.phase == RunPhase.NEEDS_INPUT
    assert st.plan.mode == "team" and len(st.plan.subtasks) == 2
    assert [q.text for q in st.questions] == ["What is your monthly budget for this?"]

    st = await demo_orch.advance(st.run_id, answers={st.pending_question_ids[0]: "$1,500 per month"})
    assert st.phase == RunPhase.DONE
    answer = st.result.answer
    assert "$1,500" in answer and "99.99%" not in answer
    # the caller's answer became evidence the budget claim cites
    budget = [c for c in st.claims if "budget" in c.text]
    assert budget and budget[0].status == ClaimStatus.SUPPORTED and budget[0].sources[0].doc_id.startswith("answer_")
    # every citation in the answer points at a supported claim
    supported = {c.id for c in st.result.supported_claims}
    assert set(re.findall(r"\[(c\d+)\]", answer)) <= supported


async def test_planted_fabrication_is_rejected_and_never_reaches_the_answer(demo_orch, vendor_docs):
    st = await demo_orch.run(TASK, vendor_docs)
    st = await demo_orch.advance(st.run_id, answers={st.pending_question_ids[0]: "$900"})
    fab = [c for c in st.claims if "99.99%" in c.text]
    assert fab and fab[0].status in (ClaimStatus.WITHDRAWN, ClaimStatus.UNVERIFIED)
    verdicts = demo_orch.store.events(st.run_id, kinds=["verdict"])
    assert any(not v["supported"] and "quote not found" in v["reason"] for v in verdicts)


async def test_declined_question_becomes_a_gap(demo_orch, vendor_docs):
    st = await demo_orch.run(TASK, vendor_docs)
    st = await demo_orch.advance(st.run_id, answers={st.pending_question_ids[0]: None})
    assert st.phase == RunPhase.DONE
    kinds = [g.kind for g in st.result.gaps]
    assert "unanswered_question" in kinds
    assert "## Gaps and open questions" in st.result.answer


async def test_single_document_goes_solo(demo_orch):
    st = await demo_orch.run("Summarise the price sheet.", [Document(id="p", title="Price sheet", text="The plan costs $40 per user per month. Annual billing is twelve months.")])
    assert st.phase == RunPhase.DONE and st.plan.mode == "solo"


async def test_contradiction_is_disputed_and_reported():
    docs = [Document(id="a", title="Notes", text="The outage started at 09:14 UTC on 12 March."),
            Document(id="b", title="Status page", text="Errors were seen since 09:41 UTC on 12 March.")]

    def worker(system, user):
        me = json.loads(user[user.find("{", user.find("YOUR JOB CARD")): user.find("}", user.find("YOUR JOB CARD")) + 1])["your_name"]
        doc, quote = ("a", "The outage started at 09:14 UTC") if me == "s1" else ("b", "Errors were seen since 09:41 UTC")
        return {"claims": [{"text": f"Start time: {quote}", "type": "factual", "sources": [{"doc_id": doc, "quote": quote}]}]}

    def consistency(system, user):
        ids = dict((t, i) for i, t in re.findall(r"\[(c\d+)\] \([^)]*\) Start time: .*?(09:\d\d)", user))
        if "09:14" in ids and "09:41" in ids:
            return {"contradictions": [{"claim_a": ids["09:14"], "claim_b": ids["09:41"], "explanation": "different start times"}]}
        return {"contradictions": []}

    llm = ScriptedLLM({
        "commander": lambda s, u: {"mode": "team", "requirements": [{"id": "r1", "text": "start time"}],
                                   "subtasks": [{"id": "s1", "role": "notes", "objective": "o", "doc_ids": ["a"], "requirement_ids": ["r1"]},
                                                {"id": "s2", "role": "status", "objective": "o", "doc_ids": ["b"], "requirement_ids": ["r1"]}]},
        "worker": worker,
        "evidence_reviewer": lambda s, u: {"verdicts": [{"id": i, "supported": True} for i in re.findall(r'id="(c\d+)"', u)]},
        "consistency_reviewer": consistency,
        "scope_reviewer": lambda s, u: {"coverage": [{"requirement_id": "r1", "covered": True}]},
        "assembler": lambda s, u: "Summary.",
    })
    orch = Orchestrator(llm, Settings(), RunStore(":memory:"))
    st = await orch.run("When did the outage start?", docs)
    assert st.phase == RunPhase.DONE
    assert st.round == Settings().budget.max_revision_rounds  # it tried to resolve the conflict before giving up
    assert any(g.kind == "dispute" for g in st.result.gaps)
    assert not any("09:" in c.text for c in st.result.supported_claims)


async def test_budget_exhaustion_stops_cleanly(vendor_docs):
    settings = Settings()
    settings.budget.max_tokens_per_run = 1000
    llm = DemoLLM(tokens_per_call=400)
    orch = Orchestrator(llm, settings, RunStore(":memory:"))
    st = await orch.run(TASK, vendor_docs)
    assert st.phase == RunPhase.DONE
    assert any(g.kind == "budget" for g in st.result.gaps)
    assert all(c.status != ClaimStatus.PENDING for c in st.claims)


async def test_reviewers_off_lets_fabrication_through(vendor_docs):
    settings = Settings()
    settings.features.reviewers = False
    settings.features.ask_caller = False
    orch = Orchestrator(DemoLLM(), settings, RunStore(":memory:"))
    st = await orch.run(TASK, vendor_docs)
    assert st.phase == RunPhase.DONE and "99.99%" in st.result.answer


async def test_state_survives_a_new_orchestrator(vendor_docs, tmp_path):
    db = str(tmp_path / "runs.db")
    st = await Orchestrator(DemoLLM(), Settings(), RunStore(db)).run(TASK, vendor_docs)
    assert st.phase == RunPhase.NEEDS_INPUT
    fresh = Orchestrator(DemoLLM(), Settings(), RunStore(db))  # e.g. a different server instance
    st2 = await fresh.advance(st.run_id, answers={st.pending_question_ids[0]: "$2,000"})
    assert st2.phase == RunPhase.DONE and "$2,000" in st2.result.answer


async def test_uncited_fact_in_the_final_answer_is_removed_and_logged(vendor_docs):
    class SloppyAssembler(DemoLLM):
        def _assembler(self, user):  # adds a fact no claim supports, without a citation
            return super()._assembler(user) + "\n\nBoth vendors guarantee 99.9% uptime."

    orch = Orchestrator(SloppyAssembler(), Settings(), RunStore(":memory:"))
    st = await orch.run("Compare these two vendors.", vendor_docs)
    assert st.phase == RunPhase.DONE
    assert "99.9%" not in st.result.answer
    assert "Here is what the sources establish:" in st.result.answer  # uncited filler without facts stays
    result = orch.store.events(st.run_id, kinds=["result"])[0]
    assert result["removed_sentences"] == ["Both vendors guarantee 99.9% uptime."]


async def test_dead_runs_are_failed_but_live_ones_keep_their_heartbeat(vendor_docs):
    import asyncio
    import time

    settings = Settings()
    settings.runs.heartbeat_s = 0.05
    settings.runs.stale_after_s = 0.3

    class SlowWorkers(DemoLLM):
        async def complete(self, **kw):
            if kw["role"] == "worker":
                await asyncio.sleep(0.5)  # longer than stale_after_s: only the heartbeat keeps the run alive
            return await super().complete(**kw)

    orch = Orchestrator(SlowWorkers(), settings, RunStore(":memory:"))
    running = asyncio.ensure_future(orch.run("Compare these two vendors.", vendor_docs))
    dead = orch.create("A run whose process was killed.")
    orch.store.touch(dead, now=time.time() - 3600)
    await asyncio.sleep(0.4)
    assert orch.reap_stale() == [dead]
    assert orch.state(dead).phase == RunPhase.FAILED and "stopped" in orch.state(dead).error
    assert (await running).phase == RunPhase.DONE
