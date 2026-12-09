"""Command line: `coc serve`, `coc demo`, `coc run`, `coc eval`, `coc report`."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

from . import __version__
from .config import Settings
from .models import Document, RunPhase
from .orchestrator import Orchestrator
from .store import RunStore

DEMO_TASK = "Compare these two hosting vendors for our team, including uptime guarantees, and recommend one within our budget."
DEMO_DOCS = [
    Document(id="northwind", title="Northwind Cloud fact sheet",
             text="Northwind Cloud charges $40 per user per month on the standard plan. Northwind Cloud is SOC 2 Type II certified. Northwind Cloud offers 24/7 chat support."),
    Document(id="bluepeak", title="BluePeak Hosting fact sheet",
             text="BluePeak Hosting charges $35 per user per month on the standard plan. BluePeak Hosting holds ISO 27001 certification. BluePeak Hosting phone support runs on weekdays only."),
]


def _llm(name: str, settings: Settings):
    from .server import make_llm

    return make_llm(name, settings)


async def _interactive(orch: Orchestrator, task: str, docs: list[Document], auto_answer: str | None = None) -> None:
    def progress_fn():
        async def p(phase, frac, msg):
            print(f"  [{frac:>4.0%}] {msg}", file=sys.stderr)
        return p

    st = await orch.run(task, docs, progress=progress_fn())
    while st.phase == RunPhase.NEEDS_INPUT:
        qs = {q.id: q for q in st.questions}
        answers = {}
        for qid in st.pending_question_ids:
            q = qs[qid]
            print(f"\nThe team asks: {q.text}" + (f"  ({q.why})" if q.why else ""))
            if auto_answer is not None:
                ans = auto_answer
                print(f"> {ans}  (auto)")
            else:
                ans = input("> (leave empty to decline) ").strip()
            answers[qid] = ans or None
        st = await orch.advance(st.run_id, answers=answers, progress=progress_fn())
    if st.phase != RunPhase.DONE:
        print(f"\nRun {st.phase.value}: {st.error or 'no result'}")
        return
    r = st.result
    print("\n" + "=" * 70)
    print(r.answer)
    print("=" * 70)
    stats = {}
    for c in st.claims:
        stats[c.status.value] = stats.get(c.status.value, 0) + 1
    print(f"run_id={st.run_id} mode={r.mode} rounds={r.rounds} claims={stats} tokens={r.usage.total_tokens} cost=${r.usage.cost_usd:.4f}")
    for ev in orch.store.events(st.run_id, kinds=["search", "verdict"]):
        if ev["kind"] == "search":
            found = ev["error"] or (", ".join(r["id"] for r in ev["results"]) or "no results")
            print(f"  searched ({ev['agent']}): {ev['query']!r} -> {found}")
        elif not ev["supported"]:
            print(f"  rejected {ev['claim_id']}: {ev['reason']}")


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="coc", description="Chain of Command: a reviewed multi-agent team as an MCP server")
    ap.add_argument("--config", help="YAML settings file (or set COC_CONFIG)")
    ap.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = ap.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("serve", help="run the MCP server over stdio")
    s.add_argument("--llm", default=None, help="'litellm' (default) or 'demo'")

    d = sub.add_parser("demo", help="run a sample task offline with the demo model")
    d.add_argument("--answer", default="$1,500 per month", help="auto-answer for the team's question ('' to decline)")
    d.add_argument("--search", action="store_true", help="let workers search canned offline web pages")

    r = sub.add_parser("run", help="run one task from the terminal")
    r.add_argument("task")
    r.add_argument("--doc", action="append", default=[], help="path to a text/markdown document (repeatable)")
    r.add_argument("--llm", default="litellm")

    e = sub.add_parser("eval", help="run the evaluation harness")
    e.add_argument("--arms", default="team,single,self_consistency,best_of_n,team_no_review")
    e.add_argument("--seeds", type=int, default=3)
    e.add_argument("--tasks", default=None, help="JSONL task file (default: built-in trap tasks)")
    e.add_argument("--llm", default="litellm")
    e.add_argument("--no-judge", action="store_true", help="skip the judge model (quote checks only)")
    e.add_argument("--out", default="eval_results")

    rp = sub.add_parser("report", help="re-render a report from runs.jsonl")
    rp.add_argument("runs")

    args = ap.parse_args(argv)
    settings = Settings.load(args.config)

    if args.cmd == "serve":
        from .server import main as serve

        serve(args.config, args.llm)
    elif args.cmd == "demo":
        from .demo import DemoLLM, demo_search

        orch = Orchestrator(DemoLLM(), settings, RunStore(":memory:"), search=demo_search() if args.search else None)
        print(f"Task: {DEMO_TASK}\nDocuments: {', '.join(d.title for d in DEMO_DOCS)}\n")
        asyncio.run(_interactive(orch, DEMO_TASK, DEMO_DOCS, auto_answer=args.answer))
    elif args.cmd == "run":
        docs = [Document(id=Path(p).stem, title=Path(p).name, text=Path(p).read_text(encoding="utf-8", errors="replace"))
                for p in args.doc]
        from .search import make_search

        orch = Orchestrator(_llm(args.llm, settings), settings, RunStore(settings.db_path), search=make_search(settings.search))
        asyncio.run(_interactive(orch, args.task, docs))
    elif args.cmd == "eval":
        from .eval.report import write_report
        from .eval.runner import run_eval, save_records

        arms = [a.strip() for a in args.arms.split(",") if a.strip()]
        records = run_eval(_llm(args.llm, settings), settings, arms, args.seeds, args.tasks, use_judge=not args.no_judge)
        save_records(records, args.out)
        note = "Generated with the offline demo model: numbers show the harness works, not real model behaviour." if args.llm == "demo" else ""
        p = write_report(records, args.out, note=note)
        print(f"\nWrote {p}")
    elif args.cmd == "report":
        from .eval.report import load_records, render

        print(render(load_records(args.runs)))


if __name__ == "__main__":
    main()
