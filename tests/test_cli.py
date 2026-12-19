import asyncio
import io
import sys

import pytest
from rich.console import Console

from chain_of_command.cli import DEMO_DOCS, DEMO_TASK, main
from chain_of_command.config import Settings
from chain_of_command.console import replay, watch
from chain_of_command.demo import DemoLLM
from chain_of_command.doctor import example_config, key_check
from chain_of_command.models import RunPhase
from chain_of_command.orchestrator import Orchestrator
from chain_of_command.store import RunStore


async def test_the_terminal_view_tells_the_story_of_a_run():
    out = io.StringIO()
    console = Console(file=out, width=100, force_terminal=False)
    orch = Orchestrator(DemoLLM(), Settings(), RunStore(":memory:"))
    st = await watch(console, orch, DEMO_TASK, DEMO_DOCS, model="demo", auto_answer="$1,500 per month")
    text = out.getvalue()
    assert st.phase == RunPhase.DONE
    assert "Chain of Command" in text and "Plan  team" in text  # header and plan tree
    assert "Round 0" in text
    assert "✗  c3" in text and "quote not found" in text  # the planted fabrication, rejected with its reason
    assert "✓  c1" in text
    assert "The team asks: What is your monthly budget" in text and "$1,500 per month  auto" in text
    assert "Answer" in text and "Gaps and open questions" in text
    assert "6 verified" in text and st.run_id in text  # summary


async def test_a_declined_question_shows_as_a_gap_not_a_guess():
    out = io.StringIO()
    console = Console(file=out, width=100, force_terminal=False)
    orch = Orchestrator(DemoLLM(), Settings(), RunStore(":memory:"))
    st = await watch(console, orch, DEMO_TASK, DEMO_DOCS, model="demo", auto_answer="")
    text = out.getvalue()
    assert st.phase == RunPhase.DONE
    assert "declined" in text.lower()  # the prompt shows the caller declined
    assert "Gaps and open questions" in text
    assert "budget is" not in text  # no budget was invented


def test_demo_can_save_an_svg_for_the_readme(tmp_path, capsys):
    path = tmp_path / "assets" / "demo.svg"
    main(["demo", "--svg", str(path)])
    svg = path.read_text(encoding="utf-8")
    assert svg.lstrip().startswith("<svg")
    assert "running" not in svg and "reviewing" not in svg  # no spinner frames baked into the picture


def test_demo_survives_a_console_that_cannot_encode_symbols(monkeypatch):
    raw = io.BytesIO()
    stdout = io.TextIOWrapper(raw, encoding="cp1252", errors="strict")
    monkeypatch.setattr(sys, "stdout", stdout)
    main(["demo"])
    stdout.flush()
    text = raw.getvalue().decode("cp1252")
    assert "x  c3" in text and "+  c1" in text  # ASCII stand-ins instead of a crash


# ---------------------------------------------------------------- one home for config and runs

def test_runs_default_to_one_database_in_the_home_folder(isolated_home, monkeypatch, tmp_path):
    assert Settings().database() == str(isolated_home / "runs.db") and isolated_home.is_dir()
    assert Settings(db_path="here.db").database() == "here.db"
    monkeypatch.setenv("COC_DB", str(tmp_path / "env.db"))
    assert Settings(db_path="here.db").database() == str(tmp_path / "env.db")  # the environment wins


def test_the_user_config_is_read_when_no_other_is_given(isolated_home, monkeypatch, tmp_path):
    assert Settings.source() is None and Settings.load() == Settings()
    isolated_home.mkdir(parents=True)
    (isolated_home / "config.yaml").write_text("models:\n  worker: ollama/qwen3:8b\n", encoding="utf-8")
    assert Settings.load().models.worker == "ollama/qwen3:8b"
    other = tmp_path / "other.yaml"
    other.write_text("models:\n  worker: openai/gpt-5\n", encoding="utf-8")
    monkeypatch.setenv("COC_CONFIG", str(other))
    assert Settings.load().models.worker == "openai/gpt-5"


# ---------------------------------------------------------------- init and doctor

def test_init_writes_the_example_config_once_and_never_overwrites(isolated_home, capsys):
    main(["init"])
    cfg = isolated_home / "config.yaml"
    assert cfg.read_text(encoding="utf-8").startswith(example_config()[:40])
    Settings.load()  # the example is a valid config
    cfg.write_text("models:\n  worker: mine\n", encoding="utf-8")
    capsys.readouterr()
    main(["init"])
    assert "already exists" in capsys.readouterr().out
    assert cfg.read_text(encoding="utf-8") == "models:\n  worker: mine\n"


def test_doctor_names_a_missing_key_and_exits_1(monkeypatch, capsys):
    for env in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY"):
        monkeypatch.delenv(env, raising=False)
    with pytest.raises(SystemExit) as e:
        main(["doctor"])
    out = capsys.readouterr().out
    assert e.value.code == 1
    assert "ANTHROPIC_API_KEY" in out and "OPENAI_API_KEY" in out and "problem" in out


def test_doctor_passes_with_local_models_and_flags_a_broken_config(isolated_home, monkeypatch, tmp_path, capsys):
    monkeypatch.setattr("chain_of_command.doctor.importlib.util.find_spec", lambda name: object())
    cfg = tmp_path / "local.yaml"
    cfg.write_text("models: {commander: ollama/a, worker: ollama/a, reviewer: ollama/b, assembler: ollama/a, judge: ollama/c}\n",
                   encoding="utf-8")
    main(["--config", str(cfg), "doctor"])
    assert "Ready." in capsys.readouterr().out
    cfg.write_text("budget: {max_revision_rounds: lots}\n", encoding="utf-8")
    with pytest.raises(SystemExit):
        main(["--config", str(cfg), "doctor"])
    assert "max_revision_rounds" in capsys.readouterr().out


def test_key_checks_per_provider(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setenv("GOOGLE_API_KEY", "x")
    assert key_check("judge", "gemini/gemini-2.5-pro").status == "ok"  # either variable will do
    assert key_check("worker", "ollama/qwen3:8b").status == "ok"
    assert key_check("worker", "madeup/model").status == "warn"
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    assert key_check("worker", "gpt-5").status == "fail"  # a bare name is an OpenAI model
    assert key_check("judge", "gpt-5", eval_only=True).status == "warn"


# ---------------------------------------------------------------- runs, show, answer

async def _paused_run() -> str:
    orch = Orchestrator(DemoLLM(), Settings())  # the shared database in the (test) home folder
    run_id = orch.create(DEMO_TASK, DEMO_DOCS)
    assert (await orch.advance(run_id)).phase == RunPhase.NEEDS_INPUT
    return run_id


async def test_a_paused_run_is_listed_shown_answered_and_replayed(capsys):
    run_id = await _paused_run()
    main(["runs"])
    out = capsys.readouterr().out
    assert run_id in out and "needs_input" in out

    main(["show", run_id[:8]])  # a unique prefix is enough
    out = capsys.readouterr().out
    assert "The team asked: What is your monthly budget" in out and f"coc answer {run_id}" in out

    await asyncio.to_thread(main, ["answer", run_id, "--llm", "demo", "--answer", "$1,500 per month"])
    out = capsys.readouterr().out
    assert "The team asks: What is your monthly budget" in out and "Gaps and open questions" in out
    assert Orchestrator(DemoLLM(), Settings()).state(run_id).phase == RunPhase.DONE

    main(["show", run_id, "--claims", "--trace"])
    out = capsys.readouterr().out
    assert "$1,500 per month" in out and "Answer" in out and "Claims" in out and "quote not found" in out
    assert '"kind": "result"' in out  # the raw trace

    with pytest.raises(SystemExit, match="not waiting for answers"):
        await asyncio.to_thread(main, ["answer", run_id, "--llm", "demo", "--answer", "x"])
    with pytest.raises(SystemExit, match="no run matches"):
        main(["show", "run_nope"])


async def test_replay_prints_the_same_narrative_as_the_live_view():
    def console():
        return Console(file=io.StringIO(), width=100, force_terminal=False)

    live = console()
    orch = Orchestrator(DemoLLM(), Settings(), RunStore(":memory:"))
    st = await watch(live, orch, DEMO_TASK, DEMO_DOCS, model="demo", auto_answer="$1,500 per month")
    again = console()
    replay(again, orch, st.run_id)

    def narrative(text: str) -> list[str]:
        body = text.split("Plan  team", 1)[1].split("Answer", 1)[0]
        return [ln.rstrip() for ln in body.splitlines() if ln.strip() and "team ask" not in ln and "›" not in ln]

    assert narrative(live.file.getvalue()) == narrative(again.file.getvalue())
    assert "Answer" in again.file.getvalue() and "6 verified" in again.file.getvalue()


async def test_leaving_the_question_prompt_pauses_the_run_instead_of_crashing(monkeypatch, capsys):
    def leave(*_a, **_k):
        raise EOFError

    monkeypatch.setattr(Console, "input", leave)
    out = io.StringIO()
    orch = Orchestrator(DemoLLM(), Settings())
    st = await watch(Console(file=out, width=100, force_terminal=False), orch, DEMO_TASK, DEMO_DOCS, model="demo")
    assert st.phase == RunPhase.NEEDS_INPUT
    assert f"Answer later with: coc answer {st.run_id}" in out.getvalue()
    with pytest.raises(SystemExit) as e:  # the prompt is left again: still waiting, exit 3 for scripts
        await asyncio.to_thread(main, ["answer", st.run_id, "--llm", "demo"])
    assert e.value.code == 3 and "the run still waits" in capsys.readouterr().out
    assert orch.state(st.run_id).phase == RunPhase.NEEDS_INPUT


def test_markup_in_tasks_and_titles_is_shown_as_text_not_parsed(capsys):
    from chain_of_command.models import Document

    orch = Orchestrator(DemoLLM(), Settings())
    run_id = orch.create("Compare [/] and [bold]x", [Document(id="d", title="a[/]b", text="t")])
    main(["runs"])
    assert "Compare [/] and [bold]x" in capsys.readouterr().out
    main(["show", run_id])
    out = capsys.readouterr().out
    assert "[bold]x" in out and "a[/]b" in out


# ---------------------------------------------------------------- help and errors

def test_help_groups_every_command_with_examples(capsys):
    for argv in ([], ["--help"], ["help"]):
        main(argv)
        out = capsys.readouterr().out
        assert "Get started" in out and "Manage runs" in out and "Database" in out and "coc help <command>" in out
        for cmd in ("init", "doctor", "demo", "run", "answer", "runs", "show", "serve", "eval", "report", "runs prune", "db backup"):
            assert f"  {cmd}" in out, cmd
    with pytest.raises(SystemExit) as e:
        main(["help", "run"])
    out = capsys.readouterr().out
    assert e.value.code == 0 and "usage: coc run" in out and "examples:" in out and "--doc PATH" in out


@pytest.mark.parametrize("argv,message", [
    (["run", "x", "--doc", "missing.md", "--llm", "demo"], "document not found: missing.md"),
    (["run", "   ", "--llm", "demo"], "the task is empty"),
    (["--config", "missing.yaml", "runs"], "config file not found"),
    (["report", "missing.jsonl"], "file not found: missing.jsonl"),
    (["eval", "--seeds", "0", "--llm", "demo"], "--seeds must be at least 1"),
    (["show", "run_nope"], "no run matches"),
])
def test_mistakes_get_one_line_and_a_hint_not_a_traceback(argv, message):
    with pytest.raises(SystemExit) as e:
        main(argv)
    assert isinstance(e.value.code, str) and e.value.code.startswith("coc: error: ") and message in e.value.code


def test_an_invalid_config_names_the_line_or_the_field(tmp_path):
    bad = tmp_path / "bad.yaml"
    bad.write_text("models: [\n", encoding="utf-8")
    with pytest.raises(SystemExit, match=r"not valid YAML \(line 2\)"):
        main(["--config", str(bad), "runs"])
    bad.write_text("budget: {max_revision_rounds: lots}\n", encoding="utf-8")
    with pytest.raises(SystemExit, match="budget.max_revision_rounds"):
        main(["--config", str(bad), "runs"])


def test_documents_with_the_same_file_name_get_distinct_ids(tmp_path):
    from chain_of_command.cli import _read_docs

    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    for d in ("a", "b"):
        (tmp_path / d / "notes.md").write_text(f"From {d}.", encoding="utf-8")
    docs = _read_docs([str(tmp_path / "a" / "notes.md"), str(tmp_path / "b" / "notes.md")])
    assert [d.id for d in docs] == ["notes", "notes-2"]


async def test_stopping_a_run_marks_it_failed_at_once(monkeypatch):
    orch = Orchestrator(DemoLLM(), Settings())

    async def cancelled(*_a, **_k):
        raise asyncio.CancelledError

    monkeypatch.setattr(orch, "advance", cancelled)
    with pytest.raises(asyncio.CancelledError):
        await watch(Console(file=io.StringIO(), force_terminal=False), orch, DEMO_TASK, DEMO_DOCS, model="demo")
    run = orch.store.list_runs(limit=1)[0]
    assert run["phase"] == "failed" and "Ctrl+C" in orch.state(run["id"]).error


# ---------------------------------------------------------------- database housekeeping

def _finished_runs(n: int) -> list[str]:
    orch = Orchestrator(DemoLLM(), Settings())
    ids = []
    for _ in range(n):
        rid = orch.create(DEMO_TASK, DEMO_DOCS)
        orch.store.save(rid, DEMO_TASK, "done", orch.store.load(rid))
        ids.append(rid)
    return ids


async def test_prune_asks_lists_and_only_removes_finished_runs(monkeypatch, capsys):
    done = _finished_runs(2)
    paused = await _paused_run()
    main(["runs", "prune", "--dry-run"])
    out = capsys.readouterr().out
    assert "Would delete 2 runs" in out and paused not in out
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _q: "n")
    main(["runs", "prune"])
    assert "Nothing deleted" in capsys.readouterr().out
    monkeypatch.setattr("builtins.input", lambda _q: "y")
    main(["runs", "prune"])
    assert "Deleted 2 runs" in capsys.readouterr().out
    left = [r["id"] for r in RunStore(Settings().database()).list_runs()]
    assert left == [paused] and not set(done) & set(left)


def test_deleting_without_a_terminal_needs_yes(monkeypatch):
    rid = _finished_runs(1)[0]
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    with pytest.raises(SystemExit, match="Add --yes"):
        main(["runs", "delete", rid])
    main(["runs", "delete", rid[:8], "--yes"])
    assert RunStore(Settings().database()).load(rid) is None


def test_a_working_run_cannot_be_deleted_and_bad_input_is_explained():
    orch = Orchestrator(DemoLLM(), Settings())
    rid = orch.create(DEMO_TASK, DEMO_DOCS)
    orch.store.save(rid, DEMO_TASK, "working", orch.store.load(rid))
    with pytest.raises(SystemExit, match="still working"):
        main(["runs", "delete", rid, "--yes"])
    with pytest.raises(SystemExit, match="cannot prune runs in phase needs_input"):
        main(["runs", "prune", "--phase", "needs_input"])
    with pytest.raises(SystemExit, match="cannot read the age"):
        main(["runs", "prune", "--older-than", "soon"])


def test_db_status_path_backup_and_vacuum(tmp_path, capsys):
    _finished_runs(2)
    main(["db", "path"])
    assert capsys.readouterr().out.strip() == Settings().database()
    main(["db", "status"])
    out = capsys.readouterr().out
    assert "Schema" in out and "version 1" in out and "2 done" in out and "keep every run" in out
    main(["db", "backup", str(tmp_path / "b.db")])
    assert "Backed up 2 runs" in capsys.readouterr().out
    assert RunStore(str(tmp_path / "b.db")).stats()["runs"] == 2
    with pytest.raises(SystemExit, match="already exists"):
        main(["db", "backup", str(tmp_path / "b.db")])
    main(["db", "vacuum"])
    assert "->" in capsys.readouterr().out


def test_retention_removes_old_finished_runs_when_a_command_starts(tmp_path, capsys):
    old, recent = _finished_runs(2)
    store = RunStore(Settings().database())
    store._db.execute("UPDATE runs SET updated = 0 WHERE id = ?", (old,))
    store._db.commit()
    cfg = tmp_path / "c.yaml"
    cfg.write_text("runs: {retention_days: 30}\n", encoding="utf-8")
    main(["--config", str(cfg), "runs"])
    captured = capsys.readouterr()
    assert "Removed 1 finished run" in captured.err and recent in captured.out and old not in captured.out
    main(["runs"])  # without the setting nothing is removed
    assert recent in capsys.readouterr().out
