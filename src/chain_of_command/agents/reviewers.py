"""Reviewers. They see claims and evidence, never the author's reasoning (the CoVe "factored" idea).

- Evidence reviewer: a deterministic quote check first, then a model checks the quote really supports the claim.
- Consistency reviewer: finds pairs of supported claims that contradict each other.
- Scope reviewer: checks every requirement is covered.
- Answer reviewer: checks the final answer's sentences that cite no claim, and removes those that add facts.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from ..config import Settings
from ..evidence import EvidenceStore
from ..ledger import ClaimLedger
from ..llm import BudgetExceeded, Meter
from ..models import Claim, ClaimStatus, ClaimType, Contradiction, Plan
from ..prompts import (
    ANSWER_REVIEW_SYSTEM,
    CONSISTENCY_SYSTEM,
    EVIDENCE_SYSTEM,
    SCOPE_SYSTEM,
    answer_review_user,
    consistency_user,
    evidence_user,
    scope_user,
)

BATCH = 15


@dataclass
class Verdict:
    claim_id: str
    supported: bool
    reason: str
    stage: str  # "deterministic" | "model" | "skipped"


def _deterministic(c: Claim, evidence: EvidenceStore, ledger: ClaimLedger) -> str | None:
    """Return a rejection reason, or None if the claim may go on to the model check."""
    if c.type == ClaimType.FACTUAL:
        if not c.sources:
            return "factual claim cites no source"
        for s in c.sources:
            if evidence.get(s.doc_id) is None:
                return f"cited document '{s.doc_id}' does not exist"
            if not evidence.quote_found(s.doc_id, s.quote):
                return f"quote not found word for word in '{s.doc_id}'"
    elif c.type == ClaimType.INFERRED:
        if not c.basis:
            return "inferred claim names no basis claims"
        for b in c.basis:
            bc = ledger.get(b)
            if bc is None:
                return f"basis claim '{b}' does not exist"
            if bc.status != ClaimStatus.SUPPORTED:
                return f"basis claim '{b}' is not verified"
    return None


async def _model_check(items: list[dict], meter: Meter, settings: Settings) -> dict[str, tuple[bool, str]]:
    out: dict[str, tuple[bool, str]] = {}
    for i in range(0, len(items), BATCH):
        chunk = items[i : i + BATCH]
        try:
            raw = await meter.json(role="evidence_reviewer", model=settings.models.reviewer, system=EVIDENCE_SYSTEM,
                                   user=evidence_user(chunk), temperature=settings.models.sampling(0.0))
        except ValueError:  # unreadable reply: nothing in this batch is approved (fail closed)
            raw = None
        verdicts = raw.get("verdicts", []) if isinstance(raw, dict) else []
        for v in verdicts:
            if isinstance(v, dict) and "id" in v:
                out[str(v["id"])] = (bool(v.get("supported")), str(v.get("reason", "")))
        for it in chunk:  # a claim the model skipped is not approved
            out.setdefault(it["id"], (False, "reviewer gave no verdict"))
    return out


async def evidence_review(claim_ids: list[str], ledger: ClaimLedger, evidence: EvidenceStore, meter: Meter, settings: Settings) -> list[Verdict]:
    claims = [ledger.get(cid) for cid in claim_ids]
    claims = [c for c in claims if c is not None]
    if not settings.features.reviewers:  # ablation T-rev / baselines: everything passes unchecked
        for c in claims:
            ledger.set_status(c.id, ClaimStatus.SUPPORTED)
        return [Verdict(c.id, True, "review disabled", "skipped") for c in claims]

    verdicts: list[Verdict] = []
    # Factual and opinion claims first, so inferred claims can rest on claims approved in the same pass.
    for stage_types in ((ClaimType.FACTUAL, ClaimType.OPINION), (ClaimType.INFERRED,)):
        to_model: list[dict] = []
        for c in claims:
            if c.type not in stage_types:
                continue
            if c.type == ClaimType.OPINION:
                verdicts.append(Verdict(c.id, True, "opinion, labelled as such", "deterministic"))
                ledger.set_status(c.id, ClaimStatus.SUPPORTED)
                continue
            reason = _deterministic(c, evidence, ledger)
            if reason:
                verdicts.append(Verdict(c.id, False, reason, "deterministic"))
                continue
            if c.type == ClaimType.FACTUAL:
                to_model.append({"id": c.id, "type": "factual", "claim": c.text,
                                 "evidence": [{"doc_id": s.doc_id, "quote": s.quote} for s in c.sources]})
            else:
                to_model.append({"id": c.id, "type": "inferred", "claim": c.text,
                                 "based_on": [{"id": b, "claim": ledger.get(b).text} for b in c.basis]})  # type: ignore[union-attr]
        if to_model:
            results = await _model_check(to_model, meter, settings)
            for item in to_model:
                ok, why = results[item["id"]]
                verdicts.append(Verdict(item["id"], ok, why, "model"))
                if ok:
                    ledger.set_status(item["id"], ClaimStatus.SUPPORTED)
    for v in verdicts:
        if not v.supported:
            ledger.set_status(v.claim_id, ClaimStatus.REJECTED, v.reason)
    return verdicts


async def consistency_review(ledger: ClaimLedger, meter: Meter, settings: Settings) -> list[Contradiction]:
    claims = ledger.supported()
    if not settings.features.reviewers or not settings.features.consistency_review or len(claims) < 2:
        return []
    try:
        raw = await meter.json(role="consistency_reviewer", model=settings.models.reviewer, system=CONSISTENCY_SYSTEM,
                               user=consistency_user(claims), temperature=settings.models.sampling(0.0))
    except ValueError:  # unreadable reply: no contradictions can be reported this round
        return []
    ids = {c.id for c in claims}
    found: list[Contradiction] = []
    for item in (raw.get("contradictions", []) if isinstance(raw, dict) else []):
        if not isinstance(item, dict):
            continue
        a, b = str(item.get("claim_a", "")), str(item.get("claim_b", ""))
        if a in ids and b in ids and a != b:
            found.append(Contradiction(claim_a=a, claim_b=b, explanation=str(item.get("explanation", ""))))
    return found


async def scope_review(task: str, plan: Plan, ledger: ClaimLedger, meter: Meter, settings: Settings) -> dict[str, str]:
    """Return {requirement_id: what is missing} for uncovered requirements."""
    if not settings.features.reviewers or not settings.features.scope_review or not plan.requirements:
        return {}
    req_ids = {r.id for r in plan.requirements}
    try:
        raw = await meter.json(role="scope_reviewer", model=settings.models.reviewer, system=SCOPE_SYSTEM,
                               user=scope_user(task, plan, ledger.supported()), temperature=settings.models.sampling(0.0))
    except ValueError:  # unreadable reply: coverage is unconfirmed (fail closed)
        return {rid: "scope reviewer gave no readable reply" for rid in req_ids}
    missing: dict[str, str] = {}
    reported: set[str] = set()
    for item in (raw.get("coverage", []) if isinstance(raw, dict) else []):
        if not isinstance(item, dict):
            continue
        rid = str(item.get("requirement_id", ""))
        if rid not in req_ids:
            continue
        reported.add(rid)
        if not item.get("covered"):
            missing[rid] = str(item.get("missing", "")) or "not covered"
    for rid in req_ids - reported:
        missing[rid] = "reviewer did not confirm coverage"
    return missing


# ---------------------------------------------------------------- answer review

_CITED = re.compile(r"\[c\d+\]")
_WORD = re.compile(r"\w")
# A sentence runs to . ! or ? followed by space or the end, and keeps citations written after the full stop
# ("Costs $40. [c1]"). "$1.5" does not end a sentence because no space follows the point.
_SENT = re.compile(r"\S.*?(?:[.!?]+(?:\s*\[c\d+\])*(?=\s|$)|$)")
_PREFIX = re.compile(r"^(\s*(?:[-*+]\s+|\d+[.)]\s+)?)(.*)$", re.DOTALL)  # indentation and list marker


def _answer_lines(body: str) -> list[str | tuple[str, list[str]]]:
    """Each line of the answer: kept as a string (blank, heading, pure markup) or split into (prefix, sentences)."""
    out: list[str | tuple[str, list[str]]] = []
    for line in body.split("\n"):
        s = line.strip()
        if not s or s.startswith("#") or not _WORD.search(s):
            out.append(line)
            continue
        m = _PREFIX.match(line)
        assert m is not None
        out.append((m.group(1), _SENT.findall(m.group(2).rstrip())))
    return out


async def answer_review(body: str, claims: list[Claim], meter: Meter, settings: Settings) -> tuple[str, list[str]]:
    """Check the answer's sentences that cite no claim; remove those that add a fact the claims do not state.
    Returns (answer, removed sentences). Fails closed: an unreadable reply, a sentence without a verdict or an
    exhausted budget removes the sentence. Sentences with a citation are left alone (citations were checked)."""
    if not settings.features.reviewers or not settings.features.answer_review:
        return body, []
    lines = _answer_lines(body)
    items: list[tuple[str, str]] = []
    where: dict[tuple[int, int], str] = {}
    for i, line in enumerate(lines):
        if isinstance(line, tuple):
            for j, sentence in enumerate(line[1]):
                if not _CITED.search(sentence) and _WORD.search(sentence):
                    sid = f"u{len(items) + 1}"
                    items.append((sid, sentence.strip()))
                    where[(i, j)] = sid
    if not items:
        return body, []
    try:
        raw = await meter.json(role="answer_reviewer", model=settings.models.reviewer, system=ANSWER_REVIEW_SYSTEM,
                               user=answer_review_user(claims, items), temperature=settings.models.sampling(0.0),
                               final=True)
    except (ValueError, BudgetExceeded):  # unreadable reply or no budget left: keep only cited sentences
        raw = None
    keep = {
        str(v["id"]) for v in (raw.get("sentences", []) if isinstance(raw, dict) else [])
        if isinstance(v, dict) and "id" in v and v.get("adds_fact") in (False, "false")
    }
    removed = [text for sid, text in items if sid not in keep]
    if not removed:
        return body, []
    out: list[str] = []
    for i, line in enumerate(lines):
        if isinstance(line, str):
            out.append(line)
            continue
        prefix, sentences = line
        kept = [s for j, s in enumerate(sentences) if where.get((i, j)) is None or where[(i, j)] in keep]
        if kept:
            out.append(prefix + " ".join(s.strip() for s in kept))
    text = "\n".join(out).strip()
    has_content = any(isinstance(line, tuple) and line[1] for line in _answer_lines(text))
    return (text if has_content else ""), removed
