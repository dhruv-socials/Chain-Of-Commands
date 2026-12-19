"""MCP tasks extension (`io.modelcontextprotocol/tasks`, for spec revision 2026-07-28).

A client that declares the extension on its `tools/call` request gets `run_task` back at once as a task
handle (`resultType: "task"`) instead of waiting for the whole run inside one call. The run continues in
the background. The client polls `tasks/get`, answers the team's questions with `tasks/update`, and may
stop the run with `tasks/cancel`. Clients that do not declare the extension keep the synchronous
behaviour, unchanged.

A task's status is derived from the durable run state on every `tasks/get`, so it reads the same on every
server instance that shares the database, and a task waiting for answers survives a server restart.
A task that was mid-run when the server stopped reports `failed` with a JSON-RPC internal error.

The module also has a small client side (`TasksClient`, `get_task`, `update_task`, `cancel_task`) for
Python clients built on the same SDK, and for the tests.
"""

from __future__ import annotations

import json
import secrets
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, ClassVar, Literal

import anyio
import pydantic_core
from anyio.abc import TaskGroup
from mcp.client.extension import ClaimContext, ClientExtension, ResultClaim
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.provider import principal_components
from mcp.server.context import ServerRequestContext
from mcp.server.extension import Extension, MethodBinding
from mcp.server.mcpserver.server import require_client_extension
from mcp.shared.exceptions import MCPError
from mcp_types import (
    INTERNAL_ERROR,
    INVALID_PARAMS,
    CallToolRequestParams,
    CallToolResult,
    ElicitRequest,
    ElicitResult,
    Request,
    RequestParams,
    Result,
    TextContent,
)
from mcp_types.version import MODERN_PROTOCOL_VERSIONS

try:  # how MCPServer turns a tool's return value into content blocks (private, so guarded)
    from mcp.server.mcpserver.utilities.func_metadata import _convert_to_content as _sdk_convert_to_content
except ImportError:  # pragma: no cover - depends on the SDK version
    _sdk_convert_to_content = None
from pydantic import Field, TypeAdapter, ValidationError

from .config import TasksConfig
from .models import RunPhase
from .orchestrator import STOPPED, Orchestrator, RunState

if TYPE_CHECKING:
    from mcp.client.session import ClientSession

TASKS_EXTENSION = "io.modelcontextprotocol/tasks"
LIFESPAN_KEY = "chain_of_command.tasks"  # where the server lifespan puts the background task group

INTERRUPTED = "The server stopped before this task finished. Start it again with run_task."

StartFn = Callable[[dict[str, Any]], str | None]  # tool arguments -> new run id, or None if they are invalid
SummarizeFn = Callable[[RunState], dict[str, Any]]  # run state -> what the tool returns
InputRequestsFn = Callable[[RunState, list[str]], Mapping[str, ElicitRequest]]  # questions -> forms


class TaskIdParams(RequestParams):
    task_id: str


class UpdateTaskParams(TaskIdParams):
    input_responses: dict[str, Any] = Field(default_factory=dict)


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def principal() -> str | None:
    """Who is asking, when the transport authenticates callers (None on stdio and unauthenticated HTTP)."""
    token = get_access_token()
    return json.dumps(principal_components(token)) if token is not None else None


def _not_found(why: str = "Task not found") -> MCPError:
    return MCPError(code=INVALID_PARAMS, message=f"Failed to retrieve task: {why}")


class RunTasks(Extension):
    """Serves `run_task` as an MCP task and implements tasks/get, tasks/update and tasks/cancel."""

    identifier = TASKS_EXTENSION

    def __init__(self, orch: Orchestrator, config: TasksConfig, *, tool: str, start: StartFn,
                 summarize: SummarizeFn, input_requests: InputRequestsFn):
        self.orch = orch
        self.store = orch.store
        self.config = config
        self.tool = tool
        self._start = start
        self._summarize = summarize
        self._input_requests = input_requests
        self._jobs: dict[str, anyio.CancelScope] = {}  # task id -> the run executing in this process
        self._locks: dict[str, anyio.Lock] = {}

    # ------------------------------------------------------------------ wiring

    def methods(self) -> list[MethodBinding]:
        versions = frozenset(MODERN_PROTOCOL_VERSIONS)
        return [
            MethodBinding("tasks/get", TaskIdParams, self._get, protocol_versions=versions),
            MethodBinding("tasks/update", UpdateTaskParams, self._update, protocol_versions=versions),
            MethodBinding("tasks/cancel", TaskIdParams, self._cancel, protocol_versions=versions),
        ]

    @asynccontextmanager
    async def running(self) -> AsyncIterator[TaskGroup]:
        """Owns the background runs for one server lifespan. Leaving it (server shutdown) cancels them;
        each records itself as interrupted."""
        async with anyio.create_task_group() as tg:
            try:
                yield tg
            finally:
                tg.cancel_scope.cancel()

    @staticmethod
    def _task_group(ctx: ServerRequestContext[Any, Any]) -> TaskGroup | None:
        state = ctx.lifespan_context
        return state.get(LIFESPAN_KEY) if isinstance(state, Mapping) else None

    # ------------------------------------------------------------------ task creation

    def _offered(self, ctx: ServerRequestContext[Any, Any], params: CallToolRequestParams) -> bool:
        """Tasks are offered only to a request that declared the extension itself (the spec forbids a task
        result otherwise), on the 2026-07-28 wire, and never to a retry of a synchronous call."""
        caps = ctx.session.client_capabilities
        declared = bool(caps and caps.extensions and TASKS_EXTENSION in caps.extensions)
        return (self.config.enabled and declared and ctx.protocol_version in MODERN_PROTOCOL_VERSIONS
                and params.request_state is None and not params.input_responses
                and self._task_group(ctx) is not None)

    async def intercept_tool_call(self, params: CallToolRequestParams, ctx: ServerRequestContext[Any, Any], call_next):
        if params.name != self.tool or not self._offered(ctx, params):
            return await call_next(ctx)
        run_id = self._start(dict(params.arguments or {}))
        if run_id is None:  # invalid arguments: the normal path reports the error exactly as before
            return await call_next(ctx)
        now = time.time()
        for expired_id, expired_run in self.store.expired_tasks(now):
            self._expire(expired_id, expired_run)
        task_id = "task_" + secrets.token_urlsafe(24)  # 192 random bits: the id is a bearer handle
        self.store.create_task(task_id, run_id, owner=principal(), ttl_ms=self.config.ttl_ms,
                               status_message="Queued", now=now)
        self.store.log(run_id, "task_created", task_id=task_id)
        self._spawn(ctx, task_id, run_id)
        row = self.store.get_task(task_id)  # durably created before the handle is returned
        assert row is not None
        return {"resultType": "task", **self._fields(row, "working", "Queued")}

    # ------------------------------------------------------------------ background execution

    def _spawn(self, ctx: ServerRequestContext[Any, Any], task_id: str, run_id: str,
               answers: dict[str, str | None] | None = None) -> None:
        tg = self._task_group(ctx)
        if tg is None:
            raise MCPError(code=INTERNAL_ERROR, message="This server instance cannot run tasks in the background")
        tg.start_soon(self._job, task_id, run_id, answers)

    async def _job(self, task_id: str, run_id: str, answers: dict[str, str | None] | None) -> None:
        scope = anyio.CancelScope()
        self._jobs[task_id] = scope
        try:
            with scope:  # cancelled by tasks/cancel (the run is already marked cancelled then)
                await self.orch.advance(run_id, answers=answers, progress=self._progress(task_id))
        except anyio.get_cancelled_exc_class():  # not our scope: the server is shutting down
            self._fail(task_id, run_id, INTERRUPTED)
            raise
        except Exception as e:  # advance() turns run errors into a failed run; this is an unexpected bug
            self._fail(task_id, run_id, f"Internal error while running the task: {type(e).__name__}: {e}")
        finally:
            if self._jobs.get(task_id) is scope:
                del self._jobs[task_id]

    def _progress(self, task_id: str):
        async def report(phase: str, frac: float, msg: str) -> None:
            self.store.update_task(task_id, status_message=f"{msg} ({frac:.0%})")
        return report

    def _fail(self, task_id: str, run_id: str, message: str) -> None:
        self.orch.interrupt(run_id, message)
        self.store.update_task(task_id, error={"code": INTERNAL_ERROR, "message": message}, status_message=message)

    def _stop(self, task_id: str, run_id: str) -> None:
        self.orch.cancel(run_id)  # no-op when the run already finished
        if (scope := self._jobs.get(task_id)) is not None:
            scope.cancel()

    # ------------------------------------------------------------------ tasks/get, tasks/update, tasks/cancel

    def _load(self, ctx: ServerRequestContext[Any, Any], task_id: str) -> dict[str, Any]:
        require_client_extension(ctx, TASKS_EXTENSION)  # -32021 for clients that did not declare it
        row = self.store.get_task(task_id)
        if row is None or (row["owner"] is not None and row["owner"] != principal()):
            raise _not_found()  # someone else's task looks exactly like a missing one
        if row["ttl_ms"] is not None and time.time() > row["created"] + row["ttl_ms"] / 1000:
            self._expire(task_id, row["run_id"])
            raise _not_found("Task has expired")
        return row

    def _expire(self, task_id: str, run_id: str) -> None:
        """Past its TTL a task handle is deleted, and its run is stopped: nobody can collect the result any more."""
        self._stop(task_id, run_id)
        self.store.delete_task(task_id)
        self._locks.pop(task_id, None)
        self.store.log(run_id, "task_expired", task_id=task_id)

    async def _get(self, ctx: ServerRequestContext[Any, Any], params: TaskIdParams) -> dict[str, Any]:
        return {"resultType": "complete", **self._detailed(self._load(ctx, params.task_id))}

    async def _update(self, ctx: ServerRequestContext[Any, Any], params: UpdateTaskParams) -> dict[str, Any]:
        self._load(ctx, params.task_id)
        lock = self._locks.setdefault(params.task_id, anyio.Lock())
        async with lock:
            row = self.store.get_task(params.task_id)
            st = self.orch.state(row["run_id"]) if row else None
            if row is None or row["error"] or st is None or st.phase != RunPhase.NEEDS_INPUT:
                return {}  # nothing is waiting for input: ignore, as the spec asks
            answers: dict[str, str | None] = row["answers"]
            outstanding = [q for q in st.pending_question_ids if q not in answers]
            fresh = {k: _answer(k, v) for k, v in params.input_responses.items() if k in outstanding}
            if not fresh:
                return {}  # unknown, already answered or superseded keys are ignored
            answers = {**answers, **fresh}
            self.store.update_task(params.task_id, answers=answers)
            if all(q in answers for q in st.pending_question_ids):  # a partial set keeps waiting
                self.store.update_task(params.task_id, status_message="Answers received; resuming")
                self._spawn(ctx, params.task_id, st.run_id, {q: answers[q] for q in st.pending_question_ids})
        return {}

    async def _cancel(self, ctx: ServerRequestContext[Any, Any], params: TaskIdParams) -> dict[str, Any]:
        row = self._load(ctx, params.task_id)
        if not row["error"]:
            self._stop(params.task_id, row["run_id"])
        self._locks.pop(params.task_id, None)
        return {}

    # ------------------------------------------------------------------ task views

    def _fields(self, row: dict[str, Any], status: str, message: str | None) -> dict[str, Any]:
        out: dict[str, Any] = {
            "taskId": row["id"],
            "status": status,
            "createdAt": _iso(row["created"]),
            "lastUpdatedAt": _iso(max(row["updated"], row["run_updated"] or 0)),
            "ttlMs": row["ttl_ms"],
            "pollIntervalMs": self.config.poll_interval_ms,
        }
        if message:
            out["statusMessage"] = message
        return out

    def _detailed(self, row: dict[str, Any]) -> dict[str, Any]:
        """The task as tasks/get must show it, derived from the run's durable state."""
        if row["error"]:
            return {**self._fields(row, "failed", row["error"].get("message")), "error": row["error"]}
        st = self.orch.state(row["run_id"])
        if st is not None and row["id"] not in self._jobs:
            st = self.orch.reap_if_stale(st)
        if st is not None and st.phase == RunPhase.FAILED and st.error == STOPPED:
            # the process running it died (found now, or by the startup sweep): a task failure, as on shutdown
            error = {"code": INTERNAL_ERROR, "message": INTERRUPTED}
            self.store.update_task(row["id"], error=error, status_message=INTERRUPTED)
            row = self.store.get_task(row["id"]) or {**row, "error": error}
            return {**self._fields(row, "failed", INTERRUPTED), "error": error}
        if st is None:
            error = {"code": INTERNAL_ERROR, "message": "The task's run no longer exists"}
            return {**self._fields(row, "failed", error["message"]), "error": error}
        if st.phase == RunPhase.CANCELLED:
            return self._fields(row, "cancelled", "Cancelled")
        if st.phase in (RunPhase.DONE, RunPhase.FAILED):  # a failed run is still a tool result, as without tasks
            message = "Finished" if st.phase == RunPhase.DONE else f"The run failed: {st.error}"
            return {**self._fields(row, "completed", message), "result": self._call_result(st)}
        if st.phase == RunPhase.NEEDS_INPUT:
            outstanding = [q for q in st.pending_question_ids if q not in row["answers"]]
            if outstanding:
                forms = self._input_requests(st, outstanding)
                return {**self._fields(row, "input_required", f"Waiting for {len(outstanding)} answer(s)"),
                        "inputRequests": {k: f.model_dump(by_alias=True, mode="json", exclude_none=True)
                                          for k, f in forms.items()}}
        return self._fields(row, "working", row["status_message"] or "Working")

    def _call_result(self, st: RunState) -> dict[str, Any]:
        """Exactly what run_task returns without tasks. The SDK turns a tool's dict into text, and its format has
        changed between releases (indented JSON in mcp 2.3, compact in 2.4), so use the SDK's own conversion."""
        summary = self._summarize(st)
        if _sdk_convert_to_content is not None:
            content = _sdk_convert_to_content(summary)
        else:  # the private helper moved: compact JSON, as current SDKs write it
            content = [TextContent(type="text", text=pydantic_core.to_json(summary, fallback=str).decode())]
        return CallToolResult(content=content).model_dump(by_alias=True, mode="json", exclude_none=True)


def _answer(key: str, raw: Any) -> str | None:
    """An elicitation response as the caller's answer; declined, cancelled or empty means no answer."""
    try:
        resp = ElicitResult.model_validate(raw)
    except ValidationError:
        raise MCPError(code=INVALID_PARAMS, message=f"inputResponses[{key!r}] is not an elicitation result") from None
    value = (resp.content or {}).get("answer") if resp.action == "accept" else None
    value = str(value).strip() if value not in (None, "") else ""
    return value or None


# ---------------------------------------------------------------------- client side


class CreateTaskResult(Result):
    """The task handle a server returns in place of a tool result."""

    result_type: Literal["task"] = "task"
    task_id: str
    status: str
    status_message: str | None = None
    created_at: str
    last_updated_at: str
    ttl_ms: int | None = None
    poll_interval_ms: int | None = None


class GetTaskRequest(Request[TaskIdParams, Literal["tasks/get"]]):
    method: Literal["tasks/get"] = "tasks/get"
    params: TaskIdParams
    name_param: ClassVar[str | None] = "taskId"  # sent as the Mcp-Name header over Streamable HTTP


class UpdateTaskRequest(Request[UpdateTaskParams, Literal["tasks/update"]]):
    method: Literal["tasks/update"] = "tasks/update"
    params: UpdateTaskParams
    name_param: ClassVar[str | None] = "taskId"


class CancelTaskRequest(Request[TaskIdParams, Literal["tasks/cancel"]]):
    method: Literal["tasks/cancel"] = "tasks/cancel"
    params: TaskIdParams
    name_param: ClassVar[str | None] = "taskId"


_RAW = TypeAdapter(dict[str, Any])


async def get_task(session: ClientSession, task_id: str) -> dict[str, Any]:
    """The task's current state, as the raw tasks/get result."""
    return await session.send_request(GetTaskRequest(params=TaskIdParams(task_id=task_id)), _RAW)


async def update_task(session: ClientSession, task_id: str, input_responses: dict[str, Any]) -> None:
    await session.send_request(UpdateTaskRequest(params=UpdateTaskParams(task_id=task_id, input_responses=input_responses)), _RAW)


async def cancel_task(session: ClientSession, task_id: str) -> None:
    await session.send_request(CancelTaskRequest(params=TaskIdParams(task_id=task_id)), _RAW)


InputHandler = Callable[[str, dict[str, Any]], Awaitable[dict[str, Any] | None]]


class TasksClient(ClientExtension):
    """Client side of the tasks extension. Pass it to `mcp.Client(extensions=[TasksClient(...)])` and
    `call_tool` returns the final result as usual, while the run happens as a task: it polls tasks/get and
    hands each question to `on_input(key, request)`, which returns an elicitation response such as
    {"action": "accept", "content": {"answer": "..."}}, or None to decline."""

    identifier = TASKS_EXTENSION

    def __init__(self, on_input: InputHandler | None = None, poll_interval_s: float | None = None):
        self.on_input = on_input
        self.poll_interval_s = poll_interval_s  # None = follow the server's pollIntervalMs

    def claims(self) -> list[ResultClaim[Any]]:
        return [ResultClaim(result_type="task", model=CreateTaskResult, resolve=self.resolve)]

    async def resolve(self, created: CreateTaskResult, ctx: ClaimContext) -> CallToolResult:
        answered: set[str] = set()
        while True:
            task = await get_task(ctx.session, created.task_id)
            status = task.get("status")
            if status == "completed":
                return CallToolResult.model_validate(task["result"])
            if status == "failed":
                error = task.get("error") or {}
                raise MCPError(code=int(error.get("code", INTERNAL_ERROR)), message=str(error.get("message", "task failed")))
            if status == "cancelled":
                return CallToolResult(content=[TextContent(type="text", text="The task was cancelled.")], is_error=True)
            if status == "input_required":
                responses: dict[str, Any] = {}
                for key, request in (task.get("inputRequests") or {}).items():
                    if key in answered:  # the same request is repeated on every poll until it is answered
                        continue
                    answered.add(key)
                    response = await self.on_input(key, request) if self.on_input else None
                    responses[key] = response if response is not None else {"action": "decline"}
                if responses:
                    await update_task(ctx.session, created.task_id, responses)
            interval = self.poll_interval_s
            if interval is None:
                interval = (task.get("pollIntervalMs") or created.poll_interval_ms or 1000) / 1000
            await anyio.sleep(interval)
