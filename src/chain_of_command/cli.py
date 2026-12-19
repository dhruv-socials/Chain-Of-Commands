"""Command line: `coc init`, `coc doctor`, `coc demo`, `coc run`, `coc runs`, `coc show`, `coc answer`, `coc serve`,
`coc eval`, `coc report`."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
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


def _model_label(settings: Settings) -> str:
    m = settings.models
    return f"workers {m.worker} · reviewer {m.reviewer}"


def _console(svg: str | None = None):
    from rich.console import Console

    return Console(record=True, width=100) if svg else Console()


def _find_run(store: RunStore, ref: str) -> str:
    """A run id, or a unique prefix of one (ids are long; the first few characters are enough)."""
    if store.load(ref) is not None:
        return ref
    hits = [r["id"] for r in store.list_runs(limit=1_000_000) if r["id"].startswith(ref)]
    if len(hits) == 1:
        return hits[0]
    if not hits:
        raise CliError(f"no run matches {ref!r}", "List runs with `coc runs`.")
    raise CliError(f"{len(hits)} runs start with {ref!r}", "Type more of the id.")


def _when(ts: float) -> str:
    import datetime as dt

    return dt.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")


def _checks_table(console, checks) -> None:
    from rich.table import Table
    from rich.text import Text

    from .console import symbols_for

    sym = symbols_for(console)
    look = {"ok": (sym["ok"], "green"), "warn": (sym["warn"], "yellow"), "fail": (sym["bad"], "bold red")}
    t = Table.grid(padding=(0, 2))
    t.add_column(no_wrap=True)
    t.add_column(no_wrap=True)
    t.add_column(overflow="fold")  # paths have no spaces to wrap at: fold them rather than cut them off
    for c in checks:
        icon, style = look[c.status]
        t.add_row(Text(icon, style=style), Text(c.name, style="bold"), Text(c.detail))
    console.print(t)


def _init(args) -> None:
    from rich.text import Text

    from .config import user_config_path
    from .doctor import example_config, run_checks

    console = _console()
    target = Path("config.yaml") if args.here else user_config_path()
    if target.exists():
        console.print(Text(f"{target} already exists; left it unchanged."))
    else:
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        target.write_text(example_config(), encoding="utf-8")
        console.print(Text.assemble("Wrote ", (str(target), "bold"), ". Edit it to choose your models."), soft_wrap=True)
    if args.here:
        console.print("[dim]A config.yaml in this folder is read only with --config config.yaml (or COC_CONFIG).[/]")
    _, checks = run_checks(str(target))
    console.print()
    _checks_table(console, checks)
    console.print("\n[dim]Set the missing keys in your environment, then run `coc doctor` (add --ping to call each model once).[/]")


def _doctor(args) -> None:
    from .doctor import ping, run_checks

    console = _console()
    settings, checks = run_checks(args.config)
    ready = settings is not None and not any(c.status == "fail" for c in checks)
    if args.ping and ready:
        checks += asyncio.run(ping(settings))
    _checks_table(console, checks)
    if args.ping and not ready:
        console.print("[dim]Skipped --ping: fix the problems above first.[/]")
    failed = sum(c.status == "fail" for c in checks)
    console.print("\n" + (f"[bold red]{failed} problem{'s' * (failed != 1)}[/]" if failed else "[green]Ready.[/]"))
    if failed:
        sys.exit(1)


def _store(settings: Settings, *, retention: bool = True) -> RunStore:
    """Open the run database. Applies `runs.retention_days` when it is set (off by default)."""
    from .store import SchemaTooNew

    try:
        store = RunStore(settings.database())
    except SchemaTooNew as e:
        raise CliError(str(e), "Upgrade with: pip install -U chain-of-command")
    days = settings.runs.retention_days
    if retention and days:
        import time

        old = store.runs_to_prune(time.time() - days * 86400)
        if old:
            store.delete_runs([r["id"] for r in old])
            print(f"Removed {len(old)} finished run{'s' * (len(old) != 1)} older than {days} days "
                  "(runs.retention_days).", file=sys.stderr)
    return store


def _size(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} GB"


AGE_UNITS = {"m": 60, "h": 3600, "d": 86400, "w": 7 * 86400}


def _parse_age(text: str) -> float:
    """'90m', '12h', '30d', '8w' -> seconds."""
    import re

    m = re.fullmatch(r"\s*(\d+)\s*([mhdw])\s*", text.lower())
    if not m:
        raise CliError(f"cannot read the age {text!r}", "Use a number and a unit: 90m, 12h, 30d or 8w.")
    return int(m.group(1)) * AGE_UNITS[m.group(2)]


def _confirm(question: str, yes: bool) -> bool:
    """Ask before deleting, as `docker prune` does. Refuses, rather than hang or assume, when nobody can answer."""
    if yes:
        return True
    if not sys.stdin.isatty():
        raise CliError("not deleting without confirmation", "Add --yes to delete when not running in a terminal.")
    try:
        return input(f"{question} [y/N] ").strip().lower() in ("y", "yes")
    except EOFError:
        return False


def _run_table(console, rows: list[dict], show: int = 10) -> None:
    from rich.table import Table
    from rich.text import Text

    t = Table.grid(padding=(0, 2))
    t.add_column(no_wrap=True)
    t.add_column(no_wrap=True)
    t.add_column(no_wrap=True, style="dim")
    t.add_column(no_wrap=True, overflow="ellipsis", max_width=max(20, console.width - 50))
    for r in rows[:show]:
        t.add_row(Text("  " + r["id"]), Text(r["phase"]), _when(r["updated"]), Text(" ".join(r["task"].split())))
    console.print(t)
    if len(rows) > show:
        console.print(Text(f"  ... and {len(rows) - show} more", style="dim"))


def _runs_delete(args, settings: Settings) -> None:
    console = _console()
    store = _store(settings, retention=False)
    Orchestrator(_llm("demo", settings), settings, store).reap_stale()
    ids = list(dict.fromkeys(_find_run(store, ref) for ref in args.run_ids))
    rows = store.run_rows(ids)
    from .store import EXECUTING

    busy = [r["id"] for r in rows if r["phase"] in EXECUTING]
    if busy:
        raise CliError(f"{', '.join(busy)} {'is' if len(busy) == 1 else 'are'} still working",
                       "Stop it first (Ctrl+C in its terminal), or wait until it finishes.")
    _run_table(console, rows)
    n = len(rows)
    if not _confirm(f"Delete {n} run{'s' * (n != 1)}?", args.yes):
        console.print("Nothing deleted.")
        return
    before = store.size()
    store.delete_runs(ids)
    store.vacuum()
    console.print(f"Deleted {n} run{'s' * (n != 1)}, reclaimed {_size(max(0, before - store.size()))}.")


def _runs_prune(args, settings: Settings) -> None:
    import time

    from .store import FINISHED

    console = _console()
    phases = tuple(p.strip() for p in args.phase.split(",") if p.strip())
    wrong = [p for p in phases if p not in FINISHED]
    if wrong or not phases:
        raise CliError(f"cannot prune runs in phase {', '.join(wrong) or '(none)'}",
                       f"Prune only finished runs: {', '.join(FINISHED)}. Delete others by id with `coc runs delete`.")
    age = _parse_age(args.older_than)
    store = _store(settings, retention=False)
    Orchestrator(_llm("demo", settings), settings, store).reap_stale()
    rows = store.runs_to_prune(time.time() - age, phases)
    if not rows:
        console.print("Nothing to prune.")
        return
    n = len(rows)
    _run_table(console, rows)
    if args.dry_run:
        console.print(f"Would delete {n} run{'s' * (n != 1)} (dry run; nothing deleted).")
        return
    if not _confirm(f"Delete these {n} run{'s' * (n != 1)}?", args.yes):
        console.print("Nothing deleted.")
        return
    before = store.size()
    store.delete_runs([r["id"] for r in rows])
    store.vacuum()
    console.print(f"Deleted {n} run{'s' * (n != 1)}, reclaimed {_size(max(0, before - store.size()))}.")


def _db(args, settings: Settings) -> None:
    from rich.table import Table
    from rich.text import Text

    if args.db_cmd == "path":
        print(settings.database())  # plain print: scripts read this
        return
    console = _console()
    store = _store(settings, retention=False)
    if args.db_cmd == "status":
        s = store.stats()
        t = Table.grid(padding=(0, 3))
        t.add_column(style="dim", no_wrap=True)
        t.add_column(overflow="fold")
        t.add_row("Path", Text(str(s["path"])))
        t.add_row("Size", _size(s["size"]))
        t.add_row("Schema", f"version {s['schema']}")
        t.add_row("Runs", f"{s['runs']}" + (" (" + ", ".join(f"{n} {p}" for p, n in s["by_phase"].items()) + ")" if s["runs"] else ""))
        t.add_row("Events", str(s["events"]))
        if s["runs"]:
            t.add_row("Oldest run", _when(s["oldest"]))
            t.add_row("Last change", _when(s["newest"]))
        days = settings.runs.retention_days
        t.add_row("Retention", f"finished runs are deleted after {days} days" if days else "keep every run (runs.retention_days unset)")
        console.print(t)
    elif args.db_cmd == "vacuum":
        before = store.size()
        store.vacuum()
        console.print(f"{_size(before)} -> {_size(store.size())}")
    elif args.db_cmd == "backup":
        dest = Path(args.file).expanduser()
        if dest.exists():
            raise CliError(f"{dest} already exists", "Choose a new file name; a backup never overwrites.")
        if not dest.parent.is_dir():
            raise CliError(f"folder not found: {dest.parent}")
        store.backup(str(dest))
        n = store.stats()["runs"]
        console.print(Text(f"Backed up {n} run{'s' * (n != 1)} to {dest} ({_size(dest.stat().st_size)})."))


def _runs(args, settings: Settings) -> None:
    from rich.table import Table
    from rich.text import Text

    console = _console()
    store = _store(settings)
    Orchestrator(_llm("demo", settings), settings, store).reap_stale()  # a run whose process died shows as failed
    rows = store.list_runs(limit=args.limit)
    if not rows:
        console.print("No runs yet. Try `coc run \"...\" --doc file.md`.")
        return
    t = Table(caption=f"{len(rows)} most recent, from {settings.database()}", caption_justify="left")
    t.add_column("Run", no_wrap=True)
    t.add_column("Phase", no_wrap=True)
    t.add_column("Updated", no_wrap=True, style="dim")
    t.add_column("Task", no_wrap=True, overflow="ellipsis", max_width=max(20, console.width - 56))
    colour = {"done": "green", "failed": "red", "cancelled": "dim", "needs_input": "yellow"}
    for r in rows:
        t.add_row(Text(r["id"]), Text(r["phase"], style=colour.get(r["phase"], "")), _when(r["updated"]), Text(" ".join(r["task"].split())))
    console.print(t)


REPO = "https://github.com/dhruv-socials/Chain-Of-Commands"

# (group, [(command, one-line summary)]), in the order a new user meets them.
COMMANDS = [
    ("Get started", [("init", "Write a starter config to ~/.chain_of_command/config.yaml"),
                     ("doctor", "Check the config, API keys, web search and the run database"),
                     ("demo", "Watch a full run offline, with no API key")]),
    ("Run tasks", [("run", "Run a task on your documents"),
                   ("answer", "Answer a paused run's questions and let it finish")]),
    ("Manage runs", [("runs", "List recent runs"),
                     ("show", "Replay a run, with its claims, evidence and trace"),
                     ("runs delete", "Delete runs by id"),
                     ("runs prune", "Delete finished runs older than a given age")]),
    ("Database", [("db status", "Where runs are stored, how much space they take, counts by phase"),
                  ("db backup", "Copy the database to a file, safely, even while a run is going"),
                  ("db vacuum", "Give the space of deleted runs back to the disk"),
                  ("db path", "Print the database path (for scripts)")]),
    ("Connect and measure", [("serve", "Start the MCP server for Claude Desktop and other MCP clients"),
                             ("eval", "Compare the team with single-agent baselines on test tasks"),
                             ("report", "Rebuild an evaluation report from runs.jsonl")]),
]
SUMMARY = {cmd: text for _, cmds in COMMANDS for cmd, text in cmds}
SUMMARY["db"] = "Look after the run database: status, backup, vacuum, path"
LLM_HELP = "litellm = the models in your config (default); demo = the offline rule-based model"


class CliError(Exception):
    """A mistake the user can fix: shown as one line and a hint, never as a traceback."""

    def __init__(self, message: str, hint: str | None = None):
        super().__init__(message)
        self.hint = hint


def _print_help() -> None:
    from rich.table import Table
    from rich.text import Text

    from .console import ACCENT

    console = _console()
    console.print(Text.assemble(("Chain of Command", f"bold {ACCENT}"), (f" {__version__}", "dim")))
    console.print("A team of AI agents that answers from your documents, checks every claim against its source, "
                  "and asks you instead of guessing.\n")
    console.print(Text.assemble(("Usage: ", "bold"), "coc [--config FILE] <command> [options]\n"))
    for group, cmds in COMMANDS:
        console.print(Text(group, style="bold"))
        t = Table.grid(padding=(0, 3))
        t.add_column(no_wrap=True, style=ACCENT, min_width=13)
        t.add_column()
        for cmd, text in cmds:
            t.add_row("  " + cmd, text)
        console.print(t)
        console.print()
    console.print(Text("Options", style="bold"))
    t = Table.grid(padding=(0, 3))
    t.add_column(no_wrap=True, min_width=15)
    t.add_column()
    t.add_row("  --config FILE", "Settings file. Default: $COC_CONFIG, then ~/.chain_of_command/config.yaml")
    t.add_row("  --version", "Print the version")
    t.add_row("  -h, --help", "Show this help")
    console.print(t)
    console.print()
    console.print(Text("Examples", style="bold"))
    for ex in ("coc demo", 'coc run "Compare these vendors for our team" --doc a.md --doc b.md',
               "coc show run_5217 --claims"):
        console.print(Text("  " + ex, style="dim"))
    console.print()
    console.print(Text.assemble("Run ", ("coc help <command>", "bold"), " for a command's options. Docs: ", (REPO, "dim")))


class _HelpAction(argparse.Action):
    def __init__(self, option_strings, dest=argparse.SUPPRESS, default=argparse.SUPPRESS, help=None):
        super().__init__(option_strings=option_strings, dest=dest, default=default, nargs=0, help=help)

    def __call__(self, parser, namespace, values, option_string=None):
        _print_help()
        parser.exit()


def _parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="coc", add_help=False, usage="coc [--config FILE] <command> [options]")
    ap.add_argument("-h", "--help", action=_HelpAction)
    ap.add_argument("--config", metavar="FILE")
    ap.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = ap.add_subparsers(dest="cmd", metavar="<command>", prog="coc")

    def command(name: str, examples: list[str], extra: str = "") -> argparse.ArgumentParser:
        epilog = "examples:\n" + "\n".join(f"  {e}" for e in examples)
        return sub.add_parser(name, description=SUMMARY[name] + "." + (f"\n\n{extra}" if extra else ""), epilog=epilog,
                              formatter_class=argparse.RawDescriptionHelpFormatter)

    i = command("init", ["coc init", "coc init --here"],
                "Never overwrites a file. Lists the API keys your models still need.")
    i.add_argument("--here", action="store_true", help="write ./config.yaml instead (then pass --config config.yaml)")

    dr = command("doctor", ["coc doctor", "coc doctor --ping"], "Exits 1 when anything needs fixing.")
    dr.add_argument("--ping", action="store_true", help="also send one tiny request to each model (a fraction of a cent)")

    d = command("demo", ["coc demo", "coc demo --search", "coc demo --answer ''"],
                "A rule-based model plays every agent, so you can see a whole run without keys or cost.")
    d.add_argument("--answer", default="$1,500 per month", metavar="TEXT",
                   help="what the caller answers when the team asks (default: '$1,500 per month'; '' declines)")
    d.add_argument("--search", action="store_true", help="let workers search canned offline web pages")
    d.add_argument("--svg", metavar="PATH", help="also save the output as an SVG image (used for the README)")

    r = command("run", ['coc run "Summarise the risks" --doc notes.md',
                        'coc run "Compare these vendors for our team" --doc a.md --doc b.md',
                        'coc run "Summarise the risks" --doc notes.md --llm demo'],
                "Every factual claim must quote a document. If the team needs something only you know, it asks;\n"
                "leave the prompt (Ctrl+C) to pause and answer later with `coc answer`.")
    r.add_argument("task", help="what you want, in plain words")
    r.add_argument("--doc", action="append", default=[], metavar="FILE", help="a text or Markdown document (repeatable)")
    r.add_argument("--llm", choices=["litellm", "demo"], default="litellm", help=LLM_HELP)

    an = command("answer", ["coc answer run_5217", "coc answer run_5217 --answer ''"])
    an.add_argument("run_id", help="run id, or the first few characters of one")
    an.add_argument("--answer", default=None, metavar="TEXT",
                    help="answer every question with TEXT instead of prompting ('' declines)")
    an.add_argument("--llm", choices=["litellm", "demo"], default="litellm", help=LLM_HELP)

    ls = command("runs", ["coc runs", "coc runs --limit 50", "coc runs delete run_5217", "coc runs prune --older-than 30d"],
                 "With no action, lists runs. `coc help runs delete` and `coc help runs prune` describe the others.")
    ls.add_argument("--limit", type=int, default=20, metavar="N", help="how many runs to list (default 20)")
    runs_sub = ls.add_subparsers(dest="runs_cmd", metavar="[delete | prune]", prog="coc runs")

    def runs_action(name: str, examples: list[str], extra: str) -> argparse.ArgumentParser:
        return runs_sub.add_parser(name, description=SUMMARY[f"runs {name}"] + ".\n\n" + extra,
                                   epilog="examples:\n" + "\n".join(f"  {e}" for e in examples),
                                   formatter_class=argparse.RawDescriptionHelpFormatter)

    rdel = runs_action("delete", ["coc runs delete run_5217", "coc runs delete run_52 run_a8 --yes"],
                       "Removes each run with its event log. A run that is still working is refused.")
    rdel.add_argument("run_ids", nargs="+", metavar="RUN_ID", help="run ids, or the first few characters of each")
    rdel.add_argument("-y", "--yes", action="store_true", help="don't ask for confirmation")

    rpr = runs_action("prune", ["coc runs prune --older-than 30d", "coc runs prune --phase failed,cancelled --dry-run",
                                "coc runs prune --older-than 7d --yes"],
                      "Only finished runs (done, failed, cancelled) are ever pruned; runs waiting for answers stay.\n"
                      "Asks before deleting, then gives the space back to the disk.")
    rpr.add_argument("--older-than", default="0m", metavar="AGE",
                     help="only runs last updated longer ago than this: 90m, 12h, 30d, 8w (default: any age)")
    rpr.add_argument("--phase", default="done,failed,cancelled", metavar="LIST",
                     help="which finished phases to prune (default: done,failed,cancelled)")
    rpr.add_argument("--dry-run", action="store_true", help="list what would be deleted, delete nothing")
    rpr.add_argument("-y", "--yes", action="store_true", help="don't ask for confirmation")

    db = command("db", ["coc db status", "coc db backup ~/coc-backup.db", "coc db vacuum", 'sqlite3 "$(coc db path)"'],
                 "The database is ~/.chain_of_command/runs.db unless db_path or $COC_DB says otherwise.")
    db_sub = db.add_subparsers(dest="db_cmd", metavar="<action>", prog="coc db", required=True)
    db_sub.add_parser("status", description=SUMMARY["db status"] + ".")
    db_sub.add_parser("path", description=SUMMARY["db path"] + ".")
    db_sub.add_parser("vacuum", description=SUMMARY["db vacuum"] + ".")
    bk = db_sub.add_parser("backup", description=SUMMARY["db backup"] + ". Never overwrites a file.")
    bk.add_argument("file", metavar="FILE", help="where to write the copy")

    sh = command("show", ["coc show run_5217", "coc show run_5217 --claims", "coc show run_5217 --trace > trace.jsonl"])
    sh.add_argument("run_id", help="run id, or the first few characters of one")
    sh.add_argument("--claims", action="store_true", help="also list every claim with its evidence and review notes")
    sh.add_argument("--trace", action="store_true", help="also print the raw event log as JSON lines")

    s = command("serve", ["coc serve", "coc --config ~/coc.yaml serve", "coc serve --llm demo"],
                "Speaks MCP over stdio. Point your MCP client at this command; see examples/claude_desktop_config.json.")
    s.add_argument("--llm", choices=["litellm", "demo"], default=None, help=LLM_HELP + " ($COC_LLM also works)")

    e = command("eval", ["coc eval --llm demo --seeds 2", "coc eval --split dev --seeds 1",
                         "coc eval --split injection --arms team,single"],
                "Calls real models many times: start with --seeds 1 and a small split.")
    e.add_argument("--arms", default="team,single,self_consistency,best_of_n,team_no_review", metavar="LIST",
                   help="comma-separated systems to compare (default: %(default)s)")
    e.add_argument("--seeds", type=int, default=3, metavar="N", help="runs per task and arm (default 3)")
    e.add_argument("--tasks", default=None, metavar="FILE", help="JSONL task file (default: the built-in sets)")
    e.add_argument("--split", choices=["smoke", "dev", "test", "injection", "all"], default=None,
                   help="built-in set: smoke (default, 4 tasks), dev or test (trap set v2), injection, all; "
                        "with --tasks, filters that file")
    e.add_argument("--llm", choices=["litellm", "demo"], default="litellm", help=LLM_HELP)
    e.add_argument("--no-judge", action="store_true", help="skip the judge model (quote checks only)")
    e.add_argument("--out", default="eval_results", metavar="DIR", help="where runs.jsonl and report.md go")

    rp = command("report", ["coc report eval_results/runs.jsonl > report.md"])
    rp.add_argument("runs", metavar="RUNS_JSONL", help="the runs.jsonl an eval wrote")
    return ap


def _settings(path: str | None) -> Settings:
    from pydantic import ValidationError
    import yaml

    src = Settings.source(path)
    try:
        return Settings.load(path)
    except FileNotFoundError:
        raise CliError(f"config file not found: {src}", "Create one with `coc init`, or check the --config path.")
    except yaml.YAMLError as e:
        mark = getattr(e, "problem_mark", None)
        where = f" (line {mark.line + 1})" if mark is not None else ""
        raise CliError(f"{src} is not valid YAML{where}: {getattr(e, 'problem', None) or e}",
                       "Compare it with the file `coc init --here` writes.")
    except ValidationError as e:
        problems = "; ".join(f"{'.'.join(map(str, err['loc']))}: {err['msg']}" for err in e.errors()[:3])
        raise CliError(f"{src}: {problems}", "Run `coc doctor` to check the whole config.")


def _model(name: str, settings: Settings):
    try:
        return _llm(name, settings)
    except RuntimeError as e:  # LiteLLM missing
        raise CliError(str(e).split(". Run:")[0], "pip install 'chain-of-command[llm]', or try it offline with --llm demo")
    except ValueError as e:  # an unknown name in $COC_LLM
        raise CliError(str(e))


def _search(settings: Settings):
    from .search import make_search

    try:
        return make_search(settings.search)
    except ValueError as e:  # provider set, key missing
        raise CliError(str(e), "Set the key, or turn search off with `search: {provider: none}` in your config.")


def _read_docs(paths: list[str]) -> list[Document]:
    docs = []
    for raw in paths:
        p = Path(raw).expanduser()
        if not p.is_file():
            raise CliError(f"document not found: {raw}" if not p.exists() else f"not a file: {raw}")
        text = p.read_text(encoding="utf-8", errors="replace")
        if not text.strip():
            raise CliError(f"document is empty: {raw}")
        doc_id = p.stem
        n = 2
        while any(d.id == doc_id for d in docs):  # two files with the same name in different folders
            doc_id, n = f"{p.stem}-{n}", n + 1
        docs.append(Document(id=doc_id, title=p.name, text=text))
    return docs


def main(argv: list[str] | None = None) -> None:
    argv = sys.argv[1:] if argv is None else list(argv)
    for stream in (sys.stdout, sys.stderr):  # a console that cannot show a symbol must not crash the run
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    if argv[:1] == ["help"]:  # `coc help` and `coc help run`
        argv = argv[1:] + ["--help"] if len(argv) > 1 else ["--help"]
    if not argv or argv in (["-h"], ["--help"]):
        return _print_help()
    args = _parser().parse_args(argv)
    if args.cmd is None:
        return _print_help()
    try:
        _dispatch(args)
    except CliError as e:
        raise SystemExit(f"coc: error: {e}" + (f"\n  {e.hint}" if e.hint else ""))
    except KeyboardInterrupt:
        raise SystemExit("\nStopped. The run is kept, marked failed; see `coc runs`.")


def _dispatch(args) -> None:
    if args.cmd == "init":
        return _init(args)
    if args.cmd == "doctor":
        return _doctor(args)
    settings = _settings(args.config)

    if args.cmd == "runs":
        {"delete": _runs_delete, "prune": _runs_prune}.get(args.runs_cmd, _runs)(args, settings)
    elif args.cmd == "db":
        _db(args, settings)
    elif args.cmd == "show":
        from .console import replay

        store = _store(settings, retention=False)
        run_id = _find_run(store, args.run_id)
        replay(_console(), Orchestrator(_llm("demo", settings), settings, store), run_id, claims=args.claims)
        if args.trace:
            for ev in store.events(run_id, limit=1_000_000):
                print(json.dumps(ev, ensure_ascii=False))
    elif args.cmd == "answer":
        from .console import resume

        store = _store(settings)
        run_id = _find_run(store, args.run_id)
        orch = Orchestrator(_model(args.llm, settings), settings, store, search=_search(settings))
        label = "offline demo model" if args.llm == "demo" else _model_label(settings)
        try:
            st = asyncio.run(resume(_console(), orch, run_id, model=label, auto_answer=args.answer))
        except ValueError as e:
            raise CliError(str(e), f"See it with `coc show {run_id}`.")
        if st.phase == RunPhase.FAILED:
            raise SystemExit(1)
    elif args.cmd == "serve":
        from .server import main as serve

        _model(args.llm or os.environ.get("COC_LLM", "litellm"), settings)  # fail here with a hint, not inside the server
        _search(settings)
        _store(settings)  # applies retention, and refuses a database from a newer version
        serve(args.config, args.llm)
    elif args.cmd == "demo":
        from .demo import DemoLLM, demo_search

        from .console import watch

        orch = Orchestrator(DemoLLM(), settings, RunStore(":memory:"), search=demo_search() if args.search else None)
        console = _console(args.svg)
        label = "offline demo model (rule-based, no API key)" + (" · canned web search" if args.search else "")
        asyncio.run(watch(console, orch, DEMO_TASK, DEMO_DOCS, model=label, auto_answer=args.answer))
        if args.svg:
            Path(args.svg).parent.mkdir(parents=True, exist_ok=True)
            console.save_svg(args.svg, title="coc demo" + (" --search" if args.search else ""))
            print(f"Saved {args.svg}")
    elif args.cmd == "run":
        from .console import watch

        task = " ".join(args.task.split())
        if not task:
            raise CliError("the task is empty", 'Say what you want, e.g. coc run "Summarise the risks" --doc notes.md')
        docs = _read_docs(args.doc)
        orch = Orchestrator(_model(args.llm, settings), settings, _store(settings), search=_search(settings))
        label = "offline demo model" if args.llm == "demo" else _model_label(settings)
        st = asyncio.run(watch(_console(), orch, task, docs, model=label))
        if st.phase == RunPhase.FAILED:  # the panel already says why; scripts need the exit code
            raise SystemExit(1)
    elif args.cmd == "eval":
        from .eval.report import write_report
        from .eval.runner import run_eval, save_records

        arms = [a.strip() for a in args.arms.split(",") if a.strip()]
        if args.seeds < 1:
            raise CliError("--seeds must be at least 1")
        if args.tasks and not Path(args.tasks).is_file():
            raise CliError(f"task file not found: {args.tasks}")
        try:
            records = run_eval(_model(args.llm, settings), settings, arms, args.seeds, args.tasks,
                               use_judge=not args.no_judge, split=args.split)
        except ValueError as e:  # an unknown arm or an invalid task file
            raise CliError(str(e))
        save_records(records, args.out)
        note = "Generated with the offline demo model: numbers show the harness works, not real model behaviour." if args.llm == "demo" else ""
        p = write_report(records, args.out, note=note)
        print(f"\nWrote {p}")
    elif args.cmd == "report":
        from .eval.report import load_records, render

        if not Path(args.runs).is_file():
            raise CliError(f"file not found: {args.runs}", "Pass the runs.jsonl that `coc eval` wrote (eval_results/runs.jsonl by default).")
        print(render(load_records(args.runs)))


if __name__ == "__main__":
    main()
