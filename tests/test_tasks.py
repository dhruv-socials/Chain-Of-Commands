"""MCP tasks extension: run_task as a task, polled with tasks/get, answered with tasks/update, stopped with tasks/cancel."""

import json
import re

import anyio
import pytest
from mcp import Client
from mcp.server.auth.provider import AccessToken
from mcp.shared.exceptions import MCPError

from chain_of_command import tasks as tasks_module
from chain_of_command.config import Settings
from chain_of_command.demo import DemoLLM
from chain_of_command.llm import ScriptedLLM
from chain_of_command.models import RunPhase
from chain_of_command.orchestrator import Orchestrator
from chain_of_command.server import build_server
from chain_of_command.store import RunStore
from chain_of_command.tasks import INTERRUPTED, TASKS_EXTENSION, TasksClient, cancel_task, get_task, update_task

DOCS = [
    {"id": "northwind", "title": "Northwind Cloud", "text": "Northwind Cloud charges $40 per user per month. Northwind Cloud is SOC 2 Type II certified."},
    {"id": "bluepeak", "title": "BluePeak Hosting", "text": "BluePeak Hosting charges $35 per user per month. BluePeak Hosting holds ISO 27001 certification."},
]
TASK = "Compare these vendors and recommend one within our budget."
ISO = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z$")


def _orch(llm=None, store=None, settings=None) -> Orchestrator:
    return Orchestrator(llm or DemoLLM(), settings or Settings(), store or RunStore(":memory:"))


def _tasks_client(**kw) -> Client:
    return TasksClient(poll_interval_s=0.01, **kw)


async def _start(c: Client, args=None):
    """Call run_task and return the raw task handle instead of resolving it."""
    return await c.session.call_tool("run_task", args or {"task": TASK, "documents": DOCS}, allow_claimed=True)


async def _wait(c: Client, task_id: str, until: set[str], tries: int = 500) -> dict:
    for _ in range(tries):
        task = await get_task(c.session, task_id)
        if task["status"] in until:
            return task
        await anyio.sleep(0.01)
    raise AssertionError(f"task stayed {task['status']}")


def _payload(task: dict) -> dict:
    return json.loads(task["result"]["content"][0]["text"])


def _blocked_llm(gate: anyio.Event, calls: list) -> ScriptedLLM:
    """A team whose workers wait for `gate`, so a run stays in progress as long as a test needs."""
    async def worker(system, user):
        calls.append("worker")
        await gate.wait()
        return {"claims": []}

    return ScriptedLLM({
        "commander": lambda s, u: {"mode": "solo", "requirements": [{"id": "r1", "text": "x"}], "subtasks": []},
        "worker": worker,
        "evidence_reviewer": lambda s, u: {"verdicts": []},
        "consistency_reviewer": lambda s, u: {"contradictions": []},
        "scope_reviewer": lambda s, u: {"coverage": [{"requirement_id": "r1", "covered": True}]},
        "assembler": lambda s, u: "Summary.",
    })


async def test_extension_is_advertised_and_only_declaring_clients_get_tasks():
    server = build_server(_orch())
    async with Client(server) as c:  # no tasks extension declared: synchronous, as before
        assert TASKS_EXTENSION in (c.server_capabilities.extensions or {})
        out = json.loads((await c.call_tool("run_task", {"task": "Summarise.", "documents": DOCS[:1]})).content[0].text)
        assert out["status"] == "done"
        with pytest.raises(MCPError) as err:
            await get_task(c.session, "task_whatever")
        assert err.value.code == -32021  # tasks/* need the extension declared on the request
        assert err.value.data["requiredCapabilities"]["extensions"] == {TASKS_EXTENSION: {}}


async def test_task_lifecycle_with_a_question():
    orch = _orch()
    async with Client(build_server(orch), extensions=[_tasks_client()]) as c:
        created = await _start(c)
        assert created.result_type == "task" and created.status == "working"
        assert created.task_id.startswith("task_") and len(created.task_id) >= 30
        assert ISO.match(created.created_at) and created.ttl_ms == 86_400_000 and created.poll_interval_ms == 2000

        task = await _wait(c, created.task_id, {"input_required"})
        assert task["resultType"] == "complete" and "Waiting for 1 answer" in task["statusMessage"]
        (key, request), = task["inputRequests"].items()
        assert key == "q1" and request["method"] == "elicitation/create" and request["params"]["mode"] == "form"
        assert "budget" in request["params"]["message"]
        assert (await get_task(c.session, created.task_id))["inputRequests"] == task["inputRequests"]  # stable on re-poll

        await update_task(c.session, created.task_id, {"q99": {"action": "accept", "content": {"answer": "ignored"}}})
        assert (await get_task(c.session, created.task_id))["status"] == "input_required"  # unknown keys are ignored
        await update_task(c.session, created.task_id, {"q1": {"action": "accept", "content": {"answer": "$1,200 per month"}}})
        task = await _wait(c, created.task_id, {"completed"})
        out = _payload(task)
        assert out["status"] == "done" and "$1,200" in out["answer"] and task["statusMessage"] == "Finished"
        assert task["result"]["isError"] is False
        status = json.loads((await c.call_tool("get_status", {"run_id": out["run_id"]})).content[0].text)
        assert status["status"] == "done"

    async with Client(build_server(_orch())) as c:  # the same run without tasks returns the same shape
        sync = json.loads((await c.call_tool("run_task", {"task": TASK, "documents": DOCS})).content[0].text)
        assert sync["status"] == "needs_input"
    assert set(out) == set(_payload(task))


async def test_task_result_matches_the_synchronous_result_exactly():
    one_doc = {"task": "Summarise the vendor.", "documents": DOCS[:1]}
    async with Client(build_server(_orch())) as c:
        sync = (await c.call_tool("run_task", one_doc)).content[0].text
    async with Client(build_server(_orch()), extensions=[_tasks_client()]) as c:
        created = await _start(c, one_doc)
        task = await _wait(c, created.task_id, {"completed"})
    strip = lambda text: re.sub(r"run_[0-9a-f]{12}", "RUN", text)  # noqa: E731
    assert strip(task["result"]["content"][0]["text"]) == strip(sync)


async def test_transparent_client_answers_and_declines():
    async def budget(key, request):
        return {"action": "accept", "content": {"answer": "$900"}}

    server = build_server(_orch())
    async with Client(server, extensions=[_tasks_client(on_input=budget)]) as c:
        out = json.loads((await c.call_tool("run_task", {"task": TASK, "documents": DOCS})).content[0].text)
        assert out["status"] == "done" and "$900" in out["answer"]
    async with Client(server, extensions=[_tasks_client()]) as c:  # no handler: questions are declined
        out = json.loads((await c.call_tool("run_task", {"task": TASK, "documents": DOCS})).content[0].text)
        assert out["status"] == "done" and "Unanswered question" in out["answer"]


async def test_partial_answers_keep_the_task_waiting():
    orch = _orch()
    async with Client(build_server(orch), extensions=[_tasks_client()]) as c:
        created = await _start(c)
        task = await _wait(c, created.task_id, {"input_required"})
        run_id = _run_id(orch, created.task_id)
        st = orch.state(run_id)
        st.pending_question_ids = ["q1", "q2"]  # pretend the team asked two questions at once
        st.questions.append(st.questions[0].model_copy(update={"id": "q2", "text": "Which region?"}))
        orch._save(st)
        await update_task(c.session, created.task_id, {"q1": {"action": "accept", "content": {"answer": "$700"}}})
        task = await get_task(c.session, created.task_id)
        assert task["status"] == "input_required" and list(task["inputRequests"]) == ["q2"]
        await update_task(c.session, created.task_id, {"q2": {"action": "decline"}})
        task = await _wait(c, created.task_id, {"completed"})
        assert "$700" in _payload(task)["answer"]


async def test_answers_through_the_fallback_tool_also_move_the_task_on():
    orch = _orch()
    async with Client(build_server(orch), extensions=[_tasks_client()]) as c:
        created = await _start(c)
        await _wait(c, created.task_id, {"input_required"})
        await c.call_tool("answer_questions", {"run_id": _run_id(orch, created.task_id), "answers": {"q1": "$650"}})
        task = await _wait(c, created.task_id, {"completed"})
        assert "$650" in _payload(task)["answer"]


async def test_cancel_stops_a_running_task():
    gate, calls = anyio.Event(), []
    llm = _blocked_llm(gate, calls)
    orch = _orch(llm)
    async with Client(build_server(orch), extensions=[_tasks_client()]) as c:
        created = await _start(c, {"task": "Do it.", "documents": DOCS[:1]})
        for _ in range(200):  # wait until the worker is running
            if calls:
                break
            await anyio.sleep(0.01)
        task = await get_task(c.session, created.task_id)
        assert task["status"] == "working" and "worker(s) running" in task["statusMessage"]

        await cancel_task(c.session, created.task_id)
        task = await _wait(c, created.task_id, {"cancelled"})
        run_id = _run_id(orch, created.task_id)
        gate.set()  # had the run not been stopped, it would now finish
        await anyio.sleep(0.05)
        assert orch.state(run_id).phase == RunPhase.CANCELLED
        assert [role for role, _ in llm.calls] == ["commander", "worker"]  # nothing ran after the cancel
        assert (await get_task(c.session, created.task_id))["status"] == "cancelled"
        status = json.loads((await c.call_tool("get_status", {"run_id": run_id})).content[0].text)
        assert status["status"] == "cancelled"
        await cancel_task(c.session, created.task_id)  # cancelling twice is harmless


async def test_cancel_while_waiting_for_input_and_late_answers_are_ignored():
    orch = _orch()
    async with Client(build_server(orch), extensions=[_tasks_client()]) as c:
        created = await _start(c)
        await _wait(c, created.task_id, {"input_required"})
        await cancel_task(c.session, created.task_id)
        assert (await get_task(c.session, created.task_id))["status"] == "cancelled"
        await update_task(c.session, created.task_id, {"q1": {"action": "accept", "content": {"answer": "$5"}}})
        await anyio.sleep(0.05)
        assert (await get_task(c.session, created.task_id))["status"] == "cancelled"


def test_a_cancelled_run_cannot_be_revived_by_a_late_save():
    orch = _orch()
    run_id = orch.create("t", [])
    stale = orch.state(run_id)
    assert orch.cancel(run_id)
    stale.phase = RunPhase.WORKING  # e.g. a round still in flight on another server instance
    orch._save(stale)
    assert orch.state(run_id).phase == RunPhase.CANCELLED
    assert not orch.cancel(run_id) and not orch.interrupt(run_id, "x")


async def test_unknown_expired_and_malformed_requests_are_invalid_params():
    settings = Settings()
    settings.tasks.ttl_ms = 400  # long enough to reach input_required on a busy machine
    orch = _orch(settings=settings)
    async with Client(build_server(orch), extensions=[_tasks_client()]) as c:
        for call in (lambda: get_task(c.session, "task_nope"), lambda: cancel_task(c.session, "task_nope"),
                     lambda: update_task(c.session, "task_nope", {})):
            with pytest.raises(MCPError) as err:
                await call()
            assert err.value.code == -32602 and "not found" in err.value.message

        created = await _start(c)
        await _wait(c, created.task_id, {"input_required"})
        with pytest.raises(MCPError) as err:
            await update_task(c.session, created.task_id, {"q1": "not an elicitation result"})
        assert err.value.code == -32602
        await anyio.sleep(0.5)
        with pytest.raises(MCPError) as err:
            await get_task(c.session, created.task_id)
        assert err.value.code == -32602 and "expired" in err.value.message
        assert orch.store.get_task(created.task_id) is None
        assert orch.state(_run_id_from_events(orch, created.task_id)).phase == RunPhase.CANCELLED

        other = await _start(c)  # creating a task also clears handles that expired unseen
        await anyio.sleep(0.5)
        await _start(c)
        assert orch.store.get_task(other.task_id) is None


async def test_server_shutdown_marks_a_running_task_failed():
    gate, calls = anyio.Event(), []
    orch = _orch(_blocked_llm(gate, calls))
    server = build_server(orch)
    async with Client(server, extensions=[_tasks_client()]) as c:
        created = await _start(c, {"task": "Do it.", "documents": DOCS[:1]})
        for _ in range(200):
            if calls:
                break
            await anyio.sleep(0.01)
    # leaving the client ended the server lifespan, which stopped the background run
    async with Client(server, extensions=[_tasks_client()]) as c:
        task = await get_task(c.session, created.task_id)
    assert task["status"] == "failed" and task["error"] == {"code": -32603, "message": INTERRUPTED}
    st = orch.state(_run_id(orch, created.task_id))
    assert st.phase == RunPhase.FAILED and st.error == INTERRUPTED


async def test_a_task_waiting_for_answers_survives_a_restart(tmp_path):
    db = str(tmp_path / "runs.db")
    async with Client(build_server(_orch(store=RunStore(db))), extensions=[_tasks_client()]) as c:
        created = await _start(c)
        await _wait(c, created.task_id, {"input_required"})
    # a new process: fresh orchestrator and server on the same database
    async with Client(build_server(_orch(store=RunStore(db))), extensions=[_tasks_client()]) as c:
        assert (await get_task(c.session, created.task_id))["status"] == "input_required"
        await update_task(c.session, created.task_id, {"q1": {"action": "accept", "content": {"answer": "$2,000"}}})
        task = await _wait(c, created.task_id, {"completed"})
    assert "$2,000" in _payload(task)["answer"]


async def test_tasks_are_bound_to_the_caller_that_created_them(monkeypatch):
    who = {"token": AccessToken(token="t", client_id="alice", scopes=[])}
    monkeypatch.setattr(tasks_module, "get_access_token", lambda: who["token"])
    async with Client(build_server(_orch()), extensions=[_tasks_client()]) as c:
        created = await _start(c)
        assert (await get_task(c.session, created.task_id))["taskId"] == created.task_id
        who["token"] = AccessToken(token="u", client_id="mallory", scopes=[])
        for call in (lambda: get_task(c.session, created.task_id), lambda: cancel_task(c.session, created.task_id)):
            with pytest.raises(MCPError) as err:
                await call()
            assert err.value.code == -32602  # indistinguishable from a task that does not exist


async def test_a_failed_run_is_a_completed_task_with_the_failure_in_its_result():
    def broken(system, user):
        raise RuntimeError("invalid API key")

    llm = ScriptedLLM({"commander": lambda s, u: {"mode": "solo", "requirements": [], "subtasks": []}, "worker": broken})
    async with Client(build_server(_orch(llm)), extensions=[_tasks_client()]) as c:
        created = await _start(c, {"task": "Do it.", "documents": DOCS[:1]})
        task = await _wait(c, created.task_id, {"completed", "failed"})
    # "failed" is reserved for JSON-RPC errors; a run that failed is still a normal tool result
    assert task["status"] == "completed" and "invalid API key" in task["statusMessage"]
    out = _payload(task)
    assert out["status"] == "failed" and "invalid API key" in out["error"]


async def test_invalid_arguments_are_reported_synchronously():
    async with Client(build_server(_orch()), extensions=[_tasks_client()]) as c:
        result = await c.session.call_tool("run_task", {"documents": DOCS}, allow_claimed=True)
    assert result.result_type == "complete" and result.is_error


async def test_tasks_can_be_switched_off():
    settings = Settings()
    settings.tasks.enabled = False
    async with Client(build_server(_orch(settings=settings)), extensions=[_tasks_client()]) as c:
        assert TASKS_EXTENSION not in (c.server_capabilities.extensions or {})
        result = await c.session.call_tool("run_task", {"task": "Summarise.", "documents": DOCS[:1]}, allow_claimed=True)
    assert result.result_type == "complete" and json.loads(result.content[0].text)["status"] == "done"


def _run_id(orch: Orchestrator, task_id: str) -> str:
    return orch.store.get_task(task_id)["run_id"]


def _run_id_from_events(orch: Orchestrator, task_id: str) -> str:
    """For a task whose handle is gone: find its run through the audit trail."""
    for run in orch.store.list_runs(200):
        if any(e.get("task_id") == task_id for e in orch.store.events(run["id"], kinds=["task_created"])):
            return run["id"]
    raise AssertionError("no run for task")


async def test_a_task_whose_process_died_becomes_failed(tmp_path):
    import time

    store = RunStore(str(tmp_path / "runs.db"))
    orch = _orch(store=store)

    def dead_task(task_id: str) -> None:  # a run another process was executing when it was killed
        run_id = orch.create("A run whose process was killed.")
        store.create_task(task_id, run_id, owner=None, ttl_ms=None)
        store.touch(run_id, now=time.time() - 3600)

    dead_task("task_before_start")  # found by the sweep when the server starts
    async with Client(build_server(orch), extensions=[_tasks_client()]) as c:
        dead_task("task_while_running")  # found when someone asks for it
        for task_id in ("task_before_start", "task_while_running"):
            task = await get_task(c.session, task_id)
            assert task["status"] == "failed" and task["error"]["message"] == INTERRUPTED, task_id
