"""The assembler writes the final answer from supported claims only, then appends the web sources those claims
quote and the gaps, verbatim."""

from __future__ import annotations

import re

from ..config import Settings
from ..llm import BudgetExceeded, Meter
from ..models import Claim, ClaimType, Document, Gap, Question
from ..prompts import ASSEMBLER_SYSTEM, assembler_user
from .reviewers import answer_review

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


def sources_section(claims: list[Claim], documents: list[Document]) -> str:
    """Pages with a URL that the supported claims quote, so a reader can open them."""
    cited = {s.doc_id for c in claims for s in c.sources}
    pages = [d for d in documents if d.url and d.id in cited]
    if not pages:
        return ""
    lines = ["", "", "## Web sources", ""]
    for d in pages:
        lines.append(f"- {d.id}: {d.title or d.url} <{d.url}>")
    return "\n".join(lines)


async def assemble(task: str, claims: list[Claim], gaps: list[Gap], questions: list[Question], meter: Meter,
                   settings: Settings, documents: list[Document] | None = None) -> tuple[str, dict]:
    """Return (markdown answer, stats)."""
    stats: dict = {"removed_citations": 0, "used_fallback": False, "removed_sentences": [], "rewritten_sentences": []}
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
    if not stats["used_fallback"]:  # the fallback cites every line by construction
        body, stats["removed_sentences"], stats["rewritten_sentences"] = await answer_review(body, claims, meter, settings)
        if not body:
            body = fallback_answer(claims)
            stats["used_fallback"] = True
    return body + sources_section(claims, documents or []) + gaps_section(gaps), stats
