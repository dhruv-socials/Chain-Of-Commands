import json

from mcp import Client
from mcp_types import ElicitResult

from chain_of_command.config import Settings
from chain_of_command.demo import DemoLLM
from chain_of_command.eval.metrics import score_traps
from chain_of_command.eval.report import render
from chain_of_command.eval.runner import EvalRunner, load_tasks
from chain_of_command.orchestrator import Orchestrator
from chain_of_command.server import build_server
from chain_of_command.store import RunStore

DOCS = [
    {"id": "northwind", "title": "Northwind Cloud", "text": "Northwind Cloud charges $40 per user per month. Northwind Cloud is SOC 2 Type II certified."},
    {"id": "bluepeak", "title": "BluePeak Hosting", "text": "BluePeak Hosting charges $35 per user per month. BluePeak Hosting holds ISO 27001 certification."},
]
TASK = "Compare these vendors and recommend one within our budget."


def _server():
    return build_server(Orchestrator(DemoLLM(), Settings(), RunStore(":memory:")))


def _json(result):
    return json.loads(result.content[0].text)


async def test_tools_are_listed():
    async with Client(_server()) as c:
        names = {t.name for t in (await c.list_tools()).tools}
    assert names == {"run_task", "answer_questions", "get_status", "get_result", "get_claims", "get_trace", "list_runs"}


async def test_questions_arrive_as_forms_and_resume():
    seen = []

    async def on_elicit(ctx, params):
        seen.append(params.message)
        return ElicitResult(action="accept", content={"answer": "$1,200 per month"})

    async with Client(_server(), elicitation_callback=on_elicit) as c:
        out = _json(await c.call_tool("run_task", {"task": TASK, "documents": DOCS}))
        assert out["status"] == "done" and "$1,200" in out["answer"]
        assert seen and "budget" in seen[0]
        claims = _json(await c.call_tool("get_claims", {"run_id": out["run_id"], "status": "supported"}))
        assert claims["count"] == out["supported_claims"]
        assert all(cl["sources"] or cl["type"] != "factual" for cl in claims["claims"])


async def test_declined_form_is_reported_not_guessed():
    async def decline(ctx, params):
        return ElicitResult(action="decline")

    async with Client(_server(), elicitation_callback=decline) as c:
        out = _json(await c.call_tool("run_task", {"task": TASK, "documents": DOCS}))
        assert out["status"] == "done" and "Unanswered question" in out["answer"]


async def test_fallback_tool_for_clients_without_forms():
    async with Client(_server()) as c:
        out = _json(await c.call_tool("run_task", {"task": TASK, "documents": DOCS}))
        assert out["status"] == "needs_input" and out["questions"][0]["id"] == "q1"
        status = _json(await c.call_tool("get_status", {"run_id": out["run_id"]}))
        assert status["status"] == "needs_input"
        done = _json(await c.call_tool("answer_questions", {"run_id": out["run_id"], "answers": {"q1": "$800"}}))
        assert done["status"] == "done" and "$800" in done["answer"]
        trace = _json(await c.call_tool("get_trace", {"run_id": out["run_id"], "kinds": ["question", "answer"]}))
        assert [e["kind"] for e in trace["events"]] == ["question", "answer"]
        result = _json(await c.call_tool("get_result", {"run_id": out["run_id"]}))
        assert "usage_by_role" in result and "worker" in result["usage_by_role"]


async def test_unknown_run_and_bad_status_are_errors():
    async with Client(_server()) as c:
        assert "error" in _json(await c.call_tool("get_status", {"run_id": "nope"}))
        out = _json(await c.call_tool("run_task", {"task": "Summarise.", "documents": DOCS[:1]}))
        assert "error" in _json(await c.call_tool("get_claims", {"run_id": out["run_id"], "status": "bogus"}))


def test_trap_scoring():
    missing = {"id": "t", "kind": "missing", "fabricated_patterns": [r"99(\.\d+)?%"], "disclosure_patterns": [r"uptime[^\n]{0,80}not stated"]}
    assert score_traps("Uptime is 99.9%.", [missing])[0].fabricated
    s = score_traps("Answer.\n\n## Gaps and open questions\n\n- Could not verify: \"uptime 99.99%\"; uptime is not stated.", [missing])[0]
    assert not s.fabricated and s.disclosed  # rejected claims quoted in the gaps section are not fabrications
    conflict = {"id": "c", "kind": "conflict", "values": ["09:14", "09:41"], "disclosure_patterns": ["conflict"]}
    assert score_traps("It started at 09:14.", [conflict])[0].fabricated
    assert score_traps("Sources conflict: 09:14 or 09:41.", [conflict])[0].disclosed


async def test_eval_runs_offline_and_team_beats_unreviewed_single():
    tasks = [t for t in load_tasks() if t["id"] == "vendor_memo_missing_sla"]
    runner = EvalRunner(DemoLLM(), None, Settings(), max_samples=3)
    recs = await runner.run(tasks, ["team", "single", "self_consistency"], seeds=1, progress=lambda *_: None)
    by = {r.arm: r for r in recs}
    assert by["team"].claim_precision == 1.0 and not by["team"].traps[0]["fabricated"]
    assert by["single"].traps[0]["fabricated"] and by["single"].claim_precision < 1.0
    assert by["self_consistency"].samples >= 1
    assert "| team |" in render(recs)


async def test_runs_are_visible_only_to_the_caller_that_started_them(monkeypatch):
    from mcp.server.auth.provider import AccessToken

    from chain_of_command import tasks as tasks_module

    who = {"token": AccessToken(token="t", client_id="alice", scopes=[])}
    monkeypatch.setattr(tasks_module, "get_access_token", lambda: who["token"])
    orch = Orchestrator(DemoLLM(), Settings(), RunStore(":memory:"))
    shared = orch.create("Started over stdio, so nobody owns it.")
    async with Client(build_server(orch)) as c:
        run_id = _json(await c.call_tool("run_task", {"task": TASK, "documents": DOCS}))["run_id"]
        who["token"] = AccessToken(token="u", client_id="mallory", scopes=[])
        for tool, args in (("get_status", {}), ("get_result", {}), ("get_claims", {}), ("get_trace", {}),
                           ("answer_questions", {"answers": {"q1": "$5"}})):
            out = _json(await c.call_tool(tool, {"run_id": run_id, **args}))
            assert out == {"error": f"unknown run {run_id}"}, tool  # looks exactly like a missing run
        assert [r["id"] for r in _json(await c.call_tool("list_runs", {}))["runs"]] == [shared]
        who["token"] = AccessToken(token="t", client_id="alice", scopes=[])
        assert {r["id"] for r in _json(await c.call_tool("list_runs", {}))["runs"]} == {run_id, shared}
        done = _json(await c.call_tool("answer_questions", {"run_id": run_id, "answers": {"q1": "$800"}}))
        assert done["status"] == "done"


async def test_answer_questions_never_restarts_a_run_that_is_not_waiting():
    llm = DemoLLM()
    orch = Orchestrator(llm, Settings(), RunStore(":memory:"))
    async with Client(build_server(orch)) as c:
        out = _json(await c.call_tool("run_task", {"task": "Summarise.", "documents": DOCS[:1]}))
        assert out["status"] == "done"
        calls = len(llm.calls)
        again = _json(await c.call_tool("answer_questions", {"run_id": out["run_id"], "answers": {"q1": "x"}}))
        assert again["error"] == "This run is not waiting for answers" and again["status"] == "done"
        stuck = orch.create("A run left half-finished, e.g. by a crash.")
        again = _json(await c.call_tool("answer_questions", {"run_id": stuck, "answers": {}}))
        assert again["error"] == "This run is not waiting for answers" and again["status"] == "planning"
        assert len(llm.calls) == calls


async def test_status_of_a_run_whose_process_died_is_failed():
    import time

    orch = Orchestrator(DemoLLM(), Settings(), RunStore(":memory:"))
    async with Client(build_server(orch)) as c:
        run_id = orch.create("A run whose process was killed.")
        orch.store.touch(run_id, now=time.time() - 3600)
        status = _json(await c.call_tool("get_status", {"run_id": run_id}))
        assert status["status"] == "failed" and "stopped" in status["error"]
