"""The Commander: decides team or solo, lists requirements and writes a job card per worker."""

from __future__ import annotations

import re

from ..config import Settings
from ..llm import Meter
from ..models import Document, Plan, Requirement, RoleContract, Subtask
from ..prompts import COMMANDER_SYSTEM, commander_user

FIXED_ROLES = ["fact_finder", "analyst"]  # used when dynamic_roles is off (ablation T-dyn)

_SLUG = re.compile(r"[^a-z0-9_]+")


def _slug(s: str) -> str:
    return _SLUG.sub("_", s.lower()).strip("_")[:40] or "worker"


def solo_plan(task: str, requirements: list[Requirement], rationale: str = "") -> Plan:
    return Plan(
        mode="solo",
        rationale=rationale or "single worker",
        requirements=requirements,
        subtasks=[
            Subtask(
                id="s1",
                contract=RoleContract(role="generalist", objective=task, max_claims=20),
                requirement_ids=[r.id for r in requirements],
            )
        ],
    )


def _normalise(raw: dict, task: str, docs: list[Document], settings: Settings) -> Plan:
    doc_ids = {d.id for d in docs}
    reqs = [Requirement(id=str(r.get("id") or f"r{i + 1}"), text=str(r.get("text", "")).strip()) for i, r in enumerate(raw.get("requirements") or [])]
    reqs = [r for r in reqs if r.text] or [Requirement(id="r1", text=task)]
    req_ids = [r.id for r in reqs]

    mode = raw.get("mode", "team")
    if mode == "solo" and settings.features.allow_solo:
        return solo_plan(task, reqs, raw.get("rationale", ""))

    subtasks: list[Subtask] = []
    seen: set[str] = set()
    for i, s in enumerate((raw.get("subtasks") or [])[: settings.budget.max_workers]):
        sid = str(s.get("id") or f"s{i + 1}")
        if sid in seen:
            sid = f"s{i + 1}"
        seen.add(sid)
        contract = RoleContract(
            role=_slug(str(s.get("role") or f"worker_{i + 1}")),
            objective=str(s.get("objective") or task),
            doc_ids=[d for d in (s.get("doc_ids") or []) if d in doc_ids],
            acceptance_criteria=[str(a) for a in (s.get("acceptance_criteria") or [])],
        )
        subtasks.append(Subtask(id=sid, contract=contract, requirement_ids=[r for r in (s.get("requirement_ids") or []) if r in req_ids]))

    if not subtasks:
        return solo_plan(task, reqs, "commander returned no subtasks")

    covered = {r for s in subtasks for r in s.requirement_ids}
    for rid in req_ids:  # every requirement needs an owner
        if rid not in covered:
            subtasks[0].requirement_ids.append(rid)
    return Plan(mode="team", rationale=str(raw.get("rationale", "")), requirements=reqs, subtasks=subtasks)


async def make_plan(task: str, docs: list[Document], meter: Meter, settings: Settings, web_search: bool = False) -> Plan:
    if settings.features.force_solo:
        return solo_plan(task, [Requirement(id="r1", text=task)], "forced solo (baseline)")
    fixed = None if settings.features.dynamic_roles else FIXED_ROLES
    try:
        raw = await meter.json(
            role="commander",
            model=settings.models.commander,
            system=COMMANDER_SYSTEM,
            user=commander_user(task, docs, settings.budget.max_workers, settings.features.allow_solo, fixed, web_search),
            temperature=settings.models.temperature,
        )
        if not isinstance(raw, dict):
            raise ValueError("commander reply is not an object")
        return _normalise(raw, task, docs, settings)
    except ValueError as e:
        return solo_plan(task, [Requirement(id="r1", text=task)], f"fallback: {e}")
