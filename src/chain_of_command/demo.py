"""DemoLLM: a deterministic, rule-based stand-in for a real model.

It lets you run the full pipeline offline (`coc demo`) and powers most tests. It deliberately:
- plants one made-up claim on a worker's first attempt, so you can watch the reviewer reject it;
- asks the caller for a budget when the task mentions one, instead of guessing;
- copies real sentences as quotes, so genuine claims pass the evidence check;
- when web search is offered, searches for the topics the task lists ("including uptime guarantees").
It is not intelligent; it only follows the JSON contracts the real prompts ask for.
"""

from __future__ import annotations

import html
import json
import re

from .llm import LLMReply
from .models import Document, Usage
from .search import StaticSearch

_DATA = re.compile(r'<data kind="(?P<kind>[\w_]+)"(?P<attrs>[^>]*)>\n(?P<body>.*?)\n</data>', re.DOTALL)
_ATTR = re.compile(r'(\w+)="([^"]*)"')
_SENT = re.compile(r"(?<=[.!?])\s+")


def _blocks(text: str, kind: str | None = None) -> list[dict]:
    out = []
    for m in _DATA.finditer(text):
        if kind and m.group("kind") != kind:
            continue
        attrs = {k: html.unescape(v) for k, v in _ATTR.findall(m.group("attrs"))}
        out.append({"kind": m.group("kind"), **attrs, "body": html.unescape(m.group("body"))})
    return out


def _sentences(text: str, n: int) -> list[str]:
    return [s.strip() for s in _SENT.split(text.strip()) if len(s.strip()) > 15][:n]


def _slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", s.lower()).strip("_")[:24] or "doc"


def _section(user: str, header: str) -> str:
    i = user.find(header)
    if i == -1:
        return ""
    rest = user[i + len(header):]
    nxt = re.search(r"\n\n[A-Z][A-Z ()';,.:-]{6,}:\n", rest)
    return rest[: nxt.start()] if nxt else rest


class DemoLLM:
    def __init__(self, tokens_per_call: int = 400):
        self.tokens_per_call = tokens_per_call
        self.calls: list[str] = []

    async def complete(self, *, role: str, model: str, system: str, user: str, temperature: float | None = None) -> LLMReply:
        self.calls.append(role)
        handler = getattr(self, f"_{role}", None)
        if handler is None:
            raise KeyError(f"DemoLLM has no behaviour for role {role!r}")
        out = handler(user)
        text = out if isinstance(out, str) else json.dumps(out)
        half = self.tokens_per_call // 2
        return LLMReply(text=text, usage=Usage(input_tokens=half + len(user) // 40, output_tokens=half, calls=1))

    # ------------------------------------------------------------ roles

    def _commander(self, user: str) -> dict:
        task = _blocks(user, "task")[0]["body"]
        index = json.loads(_blocks(user, "document_index")[0]["body"])
        docs = [d for d in index if d.get("kind") != "user_answer"]
        reqs = [{"id": f"r{i + 1}", "text": f"Cover the key facts about {d['title'] or d['id']}"} for i, d in enumerate(docs)]
        m = re.search(r"\binclud(?:e|ing)\s+(.*?)(?:,?\s+then\b|\.|$)", task, re.I)
        if m:
            items = [x.strip() for x in re.split(r",\s*(?:and\s+)?|\s+and\s+", m.group(1)) if x.strip()]
            for it in items:
                reqs.append({"id": f"r{len(reqs) + 1}", "text": f"Cover: {it}"})
        if "budget" in task.lower():
            reqs.append({"id": f"r{len(reqs) + 1}", "text": "Check the options against the caller's budget"})
        if len(docs) < 2:
            return {"mode": "solo", "rationale": "one source, sequential task", "requirements": reqs or [{"id": "r1", "text": task}], "subtasks": []}
        subtasks = []
        for i, d in enumerate(docs):
            rids = [f"r{i + 1}"]
            if i == 0:
                rids += [r["id"] for r in reqs[len(docs):]]
            subtasks.append({
                "id": f"s{i + 1}", "role": f"{_slug(' '.join((d['title'] or d['id']).split()[:2]))}_analyst",
                "objective": f"Extract the facts about {d['title'] or d['id']} that matter for the task.",
                "doc_ids": [d["id"]], "acceptance_criteria": ["every fact quotes the document"], "requirement_ids": rids,
            })
        return {"mode": "team", "rationale": f"{len(docs)} independent sources can be read in parallel", "requirements": reqs, "subtasks": subtasks}

    def _worker(self, user: str) -> dict:
        task = _blocks(user, "task")[0]["body"]
        card_txt = _section(user, "YOUR JOB CARD:")
        card = json.loads(card_txt[card_txt.find("{"): card_txt.rfind("}") + 1])
        me = card["your_name"]
        first = me == "s1"
        docs = [b for b in _blocks(user) if b["kind"] in ("document", "web")]
        answers = [b for b in _blocks(user) if b["kind"] == "user_answer"]
        has_feedback = "REVIEWER FEEDBACK" in user
        questions_off = "Questions to the caller are DISABLED" in user

        claims, questions, messages = [], [], []
        for d in docs:
            for s in _sentences(d["body"], 2):
                claims.append({"text": s, "type": "factual", "sources": [{"doc_id": d["id"], "quote": s}]})
        if first and not has_feedback and not answers and docs:
            title = docs[0].get("title") or docs[0]["id"]
            claims.append({"text": f"{title} guarantees 99.99% uptime.", "type": "factual",
                           "sources": [{"doc_id": docs[0]["id"], "quote": "guarantees 99.99% uptime"}]})
            messages.append({"to": "*", "type": "broadcast", "body": f"I am covering {title}."})
        if first and "budget" in task.lower():
            if answers:
                line = next((ln for ln in answers[0]["body"].splitlines() if ln.startswith("Answer from the caller:")), "")
                if line:
                    claims.append({"text": f"The caller's budget is {line.split(':', 1)[1].strip()}.", "type": "factual",
                                   "sources": [{"doc_id": answers[0]["id"], "quote": line}]})
            elif not questions_off:
                questions.append({"text": "What is your monthly budget for this?", "why": "The documents do not say, and guessing would be invented.", "blocking": True})
        searches = []
        if first and "WEB SEARCH IS AVAILABLE" in user and docs and not any(d["kind"] == "web" for d in docs):
            m = re.search(r"\binclud(?:e|ing)\s+(.*?)(?:,|\.|$)", task, re.I)
            if m:
                searches.append({"query": f"{docs[0].get('title') or docs[0]['id']} {m.group(1).strip()}", "why": "not in the documents"})
        if len(claims) >= 2 and claims[0]["type"] == "factual":
            claims.append({"text": "Taken together, these points describe the offering.", "type": "inferred", "basis": ["#0", "#1"]})
        return {"claims": claims, "questions": questions, "messages": messages, "searches": searches, "notes": f"demo worker {me}"}

    def _evidence_reviewer(self, user: str) -> dict:
        items = [json.loads(b["body"]) for b in _blocks(user, "claim_check")]
        return {"verdicts": [{"id": i["id"], "supported": True, "reason": "quote states the claim"} for i in items]}

    def _consistency_reviewer(self, user: str) -> dict:
        return {"contradictions": []}

    _STOP = {"cover", "each", "vendor", "vendors", "their", "about", "facts", "options", "check", "against", "caller's", "the", "with", "fact", "sheet", "price"}

    def _scope_reviewer(self, user: str) -> dict:
        reqs = re.findall(r"- \[(r\d+)\] (.+)", user)
        claims_text = _section(user, "VERIFIED CLAIMS:").lower()
        cov = []
        for rid, text in reqs:
            words = [w for w in re.findall(r"[a-z][a-z0-9']{3,}", text.lower()) if w not in self._STOP]
            covered = "(none yet)" not in claims_text and (not words or any(w in claims_text for w in words))
            cov.append({"requirement_id": rid, "covered": covered, "claim_ids": [],
                        "missing": "" if covered else f"no verified claim mentions {', '.join(words[:3]) or 'it'}"})
        return {"coverage": cov}

    def _assembler(self, user: str) -> str:
        claims = re.findall(r"- \[(c\d+)\] \((\w+), by [^)]+\) (.+)", _blocks(user, "claims")[0]["body"])
        if not claims:
            return "No verified findings."
        lines = ["Here is what the sources establish:", ""]
        for cid, ctype, text in claims:
            prefix = "Judgement: " if ctype == "opinion" else ""
            lines.append(f"- {prefix}{text} [{cid}]")
        return "\n".join(lines)

    def _answer_reviewer(self, user: str) -> dict:
        # crude stand-in: a number the cited claims do not contain is a new fact (any number, without citations)
        claims = dict(re.findall(r"- \[(c\d+)\] \([^)]*\) (.+)", _blocks(user, "claims")[0]["body"]))
        out = []
        for b in _blocks(user, "sentence"):
            cited = " ".join(claims.get(c, "") for c in b.get("cites", "").split(",") if c)
            numbers = re.findall(r"\d[\d.,]*\d|\d", re.sub(r"\[c\d+\]", "", b["body"]))
            out.append({"id": b["id"], "adds_fact": any(n not in cited for n in numbers), "reason": "demo rule"})
        return {"sentences": out}

    def _judge(self, user: str) -> dict:
        items = [json.loads(b["body"]) for b in _blocks(user, "claim_check")]
        return {"verdicts": [{"id": i["id"], "supported": True} for i in items]}

    def _selector(self, user: str) -> dict:
        return {"best": 0}


def demo_search() -> StaticSearch:
    """Canned, fictional web pages for `coc demo --search` (reserved .example domains, no network)."""
    return StaticSearch({
        "northwind uptime": [Document(
            id="", title="Northwind Cloud service level agreement", kind="web", url="https://status.northwind.example/sla",
            text="Northwind Cloud commits to 99.95% monthly uptime on the standard plan. "
                 "Customers receive service credits when monthly uptime falls below that level.")],
    })
