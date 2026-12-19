"""Command line: `coc help` lists every command.

Startup is kept short: this module imports only the standard library at load time, and each command imports what
it needs (the orchestrator, rich, pydantic, LiteLLM) when it runs.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

from . import __version__

EXIT_OK, EXIT_ERROR, EXIT_USAGE, EXIT_NEEDS_INPUT, EXIT_INTERRUPTED = 0, 1, 2, 3, 130
REPO = "https://github.com/dhruv-socials/Chain-Of-Commands"
ISSUES = REPO + "/issues"
TEAM_ROLES = ("commander", "worker", "reviewer", "assembler")
ROLES = TEAM_ROLES + ("judge",)
PHASES = ("planning", "working", "needs_input", "assembling", "done", "failed", "cancelled")

DEMO_TASK = "Compare these two hosting vendors for our team, including uptime guarantees, and recommend one within our budget."
_DEMO_DOCS = [
    dict(id="northwind", title="Northwind Cloud fact sheet",
         text="Northwind Cloud charges $40 per user per month on the standard plan. Northwind Cloud is SOC 2 Type II certified. Northwind Cloud offers 24/7 chat support."),
    dict(id="bluepeak", title="BluePeak Hosting fact sheet",
         text="BluePeak Hosting charges $35 per user per month on the standard plan. BluePeak Hosting holds ISO 27001 certification. BluePeak Hosting phone support runs on weekdays only."),
]

# Options that apply to every command (set in `main`).
OPTS: dict[str, bool] = {"no_input": False, "no_color": False, "debug": False}


def demo_docs():
    from .models import Document

    return [Document(**d) for d in _DEMO_DOCS]


def __getattr__(name: str):  # DEMO_DOCS without importing the models at startup
    if name == "DEMO_DOCS":
        return demo_docs()
    raise AttributeError(name)


class CliError(Exception):
    """A mistake the user can fix: shown as one line and a hint, never as a traceback."""

    def __init__(self, message: str, hint: str | None = None):
        super().__init__(message)
        self.hint = hint


# ---------------------------------------------------------------------------------------------------- small helpers

def _llm(name: str, settings):
    from .llm import make_llm

    return make_llm(name, settings)


def _model_label(settings) -> str:
    m = settings.models
    return f"workers {m.worker} · reviewer {m.reviewer}"


def _console(svg: str | None = None, *, stderr: bool = False):
    """A rich console. Colour follows NO_COLOR, FORCE_COLOR and TERM=dumb (rich reads them), --no-color, and is off
    when the output is not a terminal."""
    from rich.console import Console

    no_color = True if OPTS["no_color"] else None
    return Console(record=True, width=100, no_color=no_color) if svg else Console(stderr=stderr, no_color=no_color)


def _note(text: str) -> None:
    """A message for the person, not data: goes to stderr, so `coc ... > file` and pipes get only the data."""
    print(text, file=sys.stderr)


def _print_json(data: Any) -> None:
    print(json.dumps(data, indent=2, ensure_ascii=False, default=str))


def _jsonl(obj: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False, default=str) + "\n")
    sys.stdout.flush()


def _write_output(text: str, path: str | None, force: bool = False) -> None:
    """Print, or write to a file as UTF-8 (PowerShell 5's `>` would write UTF-16). Never overwrites without --force."""
    if not text.endswith("\n"):
        text += "\n"
    if path in (None, "-"):
        sys.stdout.write(text)
        return
    dest = Path(path).expanduser()
    if dest.exists() and not force:
        raise CliError(f"{dest} already exists", "Choose a new name, or add --force to overwrite it.")
    if not dest.parent.is_dir():
        raise CliError(f"folder not found: {dest.parent}")
    dest.write_text(text, encoding="utf-8", newline="")
    _note(f"Wrote {dest}")


def _orch(settings, store, llm=None, search=None):
    from .orchestrator import Orchestrator

    return Orchestrator(llm or _llm("demo", settings), settings, store, search=search)


def _reap(store, settings) -> None:
    """Mark runs whose process died as failed. The orchestrator is loaded only when there is such a run."""
    if store.stale_runs(settings.runs.stale_after_s):
        _orch(settings, store).reap_stale()


def _find_run(store, ref: str) -> str:
    """A run id, or a unique prefix of one (ids are long; the first few characters are enough)."""
    if store.load(ref) is not None:
        return ref
    hits = [r["id"] for r in store.list_runs(limit=1_000_000) if r["id"].startswith(ref)]
    if len(hits) == 1:
        return hits[0]
    if not hits:
        raise CliError(f"no run matches {ref!r}", "List runs with `coc runs`.")
    raise CliError(f"{len(hits)} runs start with {ref!r}", "Type more of the id.")


def _pick_run(store, ref: str | None, last: bool, phases: tuple[str, ...] | None = None, what: str = "run") -> str:
    """The run named by an id (or prefix), or with --last the most recently updated one (in `phases`)."""
    if ref and last:
        raise CliError("give a run id or --last, not both")
    if last:
        rows = store.list_runs(limit=1, phases=phases)
        if not rows:
            raise CliError(f"no {what} found", "List runs with `coc runs`.")
        return rows[0]["id"]
    if not ref:
        raise CliError("which run?", "Give a run id (the first few characters are enough), or --last for the latest.")
    return _find_run(store, ref)


def _when(ts: float) -> str:
    import datetime as dt

    return dt.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")


def _size(n: float) -> str:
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


def _phases(text: str) -> tuple[str, ...]:
    phases = tuple(p.strip() for p in text.split(",") if p.strip())
    wrong = [p for p in phases if p not in PHASES]
    if wrong or not phases:
        raise CliError(f"unknown phase {', '.join(wrong) or '(none)'}", f"Phases: {', '.join(PHASES)}.")
    return phases


def _confirm(question: str, yes: bool) -> bool:
    """Ask before deleting, as `docker prune` does. Refuses, rather than hang or assume, when nobody can answer."""
    if yes:
        return True
    if OPTS["no_input"]:
        raise CliError("not deleting without confirmation", "--no-input is set: add --yes to delete.")
    if not sys.stdin.isatty():
        raise CliError("not deleting without confirmation", "Add --yes to delete when not running in a terminal.")
    try:
        return input(f"{question} [y/N] ").strip().lower() in ("y", "yes")
    except EOFError:
        return False


def _exit_for(st) -> None:
    """Exit codes for scripts: 0 done, 1 failed or cancelled, 3 waiting for answers."""
    phase = st.phase.value
    if phase in ("failed", "cancelled"):
        raise SystemExit(EXIT_ERROR)
    if phase == "needs_input":
        raise SystemExit(EXIT_NEEDS_INPUT)


# ---------------------------------------------------------------------------------------------------- settings

def _model_overrides(specs: list[str]) -> list[str]:
    """--model ROLE=MODEL, or --model MODEL for every role of the team (not the judge)."""
    out = []
    for spec in specs:
        role, sep, model = spec.partition("=")
        if sep and role in ROLES and model.strip():
            out.append(f"models.{role}={model.strip()}")
        elif sep and "/" not in role:
            raise CliError(f"unknown role {role!r} in --model {spec}", f"Roles: {', '.join(ROLES)}.")
        else:
            out += [f"models.{r}={spec.strip()}" for r in TEAM_ROLES]
    return out


def _settings(args):
    import yaml
    from pydantic import ValidationError

    from .config import Settings

    src = Settings.source(args.config)
    try:
        settings = Settings.load(args.config)
    except FileNotFoundError:
        raise CliError(f"config file not found: {src}", "Create one with `coc init`, or check the --config path.")
    except yaml.YAMLError as e:
        mark = getattr(e, "problem_mark", None)
        where = f" (line {mark.line + 1})" if mark is not None else ""
        raise CliError(f"{src} is not valid YAML{where}: {getattr(e, 'problem', None) or e}",
                       "Compare it with the file `coc init --here` writes.")
    except ValidationError as e:
        raise CliError(f"{src}: {_problems(e)}", "Run `coc doctor` to check the whole config.")
    overrides = list(getattr(args, "overrides", None) or []) + _model_overrides(getattr(args, "model", None) or [])
    if overrides:
        try:
            settings = settings.with_overrides(overrides)
        except ValidationError as e:
            raise CliError(f"override: {_problems(e)}", "Check the value's type with `coc config show`.")
        except ValueError as e:
            raise CliError(str(e), "See every key and its current value with `coc config show`.")
    return settings


def _problems(e) -> str:
    return "; ".join(f"{'.'.join(map(str, err['loc']))}: {err['msg']}" for err in e.errors()[:3])


def _model(name: str, settings):
    try:
        return _llm(name, settings)
    except RuntimeError as e:  # LiteLLM missing
        raise CliError(str(e).split(". Run:")[0], "pip install 'chain-of-command[llm]', or try it offline with --llm demo")
    except ValueError as e:  # an unknown name in $COC_LLM
        raise CliError(str(e))


def _search(settings):
    from .search import make_search

    try:
        return make_search(settings.search)
    except ValueError as e:  # provider set, key missing
        raise CliError(str(e), "Set the key, or turn search off with `search: {provider: none}` in your config.")


def _store(settings, *, retention: bool = True):
    """Open the run database. Applies `runs.retention_days` when it is set (off by default)."""
    from .store import RunStore, SchemaTooNew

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
            _note(f"Removed {len(old)} finished run{'s' * (len(old) != 1)} older than {days} days (runs.retention_days).")
    return store


def _read_docs(specs: list[str]):
    from .documents import DocumentError, read_documents

    try:
        docs, skipped = read_documents(specs)
    except DocumentError as e:
        raise CliError(str(e), e.hint)
    if skipped:
        _note(f"Skipped {skipped} file{'s' * (skipped != 1)} of unsupported types in the folders given.")
    return docs


# ---------------------------------------------------------------------------------------------------- tables

def _checks_table(console, checks) -> None:
    from rich.table import Table
    from rich.text import Text

    from .style import symbols_for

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


# ---------------------------------------------------------------------------------------------------- commands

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
    import asyncio

    from .doctor import ping, run_checks

    settings, checks = run_checks(args.config, args.overrides)
    ready = settings is not None and not any(c.status == "fail" for c in checks)
    if args.ping and ready:
        checks += asyncio.run(ping(settings))
    failed = sum(c.status == "fail" for c in checks)
    if args.json:
        _print_json({"ready": not failed, "checks": [vars(c) for c in checks]})
    else:
        console = _console()
        _checks_table(console, checks)
        if args.ping and not ready:
            console.print("[dim]Skipped --ping: fix the problems above first.[/]")
        console.print("\n" + (f"[bold red]{failed} problem{'s' * (failed != 1)}[/]" if failed else "[green]Ready.[/]"))
    if failed:
        raise SystemExit(EXIT_ERROR)


def _runs(args, settings) -> None:
    from rich.table import Table
    from rich.text import Text

    phases = _phases(args.phase) if args.phase else None
    store = _store(settings)
    _reap(store, settings)  # a run whose process died shows as failed
    rows = store.list_runs(limit=args.limit, phases=phases, search=args.search)
    if args.quiet:
        for r in rows:
            print(r["id"])
        return
    if args.json:
        return _print_json({"runs": rows})
    console = _console()
    if not rows:
        filtered = phases or args.search
        console.print("No runs match." if filtered else "No runs yet. Try `coc run \"...\" --doc file.md`.")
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


def _runs_delete(args, settings) -> None:
    from .store import EXECUTING

    console = _console()
    store = _store(settings, retention=False)
    _reap(store, settings)
    ids = list(dict.fromkeys(_find_run(store, ref) for ref in args.run_ids))
    rows = store.run_rows(ids)
    busy = [r["id"] for r in rows if r["phase"] in EXECUTING]
    if busy:
        raise CliError(f"{', '.join(busy)} {'is' if len(busy) == 1 else 'are'} still working",
                       "Stop it first with `coc cancel`, or wait until it finishes.")
    _run_table(console, rows)
    n = len(rows)
    if not _confirm(f"Delete {n} run{'s' * (n != 1)}?", args.yes):
        console.print("Nothing deleted.")
        return
    before = store.size()
    store.delete_runs(ids)
    store.vacuum()
    console.print(f"Deleted {n} run{'s' * (n != 1)}, reclaimed {_size(max(0, before - store.size()))}.")


def _runs_prune(args, settings) -> None:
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
    _reap(store, settings)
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


def _db(args, settings) -> None:
    from rich.table import Table
    from rich.text import Text

    if args.db_cmd == "path":
        print(settings.database())  # plain print: scripts read this
        return
    store = _store(settings, retention=False)
    if args.db_cmd == "status":
        s = store.stats()
        days = settings.runs.retention_days
        if args.json:
            return _print_json({**s, "retention_days": days})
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
        t.add_row("Retention", f"finished runs are deleted after {days} days" if days else "keep every run (runs.retention_days unset)")
        _console().print(t)
    elif args.db_cmd == "vacuum":
        before = store.size()
        store.vacuum()
        _console().print(f"{_size(before)} -> {_size(store.size())}")
    elif args.db_cmd == "backup":
        dest = Path(args.file).expanduser()
        if dest.exists():
            raise CliError(f"{dest} already exists", "Choose a new file name; a backup never overwrites.")
        if not dest.parent.is_dir():
            raise CliError(f"folder not found: {dest.parent}")
        store.backup(str(dest))
        n = store.stats()["runs"]
        _console().print(Text(f"Backed up {n} run{'s' * (n != 1)} to {dest} ({_size(dest.stat().st_size)})."))


def _show(args, settings) -> None:
    store = _store(settings, retention=False)
    run_id = _pick_run(store, args.run_id, args.last)
    if args.output and not (args.answer or args.json or args.trace):
        raise CliError("-o needs --answer, --json or --trace", "Say what to write, e.g. coc show RUN --answer -o answer.md")
    orch = _orch(settings, store)
    st = orch.state(run_id)
    if args.answer:
        if st.result is None:
            hint = (f"Answer its questions with `coc answer {run_id}`." if st.phase.value == "needs_input"
                    else f"See what happened with `coc show {run_id}`.")
            raise CliError(f"{run_id} has no answer: it is {st.phase.value}", hint)
        return _write_output(st.result.answer, args.output, args.force)
    if args.json:
        from .payloads import claims_payload, result_payload

        data = {**result_payload(st), "task": st.task, "claims": claims_payload(st)["claims"]}
        return _write_output(json.dumps(data, indent=2, ensure_ascii=False, default=str), args.output, args.force)
    events = store.events(run_id, limit=1_000_000) if args.trace else []
    if args.output:  # only the trace goes to the file
        return _write_output("\n".join(json.dumps(ev, ensure_ascii=False) for ev in events), args.output, args.force)
    from .console import replay

    replay(_console(), orch, run_id, claims=args.claims)
    for ev in events:
        print(json.dumps(ev, ensure_ascii=False))


def _read_task(args) -> str:
    if args.task_file:
        if args.task:
            raise CliError("give the task as text or with --task-file, not both")
        p = Path(args.task_file).expanduser()
        if not p.is_file():
            raise CliError(f"task file not found: {args.task_file}")
        task = p.read_text(encoding="utf-8", errors="replace")
    elif args.task == "-":
        if "-" in args.doc:
            raise CliError("stdin can hold the task or a document, not both",
                           "Put the document in a file, or give the task as text.")
        task = sys.stdin.read()
    elif args.task is None:
        raise CliError("no task given", 'Say what you want, e.g. coc run "Summarise the risks" --doc notes.md')
    else:
        task = args.task
    task = " ".join(task.split())
    if not task:
        raise CliError("the task is empty", 'Say what you want, e.g. coc run "Summarise the risks" --doc notes.md')
    return task


def _run(args, settings) -> None:
    import asyncio

    task = _read_task(args)
    docs = _read_docs(args.doc)
    orch = _orch(settings, _store(settings), _model(args.llm, settings), _search(settings))
    if args.json:
        from .console import stream_json

        st = asyncio.run(stream_json(orch, _jsonl, run_id=orch.create(task, docs), auto_answer=args.answer))
    else:
        from .console import watch

        label = "offline demo model" if args.llm == "demo" else _model_label(settings)
        st = asyncio.run(watch(_console(), orch, task, docs, model=label, auto_answer=args.answer,
                               no_input=OPTS["no_input"]))
    _exit_for(st)


def _answer(args, settings) -> None:
    import asyncio

    store = _store(settings)
    run_id = _pick_run(store, args.run_id, args.last, phases=("needs_input",), what="run waiting for answers")
    orch = _orch(settings, store, _model(args.llm, settings), _search(settings))
    if args.json:
        from .console import stream_json

        st = orch.state(run_id)
        if st.phase.value != "needs_input":
            raise CliError(f"run {run_id} is {st.phase.value}, not waiting for answers", f"See it with `coc show {run_id}`.")
        if args.answer is None:
            raise CliError("--json needs --answer TEXT", "Nobody can type answers in JSON mode: pass them with --answer.")
        answers = {qid: args.answer or None for qid in st.pending_question_ids}
        st = asyncio.run(stream_json(orch, _jsonl, run_id=run_id, answers=answers, auto_answer=args.answer,
                                     skip_history=True))
    else:
        from .console import resume

        label = "offline demo model" if args.llm == "demo" else _model_label(settings)
        try:
            st = asyncio.run(resume(_console(), orch, run_id, model=label, auto_answer=args.answer,
                                    no_input=OPTS["no_input"]))
        except ValueError as e:
            raise CliError(str(e), f"See it with `coc show {run_id}`.")
    _exit_for(st)


def _cancel(args, settings) -> None:
    from .store import EXECUTING, FINISHED

    store = _store(settings, retention=False)
    _reap(store, settings)
    if args.last and args.run_ids:
        raise CliError("give run ids or --last, not both")
    if args.last:
        ids = [_pick_run(store, None, True, phases=EXECUTING + ("needs_input",), what="unfinished run")]
    elif args.run_ids:
        ids = list(dict.fromkeys(_find_run(store, ref) for ref in args.run_ids))
    else:
        raise CliError("which run?", "Give a run id, or --last for the latest unfinished run.")
    for rid in ids:
        phase = store.phase(rid)
        if phase in FINISHED:
            raise CliError(f"{rid} is already {phase}", "Only runs that are working or waiting for answers can be cancelled.")
    orch = _orch(settings, store)
    for rid in ids:
        orch.cancel(rid)
        print(f"Cancelled {rid}.")


def _models(args, settings) -> None:
    from rich.table import Table
    from rich.text import Text

    from .doctor import NO_KEY, PROVIDER_KEYS, _provider

    rows = []
    for role in ROLES:
        model = getattr(settings.models, role)
        provider = _provider(model)
        envs = PROVIDER_KEYS.get(provider, ())
        if provider in NO_KEY:
            key = "local"
        elif not envs:
            key = "unknown"
        else:
            key = "set" if any(os.environ.get(e, "").strip() for e in envs) else "missing"
        rows.append({"role": role, "model": model, "provider": provider, "key": key, "key_env": list(envs),
                     "used_for": "evaluation only" if role == "judge" else "every run"})
    if args.json:
        return _print_json({"models": rows})
    t = Table()
    t.add_column("Role", no_wrap=True)
    t.add_column("Model", no_wrap=True)
    t.add_column("Key", overflow="fold")
    look = {"set": ("set", "green"), "local": ("not needed (local)", "green"), "unknown": ("unknown provider", "yellow")}
    for r in rows:
        text, style = look.get(r["key"], (f"missing: set {' or '.join(r['key_env'])}", "red"))
        if r["role"] == "judge" and r["key"] == "missing":
            style = "yellow"
        t.add_row(r["role"] + (" (eval)" if r["role"] == "judge" else ""), Text(r["model"]), Text(text, style=style))
    _console().print(t)


def _usage(args, settings) -> None:
    import datetime as dt
    import time

    from rich.table import Table

    since = time.time() - _parse_age(args.since) if args.since else 0.0
    rows = _store(settings).usage_rows(since)
    keys = ("input_tokens", "output_tokens", "calls", "cost_usd")
    total = {k: 0 for k in keys}
    by_role: dict[str, dict[str, float]] = {}
    by_day: dict[str, dict[str, float]] = {}
    for r in rows:
        day = by_day.setdefault(dt.date.fromtimestamp(r["updated"]).isoformat(), {"runs": 0, **{k: 0 for k in keys}})
        day["runs"] += 1
        for k in keys:
            total[k] += r["usage"].get(k, 0) or 0
            day[k] += r["usage"].get(k, 0) or 0
        for role, u in r["by_role"].items():
            acc = by_role.setdefault(role, {k: 0 for k in keys})
            for k in keys:
                acc[k] += u.get(k, 0) or 0
    data = {"since": dt.datetime.fromtimestamp(since).isoformat(timespec="minutes") if since else None,
            "runs": len(rows), **total, "cost_usd": round(total["cost_usd"], 4), "by_role": by_role,
            "by_day": [{"day": d, **v} for d, v in sorted(by_day.items())]}
    if args.json:
        return _print_json(data)
    console = _console()
    if not rows:
        console.print("No runs" + (f" in the last {args.since}." if args.since else " yet."))
        return

    def tok(u) -> str:
        return f"{int(u['input_tokens'] + u['output_tokens']):,}"

    def cost(u) -> str:
        return f"${u['cost_usd']:.4f}" if u["cost_usd"] else "-"

    head = f"{len(rows)} run{'s' * (len(rows) != 1)}" + (f" in the last {args.since}" if args.since else "")
    console.print(f"[bold]{head}[/]: {tok(total)} tokens, {int(total['calls'])} model calls, {cost(total)}")
    for title, groups in (("By role", sorted(by_role.items())), ("By day", sorted(by_day.items()))):
        t = Table(title=title, title_justify="left")
        t.add_column(title.split()[-1].capitalize(), no_wrap=True)
        t.add_column("Tokens", justify="right")
        t.add_column("Calls", justify="right")
        t.add_column("Cost", justify="right")
        for name, u in groups:
            t.add_row(name, tok(u), str(int(u["calls"])), cost(u))
        console.print(t)
    console.print("[dim]Cost is what LiteLLM reports; local models and the demo model cost nothing.[/]")


def _config(args, settings) -> None:
    from .config import Settings

    src = Settings.source(args.config)
    if args.config_cmd == "path":
        print(src if src else "none (using the defaults)")
        return
    data = settings.model_dump(mode="json")
    if args.json:
        return _print_json({"source": str(src) if src else None, "overrides": args.overrides, "settings": data})
    import yaml

    print(f"# Effective settings. Source: {src or 'none (defaults)'}"
          + (f"; overrides: {', '.join(args.overrides)}" if args.overrides else ""))
    print(f"# Run database: {settings.database()}")
    print(yaml.safe_dump(data, sort_keys=False, allow_unicode=True), end="")


def _versions() -> dict[str, Any]:
    import platform
    from importlib.metadata import PackageNotFoundError, version

    def v(name: str) -> str | None:
        try:
            return version(name)
        except PackageNotFoundError:
            return None

    return {"coc": __version__, "python": platform.python_version(), "platform": platform.platform(),
            "executable": sys.executable,
            "packages": {p: v(p) for p in ("mcp", "litellm", "pydantic", "rich", "pyyaml", "pypdf", "python-docx")}}


def _version(args) -> None:
    from .config import Settings, coc_home

    info = _versions()
    src = Settings.source(args.config)
    info["paths"] = {"home": str(coc_home()), "config": str(src) if src else None}
    try:
        info["paths"]["database"] = _settings(args).database()
    except CliError as e:
        info["paths"]["database"] = f"unknown ({e})"
    if args.json:
        return _print_json(info)
    print(f"coc {info['coc']}")
    print(f"python {info['python']} ({info['executable']})")
    print(f"platform {info['platform']}")
    for name, ver in info["packages"].items():
        print(f"{name} {ver or '(not installed)'}")
    for name, path in info["paths"].items():
        print(f"{name}: {path or 'none'}")


def _completion(args) -> None:
    from .completion import script

    sys.stdout.write(script(args.shell))


def _complete(argv: list[str]) -> None:
    """Hidden `coc __complete --cur=TEXT WORDS...`: the completion candidates, one per line (see completion.py)."""
    from .completion import candidates

    cur = ""
    if argv and argv[0].startswith("--cur="):
        cur, argv = argv[0][len("--cur="):], argv[1:]

    def run_ids() -> list[str]:
        try:
            from .config import Settings
            from .store import RunStore

            path = Settings.load(None).database()
            return [r["id"] for r in RunStore(path).list_runs(limit=50)] if os.path.exists(path) else []
        except Exception:  # completion must never print an error into the prompt
            return []

    commands = [c for _, cmds in COMMANDS for c, _ in cmds]
    for c in candidates(_parser(), argv, cur, run_ids, commands):
        print(c)


# ---------------------------------------------------------------------------------------------------- help

# (group, [(command, one-line summary)]), in the order a new user meets them.
COMMANDS = [
    ("Get started", [("init", "Write a starter config to ~/.chain_of_command/config.yaml"),
                     ("doctor", "Check the config, API keys, web search and the run database"),
                     ("demo", "Watch a full run offline, with no API key")]),
    ("Run tasks", [("run", "Run a task on your documents"),
                   ("answer", "Answer a paused run's questions and let it finish"),
                   ("cancel", "Stop a run that is working or waiting for answers")]),
    ("Manage runs", [("runs", "List and find runs"),
                     ("show", "Replay a run, or export its answer, claims and trace"),
                     ("runs delete", "Delete runs by id"),
                     ("runs prune", "Delete finished runs older than a given age")]),
    ("Database", [("db status", "Where runs are stored, how much space they take, counts by phase"),
                  ("db backup", "Copy the database to a file, safely, even while a run is going"),
                  ("db vacuum", "Give the space of deleted runs back to the disk"),
                  ("db path", "Print the database path (for scripts)")]),
    ("Models, settings and shell", [("models", "The model each role uses, and whether its API key is set"),
                                    ("usage", "Tokens and cost of your runs, by role and by day"),
                                    ("config show", "Print the settings in use, every default filled in"),
                                    ("config path", "Print which config file is in use"),
                                    ("completion", "Print a shell completion script: bash, zsh, fish, powershell"),
                                    ("version", "Versions and paths, for bug reports")]),
    ("Connect and measure", [("serve", "Start the MCP server for Claude Desktop and other MCP clients"),
                             ("eval", "Compare the team with single-agent baselines on test tasks"),
                             ("report", "Rebuild an evaluation report from runs.jsonl")]),
]
SUMMARY = {cmd: text for _, cmds in COMMANDS for cmd, text in cmds}
SUMMARY["db"] = "Look after the run database: status, backup, vacuum, path"
SUMMARY["config"] = "See the settings in use: show, path"
LLM_HELP = "litellm = the models in your config (default); demo = the offline rule-based model"
GLOBAL_OPTIONS = [
    ("--config FILE", "Settings file. Default: $COC_CONFIG, then ~/.chain_of_command/config.yaml"),
    ("-c, --set KEY=VALUE", "Override one setting for this command, e.g. -c budget.max_workers=3 (repeatable)"),
    ("--no-color", "No colour (also: NO_COLOR=1; colour is off when output is not a terminal)"),
    ("--no-input", "Never prompt: questions pause the run (exit 3), deleting needs --yes"),
    ("--debug", "Show the full traceback when something unexpected fails"),
    ("--version", "Print the version"),
    ("-h, --help", "Show this help"),
]
EXIT_CODES = [("0", "done"), ("1", "error, or the run failed or was cancelled"), ("2", "wrong usage (a typo, a missing argument)"),
              ("3", "waiting for your answers (answer with `coc answer`)"), ("130", "stopped with Ctrl+C")]
ENVIRONMENT = [("COC_HOME", "Folder for the config, runs and logs (default ~/.chain_of_command)"),
               ("COC_CONFIG", "Settings file, like --config"),
               ("COC_DB", "Run database file (default <COC_HOME>/runs.db)"),
               ("NO_COLOR", "Set to anything to turn colour off")]


def _print_help() -> None:
    from rich.table import Table
    from rich.text import Text

    from .style import ACCENT

    console = _console()

    def grid(rows, width: int, style: str | None = None) -> None:
        t = Table.grid(padding=(0, 3))
        t.add_column(no_wrap=True, style=style, min_width=width)
        t.add_column()
        for a, b in rows:
            t.add_row("  " + a, b)
        console.print(t)
        console.print()

    console.print(Text.assemble(("Chain of Command", f"bold {ACCENT}"), (f" {__version__}", "dim")))
    console.print("A team of AI agents that answers from your documents, checks every claim against its source, "
                  "and asks you instead of guessing.\n")
    console.print(Text.assemble(("Usage: ", "bold"), "coc [global options] <command> [options]\n"))
    for group, cmds in COMMANDS:
        console.print(Text(group, style="bold"))
        grid(cmds, 13, ACCENT)
    console.print(Text("Global options", style="bold"))
    grid(GLOBAL_OPTIONS, 21)
    console.print(Text("Environment", style="bold"))
    grid(ENVIRONMENT, 21)
    console.print(Text("Exit codes", style="bold"))
    grid(EXIT_CODES, 5)
    console.print(Text("Examples", style="bold"))
    for ex in ("coc demo", 'coc run "Compare these vendors for our team" --doc a.md --doc b.md',
               "coc show --last --answer -o answer.md", "coc runs -q --phase needs_input"):
        console.print(Text("  " + ex, style="dim"))
    console.print()
    console.print(Text.assemble("Run ", ("coc help <command>", "bold"), " for a command's options. Docs: ", (REPO, "dim")))


class _HelpAction(argparse.Action):
    def __init__(self, option_strings, dest=argparse.SUPPRESS, default=argparse.SUPPRESS, help=None):
        super().__init__(option_strings=option_strings, dest=dest, default=default, nargs=0, help=help)

    def __call__(self, parser, namespace, values, option_string=None):
        _print_help()
        parser.exit()


def _all_options(parser: argparse.ArgumentParser) -> list[str]:
    out = list(parser._option_string_actions)
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for p in action.choices.values():
                out += _all_options(p)
    return out


class _Parser(argparse.ArgumentParser):
    """argparse with our error style: `coc: error:` plus a hint, and a suggestion for a mistyped name."""

    def error(self, message: str):
        import difflib
        import re

        where = self.prog.replace("coc", "coc help", 1)
        hint = f"See `{where}`."
        m = re.search(r"invalid choice: '?([^',)]*)'? \(choose from (.+)\)", message)
        if m:
            bad = m.group(1)
            choices = [c.strip(" '\"") for c in m.group(2).split(",")]
            close = difflib.get_close_matches(bad, choices, n=1, cutoff=0.5)
            arg = message.split(":", 1)[0].removeprefix("argument ")
            if arg.startswith(("<", "[")):  # a command or a sub-action
                message = f"unknown {'command' if self.prog == 'coc' else 'action'} {bad!r}"
                hint = f"Did you mean {close[0]!r}?" if close else (
                    "Run `coc help` to see every command." if self.prog == "coc" else f"Choose from: {', '.join(choices)}.")
            else:
                message = f"{arg}: {bad!r} is not one of {', '.join(choices)}"
                hint = f"Did you mean {close[0]!r}?" if close else hint
        elif message.startswith("unrecognized arguments:"):
            first = message.split(":", 1)[1].split()[0]
            if first.startswith("-"):
                close = difflib.get_close_matches(first.split("=")[0], sorted(set(_all_options(self))), n=1, cutoff=0.6)
                if close:
                    hint = f"Did you mean {close[0]}? {hint}"
        self.exit(EXIT_USAGE, f"coc: error: {message}\n  {hint}\n")


def _globals(p: argparse.ArgumentParser, late: bool) -> None:
    """Options every command takes. Given after the command (`coc runs --no-color`), they land in *_late and are
    merged by `_merge_globals`; their help is in `coc help`."""
    sfx = "_late" if late else ""
    hide = {"help": argparse.SUPPRESS} if late else {}
    unset = {"default": argparse.SUPPRESS} if late else {}
    p.add_argument("--config", metavar="FILE", dest="config" + sfx, **unset, **hide)
    p.add_argument("-c", "--set", action="append", metavar="KEY=VALUE", dest="overrides" + sfx,
                   **({"default": argparse.SUPPRESS} if late else {"default": []}), **hide)
    for flag in ("--no-color", "--no-input", "--debug"):
        p.add_argument(flag, action="store_true", dest=flag[2:].replace("-", "_") + sfx, **unset, **hide)


def _merge_globals(args: argparse.Namespace) -> None:
    for name in ("config", "no_color", "no_input", "debug"):
        late = getattr(args, name + "_late", None)
        if late:
            setattr(args, name, late)
        if hasattr(args, name + "_late"):
            delattr(args, name + "_late")
    args.overrides = list(args.overrides or []) + list(getattr(args, "overrides_late", None) or [])
    if hasattr(args, "overrides_late"):
        delattr(args, "overrides_late")


def _parser() -> argparse.ArgumentParser:
    ap = _Parser(prog="coc", add_help=False, usage="coc [global options] <command> [options]")
    ap.add_argument("-h", "--help", action=_HelpAction)
    ap.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    _globals(ap, late=False)
    sub = ap.add_subparsers(dest="cmd", metavar="<command>", prog="coc")

    def examples(lines: list[str]) -> str:
        return "examples:\n" + "\n".join(f"  {e}" for e in lines)

    def command(name: str, ex: list[str], extra: str = "", parent=sub, key: str | None = None) -> argparse.ArgumentParser:
        p = parent.add_parser(name, description=SUMMARY[key or name] + "." + (f"\n\n{extra}" if extra else ""),
                              epilog=examples(ex), formatter_class=argparse.RawDescriptionHelpFormatter)
        _globals(p, late=True)
        return p

    def run_ref(p: argparse.ArgumentParser, latest: str) -> None:
        p.add_argument("run_id", nargs="?", help="run id, or the first few characters of one")
        p.add_argument("--last", action="store_true", help=f"use the {latest} instead of naming it")

    def json_flag(p: argparse.ArgumentParser, what: str = "the result") -> None:
        p.add_argument("--json", action="store_true", help=f"print {what} as JSON (for scripts)")

    i = command("init", ["coc init", "coc init --here"], "Never overwrites a file. Lists the API keys your models still need.")
    i.add_argument("--here", action="store_true", help="write ./config.yaml instead (then pass --config config.yaml)")

    dr = command("doctor", ["coc doctor", "coc doctor --ping", "coc doctor --json"], "Exits 1 when anything needs fixing.")
    dr.add_argument("--ping", action="store_true", help="also send one tiny request to each model (a fraction of a cent)")
    json_flag(dr, "the checks")

    d = command("demo", ["coc demo", "coc demo --search", "coc demo --answer ''"],
                "A rule-based model plays every agent, so you can see a whole run without keys or cost.")
    d.add_argument("--answer", default="$1,500 per month", metavar="TEXT",
                   help="what the caller answers when the team asks (default: '$1,500 per month'; '' declines)")
    d.add_argument("--search", action="store_true", help="let workers search canned offline web pages")
    d.add_argument("--svg", metavar="PATH", help="also save the output as an SVG image (used for the README)")

    model_help = "ROLE=MODEL for one role (commander, worker, reviewer, assembler, judge), or MODEL for the whole team"
    r = command("run", ['coc run "Summarise the risks" --doc notes.md',
                        'coc run "Compare these vendors" --doc ./vendors/ --doc "extra/*.pdf"',
                        "cat brief.md | coc run - --doc notes.md",
                        'coc run "Summarise the risks" --doc notes.md --model worker=openai/gpt-5-mini',
                        'coc run "Summarise the risks" --doc notes.md --json --answer "" > run.jsonl'],
                "Every factual claim must quote a document. If the team needs something only you know, it asks;\n"
                "leave the prompt (Ctrl+C) to pause, and answer later with `coc answer`.\n\n"
                "Documents: text, Markdown, reStructuredText, CSV and JSON; PDF and Word (.docx) with\n"
                "pip install 'chain-of-command[docs]'. A folder adds every supported file in it (not subfolders).\n\n"
                "Exit codes: 0 done, 1 failed, 3 paused for your answers.")
    r.add_argument("task", nargs="?", help="what you want, in plain words; - reads it from stdin")
    r.add_argument("--task-file", metavar="FILE", help="read the task from a file")
    r.add_argument("--doc", action="append", default=[], metavar="PATH",
                   help="a document, a folder, a glob such as 'notes/*.md', or - for stdin (repeatable)")
    r.add_argument("--llm", choices=["litellm", "demo"], default="litellm", help=LLM_HELP)
    r.add_argument("--model", action="append", default=[], metavar="[ROLE=]MODEL", help=model_help + " (repeatable)")
    r.add_argument("--answer", default=None, metavar="TEXT",
                   help="answer every question with TEXT instead of prompting ('' declines)")
    r.add_argument("--json", action="store_true",
                   help="no live view: print each event, then the result, as JSON lines; never prompts")

    an = command("answer", ["coc answer run_5217", "coc answer --last", "coc answer run_5217 --answer ''",
                            "coc answer --last --answer '$2,000' --json"])
    run_ref(an, "latest run waiting for answers")
    an.add_argument("--answer", default=None, metavar="TEXT",
                    help="answer every question with TEXT instead of prompting ('' declines)")
    an.add_argument("--llm", choices=["litellm", "demo"], default="litellm", help=LLM_HELP)
    an.add_argument("--model", action="append", default=[], metavar="[ROLE=]MODEL", help=model_help + " (repeatable)")
    an.add_argument("--json", action="store_true", help="print events and the result as JSON lines (needs --answer)")

    ca = command("cancel", ["coc cancel run_5217", "coc cancel --last"],
                 "Final: the run stops and stays cancelled. Its claims so far stay visible with `coc show`.")
    ca.add_argument("run_ids", nargs="*", metavar="RUN_ID", help="run ids, or the first few characters of each")
    ca.add_argument("--last", action="store_true", help="cancel the latest unfinished run")

    ls = command("runs", ["coc runs", "coc runs --phase needs_input", "coc runs --search vendor --limit 50",
                          "coc runs -q --phase failed", "coc runs delete run_5217", "coc runs prune --older-than 30d"],
                 "With no action, lists runs. `coc help runs delete` and `coc help runs prune` describe the others.")
    ls.add_argument("--limit", type=int, default=20, metavar="N", help="how many runs to list (default 20)")
    ls.add_argument("--phase", metavar="LIST", help=f"only runs in these phases, comma-separated: {', '.join(PHASES)}")
    ls.add_argument("--search", metavar="TEXT", help="only runs whose task contains TEXT (any case)")
    ls.add_argument("-q", "--quiet", action="store_true", help="print only run ids, one per line")
    json_flag(ls, "the runs")
    runs_sub = ls.add_subparsers(dest="runs_cmd", metavar="[delete | prune]", prog="coc runs")

    rdel = command("delete", ["coc runs delete run_5217", "coc runs delete run_52 run_a8 --yes"],
                   "Removes each run with its event log. A run that is still working is refused.",
                   parent=runs_sub, key="runs delete")
    rdel.add_argument("run_ids", nargs="+", metavar="RUN_ID", help="run ids, or the first few characters of each")
    rdel.add_argument("-y", "--yes", action="store_true", help="don't ask for confirmation")

    rpr = command("prune", ["coc runs prune --older-than 30d", "coc runs prune --phase failed,cancelled --dry-run",
                            "coc runs prune --older-than 7d --yes"],
                  "Only finished runs (done, failed, cancelled) are ever pruned; runs waiting for answers stay.\n"
                  "Asks before deleting, then gives the space back to the disk.", parent=runs_sub, key="runs prune")
    rpr.add_argument("--older-than", default="0m", metavar="AGE",
                     help="only runs last updated longer ago than this: 90m, 12h, 30d, 8w (default: any age)")
    rpr.add_argument("--phase", default="done,failed,cancelled", metavar="LIST",
                     help="which finished phases to prune (default: done,failed,cancelled)")
    rpr.add_argument("--dry-run", action="store_true", help="list what would be deleted, delete nothing")
    rpr.add_argument("-y", "--yes", action="store_true", help="don't ask for confirmation")

    db = command("db", ["coc db status", "coc db backup ~/coc-backup.db", "coc db vacuum", 'sqlite3 "$(coc db path)"'],
                 "The database is ~/.chain_of_command/runs.db unless db_path or $COC_DB says otherwise.")
    db_sub = db.add_subparsers(dest="db_cmd", metavar="<action>", prog="coc db", required=True)
    json_flag(command("status", ["coc db status", "coc db status --json"], parent=db_sub, key="db status"), "the status")
    command("path", ['sqlite3 "$(coc db path)"'], parent=db_sub, key="db path")
    command("vacuum", ["coc db vacuum"], parent=db_sub, key="db vacuum")
    bk = command("backup", ["coc db backup ~/coc-backup.db"], "Never overwrites a file.", parent=db_sub, key="db backup")
    bk.add_argument("file", metavar="FILE", help="where to write the copy")

    sh = command("show", ["coc show run_5217", "coc show --last --claims", "coc show run_5217 --answer -o answer.md",
                          "coc show run_5217 --json > run.json", "coc show run_5217 --trace -o trace.jsonl"])
    run_ref(sh, "most recently updated run")
    sh.add_argument("--claims", action="store_true", help="also list every claim with its evidence and review notes")
    sh.add_argument("--trace", action="store_true", help="also print the raw event log as JSON lines")
    only = sh.add_mutually_exclusive_group()
    only.add_argument("--answer", action="store_true", help="print only the final answer, as Markdown")
    only.add_argument("--json", action="store_true", help="print the result and every claim as JSON (the MCP shapes)")
    sh.add_argument("-o", "--output", metavar="FILE", help="write --answer, --json or --trace to FILE (UTF-8)")
    sh.add_argument("--force", action="store_true", help="let -o overwrite an existing file")

    md = command("models", ["coc models", "coc models --json", "coc -c models.worker=ollama/qwen3:8b models"],
                 "Change them in your config, for one command with -c models.ROLE=MODEL, or for one run with --model.")
    json_flag(md, "the models")

    us = command("usage", ["coc usage", "coc usage --since 7d", "coc usage --json"],
                 "Counts every stored run; deleted runs no longer count.")
    us.add_argument("--since", metavar="AGE", help="only runs updated in the last AGE: 90m, 12h, 30d, 8w")
    json_flag(us, "the totals")

    cf = command("config", ["coc config show", "coc config path", "coc -c budget.max_workers=3 config show"])
    cf_sub = cf.add_subparsers(dest="config_cmd", metavar="<action>", prog="coc config", required=True)
    json_flag(command("show", ["coc config show", "coc config show --json"], parent=cf_sub, key="config show"),
              "the settings")
    command("path", ["coc config path"], parent=cf_sub, key="config path")

    co = command("completion", ["eval \"$(coc completion bash)\"      # in ~/.bashrc",
                                "eval \"$(coc completion zsh)\"       # in ~/.zshrc, after compinit",
                                "coc completion fish > ~/.config/fish/completions/coc.fish",
                                "coc completion powershell | Out-String | Invoke-Expression   # in $PROFILE"],
                 "Completes commands, options, choices and run ids.")
    from .completion import SHELLS

    co.add_argument("shell", choices=SHELLS, help="your shell")

    ve = command("version", ["coc version", "coc version --json"], "Paste this into a bug report.")
    json_flag(ve, "the versions")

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
    e.add_argument("--model", action="append", default=[], metavar="[ROLE=]MODEL", help=model_help + " (repeatable)")
    e.add_argument("--no-judge", action="store_true", help="skip the judge model (quote checks only)")
    e.add_argument("--out", default="eval_results", metavar="DIR", help="where runs.jsonl and report.md go")

    rp = command("report", ["coc report eval_results/runs.jsonl > report.md"])
    rp.add_argument("runs", metavar="RUNS_JSONL", help="the runs.jsonl an eval wrote")
    return ap


# ---------------------------------------------------------------------------------------------------- main

def _crash(e: BaseException, cmd: str | None) -> str:
    """Log an unexpected error with its traceback to COC_HOME/logs/coc.log; return the one-line message to show."""
    import logging
    from logging.handlers import RotatingFileHandler

    from .config import coc_home

    path = coc_home() / "logs" / "coc.log"
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        handler = RotatingFileHandler(path, maxBytes=1_000_000, backupCount=3, encoding="utf-8")
        handler.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
        log = logging.getLogger("chain_of_command.crash")
        log.propagate = False
        log.addHandler(handler)
        try:
            log.error("coc %s %s: %s %s", __version__, cmd, type(e).__name__, e, exc_info=e)
        finally:
            log.removeHandler(handler)
            handler.close()
        where = f"Details: {path}"
    except OSError:
        where = "Run it again with --debug to see the details."
    return (f"coc: error: unexpected {type(e).__name__}: {e}\n  {where}\n"
            f"  Please report it at {ISSUES} (check the details for private text first).")


def _interrupted(cmd: str | None) -> None:
    """First Ctrl+C: stop cleanly. A second one while cleaning up (closing connections, waiting for a model call)
    exits at once."""
    import signal

    try:
        signal.signal(signal.SIGINT, lambda *_: os._exit(EXIT_INTERRUPTED))
    except ValueError:  # not the main thread (tests)
        pass
    _note("\nStopped. The run is kept, marked failed; see `coc runs`." if cmd in ("run", "answer") else "\nStopped.")
    raise SystemExit(EXIT_INTERRUPTED)


def main(argv: list[str] | None = None) -> None:
    argv = sys.argv[1:] if argv is None else list(argv)
    for stream in (sys.stdout, sys.stderr):  # a console that cannot show a symbol must not crash the run
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    OPTS.update(no_input=False, no_color=False, debug=False)
    if argv[:1] == ["__complete"]:
        return _complete(argv[1:])
    if argv[:1] == ["help"]:  # `coc help` and `coc help run`
        argv = argv[1:] + ["--help"] if len(argv) > 1 else ["--help"]
    if not argv or argv in (["-h"], ["--help"]):
        return _print_help()
    args = _parser().parse_args(argv)
    _merge_globals(args)
    OPTS.update(no_input=args.no_input, no_color=args.no_color, debug=args.debug)
    if args.cmd is None:
        return _print_help()
    try:
        _dispatch(args)
    except CliError as e:
        raise SystemExit(f"coc: error: {e}" + (f"\n  {e.hint}" if e.hint else ""))
    except KeyboardInterrupt:
        _interrupted(args.cmd)
    except BrokenPipeError:  # `coc runs | head`: the reader left; not an error worth a traceback
        try:
            os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        except (OSError, ValueError):
            pass
        raise SystemExit(EXIT_ERROR)
    except Exception as e:
        if args.debug:
            raise
        raise SystemExit(_crash(e, args.cmd))


def _dispatch(args) -> None:
    if args.cmd == "init":
        return _init(args)
    if args.cmd == "doctor":
        return _doctor(args)
    if args.cmd == "completion":
        return _completion(args)
    if args.cmd == "version":
        return _version(args)
    settings = _settings(args)

    if args.cmd == "runs":
        {"delete": _runs_delete, "prune": _runs_prune}.get(args.runs_cmd, _runs)(args, settings)
    elif args.cmd == "db":
        _db(args, settings)
    elif args.cmd == "show":
        _show(args, settings)
    elif args.cmd == "answer":
        _answer(args, settings)
    elif args.cmd == "run":
        _run(args, settings)
    elif args.cmd == "cancel":
        _cancel(args, settings)
    elif args.cmd == "models":
        _models(args, settings)
    elif args.cmd == "usage":
        _usage(args, settings)
    elif args.cmd == "config":
        _config(args, settings)
    elif args.cmd == "serve":
        from .server import main as serve

        _model(args.llm or os.environ.get("COC_LLM", "litellm"), settings)  # fail here with a hint, not inside the server
        _search(settings)
        _store(settings)  # applies retention, and refuses a database from a newer version
        serve(args.config, args.llm, args.overrides)
    elif args.cmd == "demo":
        import asyncio

        from .console import watch
        from .demo import DemoLLM, demo_search
        from .store import RunStore

        orch = _orch(settings, RunStore(":memory:"), DemoLLM(), demo_search() if args.search else None)
        console = _console(args.svg)
        label = "offline demo model (rule-based, no API key)" + (" · canned web search" if args.search else "")
        asyncio.run(watch(console, orch, DEMO_TASK, demo_docs(), model=label, auto_answer=args.answer))
        if args.svg:
            Path(args.svg).parent.mkdir(parents=True, exist_ok=True)
            console.save_svg(args.svg, title="coc demo" + (" --search" if args.search else ""))
            print(f"Saved {args.svg}")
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
