import io
import sys

from rich.console import Console

from chain_of_command.cli import DEMO_DOCS, DEMO_TASK, main
from chain_of_command.config import Settings
from chain_of_command.console import watch
from chain_of_command.demo import DemoLLM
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
