"""The assembler writes the final answer from supported claims only, then the gaps are appended verbatim."""

from __future__ import annotations

import re

from ..config import Settings
from ..llm import BudgetExceeded, Meter
from ..models import Claim, ClaimType, Gap, Question
from ..prompts import ASSEMBLER_SYSTEM, assembler_user

_CITE = re.compile(r"\[(c\d+)\]")

_GAP_TITLES = {
    "unanswered_question": "Unanswered question",
    "unverified_claim": "Could not verify",
    "uncovered_requirement": "Not covered",
    "dispute": "Conflicting evidence",
    "budget": "Stopped early",
}


def _strip_unknown_citations(text: str, allowed: set[str]) -> tuple[str, int]:
    removed = 0

    def repl(m: re.Match) -> str:
        nonlocal removed
        if m.group(1) in allowed:
            return m.group(0)
        removed += 1
        return ""

    return _CITE.sub(repl, text), removed


def fallback_answer(claims: list[Claim]) -> str:
    if not claims:
        return "No claims could be verified for this task."
    lines = ["Verified findings:"]
    for c in claims:
        tag = " (opinion)" if c.type == ClaimType.OPINION else ""
        lines.append(f"- {c.text}{tag} [{c.id}]")
    return "\n".join(lines)


def gaps_section(gaps: list[Gap]) -> str:
    if not gaps:
        return ""
    lines = ["", "", "## Gaps and open questions", ""]
    for g in gaps:
        lines.append(f"- **{_GAP_TITLES.get(g.kind, g.kind)}:** {g.text}")
    return "\n".join(lines)


async def assemble(task: str, claims: list[Claim], gaps: list[Gap], questions: list[Question], meter: Meter, settings: Settings) -> tuple[str, dict]:
    """Return (markdown answer, stats)."""
    stats = {"removed_citations": 0, "used_fallback": False}
    if not claims:
        body = fallback_answer(claims)
        stats["used_fallback"] = True
    else:
        try:
            reply = await meter.complete(role="assembler", model=settings.models.assembler, system=ASSEMBLER_SYSTEM,
                                         user=assembler_user(task, claims, gaps, questions),
                                         temperature=settings.models.temperature, final=True)
            body, removed = _strip_unknown_citations(reply.text.strip(), {c.id for c in claims})
            stats["removed_citations"] = removed
            if not body:
                raise ValueError("empty answer")
        except (BudgetExceeded, ValueError):
            body = fallback_answer(claims)
            stats["used_fallback"] = True
    return body + gaps_section(gaps), stats
