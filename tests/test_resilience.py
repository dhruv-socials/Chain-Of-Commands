"""Model-settings and failure-handling behaviour added in 0.2.0."""

import json
import re

from chain_of_command.config import Settings
from chain_of_command.llm import ScriptedLLM, completion_kwargs
from chain_of_command.models import ClaimStatus, Document, RunPhase
from chain_of_command.orchestrator import Orchestrator
from chain_of_command.store import RunStore

DOCS = [
    Document(id="a", title="Northwind", text="Northwind Cloud charges $40 per user per month."),
    Document(id="b", title="BluePeak", text="BluePeak Hosting charges $35 per user per month."),
]
QUOTES = {"s1": ("a", "Northwind Cloud charges $40 per user per month"),
          "s2": ("b", "BluePeak Hosting charges $35 per user per month")}


def _me(user: str) -> str:
    card = user[user.find("{", user.find("YOUR JOB CARD")):]
    return json.loads(card[: card.find("}") + 1])["your_name"]


def _worker(system, user):
    doc, quote = QUOTES[_me(user)]
    return {"claims": [{"text": quote + ".", "type": "factual", "sources": [{"doc_id": doc, "quote": quote}]}]}


def _llm(**overrides) -> ScriptedLLM:
    handlers = {
        "commander": lambda s, u: {"mode": "team", "requirements": [{"id": "r1", "text": "a"}, {"id": "r2", "text": "b"}],
                                   "subtasks": [{"id": "s1", "role": "a", "objective": "o", "doc_ids": ["a"], "requirement_ids": ["r1"]},
                                                {"id": "s2", "role": "b", "objective": "o", "doc_ids": ["b"], "requirement_ids": ["r2"]}]},
        "worker": _worker,
        "evidence_reviewer": lambda s, u: {"verdicts": [{"id": i, "supported": True} for i in re.findall(r'id="(c\d+)"', u)]},
        "consistency_reviewer": lambda s, u: {"contradictions": []},
        "scope_reviewer": lambda s, u: {"coverage": [{"requirement_id": r, "covered": True} for r in ("r1", "r2")]},
        "assembler": lambda s, u: "Summary [c1].",
        "answer_reviewer": lambda s, u: {"sentences": []},
    }
    handlers.update(overrides)
    return ScriptedLLM(handlers)


def test_completion_kwargs_send_sampling_only_when_set():
    base = dict(model="m", system="s", user="u", max_retries=2, timeout=10)
    kw = completion_kwargs(temperature=None, max_tokens=None, extra_params=None, **base)
    assert "temperature" not in kw and "max_tokens" not in kw
    kw = completion_kwargs(temperature=0.2, max_tokens=16000, extra_params={"top_k": 5, "model": "ignored"}, **base)
    assert kw["temperature"] == 0.2 and kw["max_tokens"] == 16000 and kw["top_k"] == 5
    assert kw["model"] == "m"  # extra_params can add options but never override the core ones


def test_settings_load_new_model_options(tmp_path):
    p = tmp_path / "c.yaml"
    p.write_text("models:\n  worker: ollama/qwen3:8b\n  temperature: 0.3\n  extra_params: {top_k: 5}\n", encoding="utf-8")
    s = Settings.load(p)
    assert s.models.worker == "ollama/qwen3:8b" and s.models.sampling(0.0) == 0.0
    assert s.models.extra_params == {"top_k": 5} and s.models.max_tokens == 16000
    assert Settings().models.sampling(0.0) is None  # the default never sends sampling parameters


async def test_default_settings_send_no_temperature_anywhere():
    llm = _llm()
    st = await Orchestrator(llm, Settings(), RunStore(":memory:")).run("Compare prices.", DOCS)
    assert st.phase == RunPhase.DONE
    assert llm.temperatures and all(t is None for t in llm.temperatures)


async def test_configured_temperature_is_sent_and_reviewers_use_zero():
    llm = _llm()
    settings = Settings()
    settings.models.temperature = 0.4
    await Orchestrator(llm, settings, RunStore(":memory:")).run("Compare prices.", DOCS)
    sent = {role: t for (role, _), t in zip(llm.calls, llm.temperatures)}
    assert sent["worker"] == 0.4 and sent["evidence_reviewer"] == 0.0


async def test_one_crashing_worker_keeps_its_teammates_work():
    attempts = {"s2": 0}

    def flaky(system, user):
        if _me(user) == "s2":
            attempts["s2"] += 1
            if attempts["s2"] == 1:
                raise RuntimeError("rate limited")
        return _worker(system, user)

    llm = _llm(worker=flaky, scope_reviewer=lambda s, u: {"coverage": [
        {"requirement_id": "r1", "covered": "Northwind" in u}, {"requirement_id": "r2", "covered": "BluePeak" in u}]})
    orch = Orchestrator(llm, Settings(), RunStore(":memory:"))
    st = await orch.run("Compare prices.", DOCS)
    assert st.phase == RunPhase.DONE
    supported = {c.author for c in st.result.supported_claims}
    assert supported == {"s1", "s2"}  # s1's first-round work survived; s2 recovered in the next round
    errors = orch.store.events(st.run_id, kinds=["worker_error"])
    assert errors and "rate limited" in errors[0]["error"]


async def test_every_worker_crashing_fails_the_run_visibly():
    def broken(system, user):
        raise RuntimeError("invalid API key")

    st = await Orchestrator(_llm(worker=broken), Settings(), RunStore(":memory:")).run("Compare prices.", DOCS)
    assert st.phase == RunPhase.FAILED and "invalid API key" in st.error


async def test_unreadable_reviewer_replies_approve_nothing():
    llm = _llm(evidence_reviewer=lambda s, u: "I think these all look fine!",
               consistency_reviewer=lambda s, u: "no json", scope_reviewer=lambda s, u: "no json")
    st = await Orchestrator(llm, Settings(), RunStore(":memory:")).run("Compare prices.", DOCS)
    assert st.phase == RunPhase.DONE
    assert not st.result.supported_claims
    assert all(c.status in (ClaimStatus.UNVERIFIED, ClaimStatus.WITHDRAWN) for c in st.claims)
    kinds = {g.kind for g in st.result.gaps}
    assert {"unverified_claim", "uncovered_requirement"} <= kinds
