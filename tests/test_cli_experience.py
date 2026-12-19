"""The command-line experience: errors and suggestions, script output, exports, document input, overrides,
inspection commands and shell completion."""

import io
import json
import shutil
import subprocess
import sys

import pytest

from chain_of_command import cli
from chain_of_command.cli import DEMO_DOCS, DEMO_TASK, main
from chain_of_command.config import Settings
from chain_of_command.demo import DemoLLM
from chain_of_command.models import RunPhase
from chain_of_command.orchestrator import Orchestrator
from chain_of_command.payloads import result_payload
from chain_of_command.store import RunStore


def _exit(argv) -> int | str | None:
    with pytest.raises(SystemExit) as e:
        main(argv)
    return e.value.code


async def _paused_run() -> str:
    orch = Orchestrator(DemoLLM(), Settings())
    run_id = orch.create(DEMO_TASK, DEMO_DOCS)
    assert (await orch.advance(run_id)).phase == RunPhase.NEEDS_INPUT
    return run_id


async def _done_run() -> str:
    orch = Orchestrator(DemoLLM(), Settings())
    run_id = await _paused_run()
    st = orch.state(run_id)
    st = await orch.advance(run_id, answers={q: "$1,500 per month" for q in st.pending_question_ids})
    assert st.phase == RunPhase.DONE
    return run_id


def _doc_files(tmp_path):
    folder = tmp_path / "vendors"
    folder.mkdir()
    for d in DEMO_DOCS:
        (folder / f"{d.id}.md").write_text(d.text, encoding="utf-8")
    return folder


# ---------------------------------------------------------------- startup, errors, colour

def test_importing_the_cli_loads_nothing_heavy():
    code = ("import sys, chain_of_command.cli; "
            "print(sorted({m.split('.')[0] for m in sys.modules} & {'litellm', 'mcp', 'pydantic', 'rich', 'yaml'}) "
            "+ sorted(m for m in sys.modules if m == 'chain_of_command.orchestrator'))")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True).stdout
    assert out.strip() == "[]"


@pytest.mark.parametrize("argv,message,hint", [
    (["sho"], "unknown command 'sho'", "Did you mean 'show'?"),
    (["runs", "--jsn"], "unrecognized arguments: --jsn", "Did you mean --json?"),
    (["run", "x", "--llm", "dmo"], "--llm: 'dmo' is not one of litellm, demo", "Did you mean 'demo'?"),
    (["db", "statsu"], "unknown action 'statsu'", "Did you mean 'status'?"),
])
def test_typos_get_a_suggestion_and_exit_2(argv, message, hint, capsys):
    assert _exit(argv) == 2
    err = capsys.readouterr().err
    assert err.startswith("coc: error: ") and message in err and hint in err


def test_an_unexpected_error_is_logged_not_dumped(monkeypatch, isolated_home):
    def boom(*_a):
        raise RuntimeError("boom")

    monkeypatch.setattr(cli, "_runs", boom)
    code = _exit(["runs"])
    assert "unexpected RuntimeError: boom" in code and "Details:" in code and "Traceback" not in code
    log = (isolated_home / "logs" / "coc.log").read_text(encoding="utf-8")
    assert "Traceback" in log and "boom" in log
    with pytest.raises(RuntimeError):  # --debug shows the real traceback
        main(["--debug", "runs"])


def test_piped_output_has_no_colour_codes(capsys):
    Orchestrator(DemoLLM(), Settings()).create(DEMO_TASK, DEMO_DOCS)  # something to list
    for argv in (["runs"], ["--no-color", "runs"], ["runs", "--no-color"], ["help"]):
        main(argv)
        assert "\x1b[" not in capsys.readouterr().out


def test_global_options_work_after_the_command_too(tmp_path):
    assert "config file not found" in _exit(["runs", "--config", str(tmp_path / "missing.yaml")])


# ---------------------------------------------------------------- overrides and settings

def test_overrides_change_one_command_and_bad_keys_are_named(capsys):
    main(["-c", "budget.max_workers=3", "config", "show"])
    out = capsys.readouterr().out
    assert "max_workers: 3" in out and "overrides: budget.max_workers=3" in out
    main(["config", "show", "-c", "models.worker=ollama/qwen3:8b", "--json"])
    data = json.loads(capsys.readouterr().out)
    assert data["settings"]["models"]["worker"] == "ollama/qwen3:8b" and data["source"] is None
    assert "unknown setting 'budget.nope'" in _exit(["-c", "budget.nope=1", "runs"])
    assert "budget.max_workers" in _exit(["-c", "budget.max_workers=lots", "runs"])
    main(["config", "path"])
    assert "none" in capsys.readouterr().out


def test_models_shows_key_status_but_never_a_key(monkeypatch, capsys):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-secret-value")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    main(["models"])
    out = capsys.readouterr().out
    assert "secret" not in out and "missing: set OPENAI_API_KEY" in out
    main(["-c", "models.reviewer=ollama/qwen3:8b", "models", "--json"])
    rows = {r["role"]: r for r in json.loads(capsys.readouterr().out)["models"]}
    assert rows["worker"]["key"] == "set" and rows["reviewer"]["key"] == "local"
    assert "secret" not in json.dumps(rows)


def test_model_flag_sets_one_role_or_the_team():
    assert cli._model_overrides(["worker=openai/gpt-5"]) == ["models.worker=openai/gpt-5"]
    assert len(cli._model_overrides(["ollama/qwen3:8b"])) == 4
    with pytest.raises(cli.CliError, match="unknown role"):
        cli._model_overrides(["writer=x"])


def test_version_has_what_a_bug_report_needs(capsys):
    main(["version", "--json"])
    info = json.loads(capsys.readouterr().out)
    assert info["coc"] and info["python"] and "mcp" in info["packages"] and info["paths"]["database"].endswith("runs.db")


# ---------------------------------------------------------------- finding, cancelling, exporting

async def test_runs_can_be_filtered_and_listed_for_scripts(capsys):
    paused = await _paused_run()
    other = Orchestrator(DemoLLM(), Settings()).create("Summarise the Zebra contract", DEMO_DOCS)
    main(["runs", "-q", "--phase", "needs_input"])
    assert capsys.readouterr().out.split() == [paused]
    main(["runs", "-q", "--search", "zebra"])
    assert capsys.readouterr().out.split() == [other]
    main(["runs", "--json"])
    assert {r["id"] for r in json.loads(capsys.readouterr().out)["runs"]} == {paused, other}
    main(["runs", "--search", "nothing like this"])
    assert "No runs match" in capsys.readouterr().out
    assert "unknown phase paused" in _exit(["runs", "--phase", "paused"])


async def test_cancel_stops_a_waiting_run_and_refuses_a_finished_one(capsys):
    run_id = await _paused_run()
    main(["cancel", "--last"])
    assert f"Cancelled {run_id}" in capsys.readouterr().out
    assert Orchestrator(DemoLLM(), Settings()).state(run_id).phase == RunPhase.CANCELLED
    assert "is already cancelled" in _exit(["cancel", run_id[:8]])
    assert "no unfinished run" in _exit(["cancel", "--last"])
    assert "which run?" in _exit(["cancel"])


async def test_show_exports_the_answer_and_the_mcp_shapes(tmp_path, capsys):
    run_id = await _done_run()
    st = Orchestrator(DemoLLM(), Settings()).state(run_id)
    main(["show", "--last", "--answer"])
    assert capsys.readouterr().out.strip() == st.result.answer.strip()
    main(["show", run_id, "--json"])
    data = json.loads(capsys.readouterr().out)
    expected = json.loads(json.dumps(result_payload(st), default=str))
    assert {k: data[k] for k in expected} == expected  # the MCP get_result shape
    assert data["claims"] and all("sources" in c for c in data["claims"])

    out = tmp_path / "answer.md"
    main(["show", run_id, "--answer", "-o", str(out)])
    assert out.read_text(encoding="utf-8").strip() == st.result.answer.strip()
    assert "already exists" in _exit(["show", run_id, "--answer", "-o", str(out)])
    main(["show", run_id, "--trace", "-o", str(out), "--force"])
    assert all(json.loads(line)["kind"] for line in out.read_text(encoding="utf-8").splitlines())
    assert "-o needs" in _exit(["show", run_id, "-o", str(tmp_path / "x")])
    assert _exit(["show", run_id, "--answer", "--json"]) == 2  # one export at a time


async def test_show_answer_of_a_paused_run_says_how_to_finish_it():
    run_id = await _paused_run()
    code = _exit(["show", run_id, "--answer"])
    assert "has no answer: it is needs_input" in code and f"coc answer {run_id}" in code


# ---------------------------------------------------------------- running from scripts

def _jsonl(text: str) -> list[dict]:
    return [json.loads(line) for line in text.splitlines()]


def test_run_json_streams_events_and_pauses_with_exit_3(tmp_path, monkeypatch, capsys):
    folder = _doc_files(tmp_path)
    monkeypatch.setattr(sys, "stdin", io.StringIO(DEMO_TASK))
    assert _exit(["run", "-", "--doc", str(folder), "--llm", "demo", "--json"]) == 3
    lines = _jsonl(capsys.readouterr().out)
    assert lines[0]["type"] == "event" and lines[0]["event"]["kind"] == "created"
    result = lines[-1]["result"]
    assert lines[-1]["type"] == "result" and result["status"] == "needs_input" and result["questions"]

    main(["answer", "--last", "--llm", "demo", "--answer", "$1,500 per month", "--json"])
    lines = _jsonl(capsys.readouterr().out)
    assert lines[0]["event"]["kind"] != "created"  # only what happened after the pause
    assert lines[-1]["result"]["status"] == "done" and lines[-1]["result"]["answer"]


def test_run_json_with_an_answer_finishes_and_exits_0(tmp_path, capsys):
    folder = _doc_files(tmp_path)
    main(["run", DEMO_TASK, "--doc", str(folder / "*.md"), "--llm", "demo", "--json", "--answer", ""])
    result = _jsonl(capsys.readouterr().out)[-1]["result"]
    assert result["status"] == "done" and result["gaps"] >= 1  # the declined question is a gap


def test_no_input_pauses_instead_of_prompting(tmp_path, capsys):
    folder = _doc_files(tmp_path)
    assert _exit(["--no-input", "run", DEMO_TASK, "--doc", str(folder), "--llm", "demo"]) == 3
    out = capsys.readouterr().out
    assert "The team asks: What is your monthly budget" in out and "Answer later with: coc answer" in out
    rid = RunStore(Settings().database()).list_runs(limit=1)[0]["id"]
    assert "--no-input is set" in _exit(["--no-input", "runs", "delete", rid])


def test_the_task_can_come_from_a_file_and_mistakes_are_explained(tmp_path, monkeypatch):
    folder = _doc_files(tmp_path)
    task = tmp_path / "task.txt"
    task.write_text(DEMO_TASK, encoding="utf-8")
    assert _exit(["run", "--task-file", str(task), "--doc", str(folder), "--llm", "demo", "--no-input"]) == 3
    assert "not both" in _exit(["run", "-", "--doc", "-", "--llm", "demo"])
    assert "no task given" in _exit(["run", "--doc", str(folder), "--llm", "demo"])
    assert "not both" in _exit(["run", "x", "--task-file", str(task), "--llm", "demo"])


def test_usage_totals_tokens_by_role_and_day(capsys):
    import asyncio

    asyncio.run(_done_run())
    main(["usage", "--json"])
    data = json.loads(capsys.readouterr().out)
    assert data["runs"] == 1 and data["input_tokens"] + data["output_tokens"] > 0 and data["by_role"] and data["by_day"]
    main(["usage", "--since", "1h"])
    assert "1 run in the last 1h" in capsys.readouterr().out


# ---------------------------------------------------------------- documents

def _pdf(path, text: str) -> None:
    """A one-page PDF with a text layer (or none when text is empty), built by hand: no binary fixtures."""
    stream = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode() if text else b""
    objs = [b"<< /Type /Catalog /Pages 2 0 R >>", b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R "
            b"/Resources << /Font << /F1 5 0 R >> >> >>",
            b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream",
            b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    out, offsets = b"%PDF-1.4\n", []
    for i, o in enumerate(objs, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % i + o + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1)
    out += b"".join(b"%010d 00000 n \n" % off for off in offsets)
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objs) + 1, xref)
    path.write_bytes(out)


def test_documents_from_folders_globs_stdin_pdf_and_word(tmp_path):
    from chain_of_command.documents import read_documents

    docx = pytest.importorskip("docx")
    pytest.importorskip("pypdf")
    folder = tmp_path / "in"
    folder.mkdir()
    (folder / "b.md").write_text("Bravo.", encoding="utf-8")
    (folder / "a.txt").write_text("Alpha.", encoding="utf-8")
    (folder / "photo.png").write_bytes(b"\x89PNG")
    _pdf(folder / "c.pdf", "Charlie charges 40 dollars")
    d = docx.Document()
    d.add_paragraph("Delta holds ISO 27001.")
    d.add_table(rows=1, cols=2).rows[0].cells[0].text = "price"
    d.save(folder / "d.docx")

    docs, skipped = read_documents([str(folder)])
    assert [x.id for x in docs] == ["a", "b", "c", "d"] and skipped == 1
    assert "Charlie charges 40 dollars" in docs[2].text and "Delta holds ISO 27001." in docs[3].text
    assert "price" in docs[3].text
    docs, _ = read_documents([str(folder / "*.md"), str(folder / "b.md"), "-"], stdin=io.StringIO("From stdin."))
    assert [x.id for x in docs] == ["b", "stdin"] and docs[1].text == "From stdin."


def test_unreadable_documents_are_explained(tmp_path, monkeypatch):
    from chain_of_command.documents import DocumentError, read_documents

    pytest.importorskip("pypdf")
    (tmp_path / "x.png").write_bytes(b"\x89PNG")
    _pdf(tmp_path / "scan.pdf", "")
    (tmp_path / "empty").mkdir()
    cases = [([str(tmp_path / "x.png")], "unsupported type .png"),
             ([str(tmp_path / "scan.pdf")], "no text layer"),
             ([str(tmp_path / "empty")], "no supported documents"),
             ([str(tmp_path / "*.nothing")], "no files match"),
             (["-", "-"], "only once")]
    for specs, message in cases:
        with pytest.raises(DocumentError, match=message):
            read_documents(specs, stdin=io.StringIO("x"))
    monkeypatch.setitem(sys.modules, "pypdf", None)  # the docs extra is not installed
    with pytest.raises(DocumentError, match="needs the docs extra") as e:
        read_documents([str(tmp_path / "scan.pdf")])
    assert "chain-of-command[docs]" in e.value.hint


# ---------------------------------------------------------------- shell completion

def _complete(capsys, *words: str, cur: str = "") -> list[str]:
    main(["__complete", f"--cur={cur}", *words])
    return capsys.readouterr().out.split()


async def test_completion_offers_commands_options_choices_and_run_ids(capsys):
    run_id = await _paused_run()
    assert "show" in _complete(capsys, cur="sh") and "help" in _complete(capsys)
    assert {"delete", "prune"} <= set(_complete(capsys, "runs"))
    assert _complete(capsys, "runs", cur="--ph") == ["--phase"]
    assert _complete(capsys, "run", "x", "--llm") == ["demo", "litellm"]
    assert run_id in _complete(capsys, "show") and run_id in _complete(capsys, "runs", "delete")
    assert _complete(capsys, "completion") == ["bash", "fish", "powershell", "zsh"]
    assert _complete(capsys, "help", "runs") == ["delete", "prune"]
    assert _complete(capsys, "--config", "x.yaml", "db") == ["backup", "path", "status", "vacuum"]
    assert "__complete" not in _complete(capsys)


@pytest.mark.parametrize("shell", ["bash", "zsh", "fish", "powershell"])
def test_completion_scripts(shell, capsys, tmp_path):
    main(["completion", shell])
    script = capsys.readouterr().out
    assert "coc __complete" in script
    if shell == "bash" and shutil.which("bash") and sys.platform != "win32":  # Windows: bash is WSL's
        f = tmp_path / "coc.bash"
        f.write_text(script, encoding="utf-8", newline="\n")
        assert subprocess.run(["bash", "-n", str(f)], capture_output=True).returncode == 0


def test_help_lists_global_options_exit_codes_and_new_commands(capsys):
    main(["help"])
    out = capsys.readouterr().out
    for text in ("cancel", "models", "usage", "config show", "completion", "version", "--no-input", "-c, --set",
                 "Exit codes", "waiting for your answers", "COC_HOME"):
        assert text in out, text
