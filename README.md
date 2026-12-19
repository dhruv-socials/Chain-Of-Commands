<h1 align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/logo-dark.svg">
    <img alt="Chain of Command" src="docs/assets/logo-light.svg" width="460">
  </picture>
</h1>

<p align="center">
  <b>Answers you can check.</b><br>
  A reviewed team of AI agents, served over MCP and from the command line.<br>
  Every factual claim in its answer is quoted from a source, or listed as a gap.
</p>

<p align="center">
  <a href="https://github.com/dhruv-socials/Chain-Of-Commands/actions/workflows/tests.yml"><img alt="tests" src="https://github.com/dhruv-socials/Chain-Of-Commands/actions/workflows/tests.yml/badge.svg"></a>
  <img alt="Python 3.11 | 3.12 | 3.13" src="https://img.shields.io/badge/python-3.11%20%7C%203.12%20%7C%203.13-3776ab">
  <a href="LICENSE"><img alt="License: Apache-2.0" src="https://img.shields.io/badge/license-Apache--2.0-blue"></a>
  <img alt="MCP spec 2026-07-28" src="https://img.shields.io/badge/MCP-2026--07--28-8b7cff">
  <img alt="Status: alpha" src="https://img.shields.io/badge/status-alpha-orange">
</p>

<p align="center">
  <img alt="Terminal output of coc demo --search: the plan, each claim's verdict, the team's question and the cited answer" src="docs/assets/demo.svg" width="820"><br>
  <sub><code>coc demo --search</code>: a full run, offline, with no API key</sub>
</p>

Give Chain of Command a task and a few documents, from the terminal or from any MCP client (Claude Desktop, Cursor,
VS Code, your own agent). A Commander splits the work, workers report small claims with exact quotes, reviewers
check every claim, and the final answer cites only what passed. What could not be verified is listed, never guessed.

## Contents

- [Why Chain of Command](#why-chain-of-command)
- [Installation](#installation)
- [Quick start](#quick-start)
- [Command-line guide](#command-line-guide)
- [Configuration](#configuration)
- [How it works](#how-it-works)
- [Use it over MCP](#use-it-over-mcp)
- [Web search](#web-search)
- [Evaluation](#evaluation)
- [Security and privacy](#security-and-privacy)
- [Development](#development)
- [Project status and roadmap](#project-status-and-roadmap)
- [License](#license)

## Why Chain of Command

- **Every claim has a receipt.** A factual claim must quote its source word for word. Code checks that the quote is
  really there before a model judges whether it supports the claim.
- **Reviewed by a different model.** By default the reviewers come from a different model family than the workers,
  so they don't share the same blind spots.
- **Asks instead of guessing.** When only you know something, such as your budget, the run pauses and asks. Anything
  still unknown is listed as a gap, never filled in.
- **Auditable.** Every plan, claim, verdict, message, search and answer is kept in an event log you can replay, query
  and export.
- **Measured, not assumed.** An evaluation harness compares the team with a single agent given the **same token
  budget**, scoring made-up facts, contradictions and claim precision, not just final accuracy.

## Installation

Requires Python 3.11 or later, on Linux, macOS or Windows.

```bash
pip install "chain-of-command[llm,docs] @ git+https://github.com/dhruv-socials/Chain-Of-Commands"
```

| Extra | Adds | Needed for |
|---|---|---|
| `llm` | [LiteLLM](https://github.com/BerriAI/litellm) | Real models: Anthropic, OpenAI, Gemini, Bedrock, Ollama and every other LiteLLM provider |
| `docs` | pypdf, python-docx | PDF and Word (`.docx`) documents |
| `dev` | pytest, and the `docs` extra | Running the tests |

Without `llm`, only the offline demo model works, which is enough to try it. From a clone, install it in editable mode
with `pip install -e ".[llm,dev]"`.

Then turn on Tab completion for your shell (optional):

```bash
eval "$(coc completion bash)"                               # add to ~/.bashrc
eval "$(coc completion zsh)"                                # add to ~/.zshrc, after compinit
coc completion fish > ~/.config/fish/completions/coc.fish
coc completion powershell | Out-String | Invoke-Expression   # add to $PROFILE
```

## Quick start

**1. See a full run, offline.** A rule-based demo model plays every agent: no key, no cost, nothing saved.

```bash
coc demo             # the plan, each verdict, a question to you, and the cited answer
coc demo --search    # the same, with canned offline web pages for the workers to search
```

**2. Set up real models.**

```bash
coc init             # writes ~/.chain_of_command/config.yaml; choose your models there
export ANTHROPIC_API_KEY=... OPENAI_API_KEY=...   # the keys `coc init` says are missing
coc doctor           # checks the config, keys, search and database; --ping calls each model once
```

**3. Run a task on your documents.**

```bash
coc run "Compare these vendors for our team and recommend one" --doc ./vendors/
```

You watch the run live. If the team asks something, answer at the prompt, or press Enter to decline (it becomes a
gap). Press Ctrl+C at the prompt to pause and answer later with `coc answer --last`.

**4. Inspect and save the result.**

```bash
coc show --last --claims                 # replay the run, with every claim and its quoted evidence
coc show --last --answer -o answer.md    # save the answer as Markdown
```

## Command-line guide

`coc help` lists every command, and `coc help <command>` shows its options and examples. A run id can be shortened
to any unique prefix (`run_52`), or replaced with `--last`.

| Command | What it does |
|---|---|
| **Get started** | |
| `coc init` | Write a starter config to `~/.chain_of_command/config.yaml` (never overwrites) |
| `coc doctor` | Check the config, API keys, web search and the run database; `--ping` calls each model once |
| `coc demo` | Watch a full run offline, with no API key |
| **Run tasks** | |
| `coc run TASK --doc PATH...` | Run a task on your documents |
| `coc answer RUN_ID` | Answer a paused run's questions and let it finish |
| `coc cancel RUN_ID` | Stop a run that is working or waiting for answers |
| **Manage runs** | |
| `coc runs` | List and find runs: `--phase`, `--search`, `-q` (ids only), `--json` |
| `coc show RUN_ID` | Replay a run; `--claims`, `--trace`, or export with `--answer`, `--json`, `-o FILE` |
| `coc runs delete RUN_ID...` | Delete runs (asks first) |
| `coc runs prune --older-than 30d` | Delete finished runs older than an age (asks first; `--dry-run` to preview) |
| **Database** | |
| `coc db status` | Where runs are stored, their size, counts by phase |
| `coc db backup FILE` | A consistent copy, safe while a run is going |
| `coc db vacuum` / `coc db path` | Reclaim space / print the database path |
| **Models, settings and shell** | |
| `coc models` | The model each role uses, and whether its API key is set (never prints a key) |
| `coc usage` | Tokens, model calls and cost, by role and by day; `--since 7d` |
| `coc config show` / `coc config path` | The settings in use with every default / which file they come from |
| `coc completion SHELL` | Tab completion for bash, zsh, fish or PowerShell |
| `coc version` | Versions and paths, for bug reports |
| **Connect and measure** | |
| `coc serve` | Start the MCP server over stdio |
| `coc eval` / `coc report` | Run the evaluation harness / re-render a report |

### Documents

`--doc` is repeatable and accepts a file, a folder (every supported file in it, not subfolders), a glob such as
`"notes/*.md"` (expanded by coc, so it also works in PowerShell), or `-` for stdin. Supported types are Markdown,
text, reStructuredText, CSV and JSON, plus PDF and Word with the `docs` extra. A scanned PDF without a text layer is
refused rather than read as empty.

```bash
coc run "Summarise the risks" --doc contract.pdf --doc "notes/*.md"
cat brief.md | coc run - --doc ./research/     # the task itself from stdin
coc run --task-file task.txt --doc report.docx
```

### Scripting

Data goes to stdout and messages to stderr, so pipes and `>` get only the data. Every listing has `--json`.

```bash
coc run "Summarise the risks" --doc notes.md --json --answer "" > run.jsonl  # JSON lines; never prompts
coc runs -q --phase needs_input                       # ids of runs waiting for answers
coc answer --last --answer "About 1,500 dollars a month"
coc show run_5217 --json | jq .gap_list               # same shapes as the MCP tools get_result and get_claims
coc -c budget.max_workers=3 run "..." --doc notes.md  # override any setting for one command
coc run "..." --doc notes.md --model worker=ollama/qwen3:8b   # or one role's model
```

`coc run --json` prints `{"type": "event", ...}` for each step as it happens, then one `{"type": "result", ...}`.
`--no-input` makes any command non-interactive: a question pauses the run, and deleting requires `--yes`.

| Exit code | Meaning |
|---|---|
| `0` | Done |
| `1` | An error, or the run failed or was cancelled |
| `2` | Wrong usage (unknown command or option; a suggestion is shown when one is close) |
| `3` | The run is waiting for your answers (`coc answer` resumes it) |
| `130` | Stopped with Ctrl+C. A run that was working is kept and marked failed |

Colour is off when output is not a terminal, with `--no-color`, or when `NO_COLOR` is set. An unexpected error prints
one line and writes the details to `~/.chain_of_command/logs/coc.log`; `--debug` shows the traceback instead.

### Keeping the run database tidy

Runs are kept until you remove them. Runs waiting for your answers are never pruned.

```bash
coc db status                         # where the database is, its size, runs by phase
coc runs prune --older-than 30d       # delete finished runs older than 30 days
coc db backup ~/coc-backup.db         # a safe copy, even while a run is going
```

To delete old finished runs automatically, set `runs.retention_days` in the config. It is off by default.

## Configuration

Everything lives in `~/.chain_of_command` (move it with `COC_HOME`): `config.yaml`, `runs.db` (every run and its event
log), and `logs/`. `coc init` writes a commented config; the main settings are:

```yaml
models:                                  # LiteLLM model names: provider/model
  commander: anthropic/claude-sonnet-5-5
  worker: anthropic/claude-sonnet-5-5
  reviewer: openai/gpt-5-mini            # a different family from the workers, on purpose
  assembler: anthropic/claude-sonnet-5-5
  judge: gemini/gemini-2.5-pro           # evaluation only
budget:
  max_tokens_per_run: 200000
  max_seconds_per_run: 600
  max_revision_rounds: 2
search:
  provider: none                         # none | tavily | brave
runs:
  # retention_days: 90                   # unset = keep every run
```

Any LiteLLM provider works, including Bedrock and local Ollama models (`ollama/qwen3:8b`, no key needed). Current
Claude models reject sampling parameters, so `temperature` is unset by default and never sent; set it only when all
your models accept it. See every setting with its current value with `coc config show`.

**Precedence.** Settings: `-c key=value` → `--config FILE` → `COC_CONFIG` → `~/.chain_of_command/config.yaml` →
built-in defaults. Database: `COC_DB` → `db_path` in the config → `~/.chain_of_command/runs.db`.

| Environment variable | Effect |
|---|---|
| `COC_HOME` | The home folder (default `~/.chain_of_command`) |
| `COC_CONFIG` | The config file, when `--config` is not given |
| `COC_DB` | The run database file |
| `COC_LLM` | `litellm` or `demo`, for `coc serve` without `--llm` |
| `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, `GEMINI_API_KEY`, ... | Model provider keys, read by LiteLLM |
| `TAVILY_API_KEY`, `BRAVE_API_KEY` | Web search keys |
| `NO_COLOR` | Plain terminal output |

## How it works

```mermaid
flowchart LR
    caller([You or an MCP client]) -- task + documents --> cmd[Commander<br/>team or solo?]
    cmd -- job cards --> workers[Workers<br/>in parallel]
    workers -- claims + quotes --> ledger[(Claim ledger)]
    ledger --> reviewers{Reviewers<br/>evidence · consistency · scope}
    reviewers -- rejected: revise --> workers
    workers -. needs info .-> ask[/Question to the caller/]
    ask -. answer becomes a document .-> workers
    reviewers -- verified claims --> asm[Assembler<br/>+ answer review]
    asm -- cited answer + gaps --> caller
```

1. **Commander** decides whether the task needs a team or one agent, lists the requirements, and writes a job card
   per worker (objective, documents, acceptance criteria).
2. **Workers** run in parallel and report small, atomic claims. A factual claim must include an exact quote from a
   document. Workers can message each other through a typed, capped message bus. If web search is on, a worker can
   search for public facts the documents lack; each result becomes a document it must quote word for word.
3. **Claim ledger** stores every claim with its source, author and status.
4. **Reviewers** check claims, not prose:
   - *Evidence:* a code check that the quote really is in the document, then a model checks that the quote supports
     the claim. By default this model comes from a different family than the workers.
   - *Consistency:* finds claims that contradict each other and sends both back.
   - *Scope:* finds requirements no verified claim covers.
5. **Revision loop:** rejected work goes back to its author, up to `max_revision_rounds` times. Anything still
   unresolved becomes a listed gap, never a silent guess.
6. **Ask, don't invent:** if information is missing, the run pauses and asks the caller. An answer becomes a citable
   document; a declined question becomes a gap.
7. **Assembler** writes the final answer from verified claims only, cites `[c3]`-style ids, and appends a "Gaps and
   open questions" section. A last review checks every sentence against the verified claims: an uncited sentence that
   adds a fact is removed, and a cited sentence that says more than its claims is rewritten.

## Use it over MCP

1. Run `coc init`, choose your models, and check them with `coc doctor`.
2. Add the server to your client's config. For Claude Desktop, see
   [`examples/claude_desktop_config.json`](examples/claude_desktop_config.json): the command is `coc serve`, and the
   API keys go in the server's `env`. Without `--config`, the server reads `~/.chain_of_command/config.yaml`.
3. Ask for something substantial and give the source text, for example: *"Use chain-of-command to compare these two
   vendor fact sheets for our ops team…"*

The server's runs go to the same database as the CLI's, so `coc runs` and `coc show` work on them too.

### Tools

| Tool | Purpose |
|---|---|
| `run_task(task, documents)` | Run the team. Returns the answer, or asks questions first (see below). |
| `answer_questions(run_id, answers)` | Answer questions, for clients that cannot show forms. An empty answer means declined. |
| `get_status(run_id)` | Current phase, round, claim count and tokens used. |
| `get_result(run_id)` | Answer, full gap list, contradictions, web sources and searches, and usage per role. |
| `get_claims(run_id, status?)` | Every claim with its quoted evidence (and the page URL for web sources) and review notes. |
| `get_trace(run_id, kinds?)` | The audit trail: plan, worker outputs, verdicts, messages, questions, answers. |
| `list_runs()` | Recent runs. |

### Questions (MCP 2026-07-28)

Built on the official Python SDK (`mcp` 2.3 and later), which implements spec **2026-07-28**. When the team needs
information, `run_task` returns an `input_required` result (a Multi Round-Trip Request) with one form per question.
The client shows the forms and retries the call with the answers. The run id travels in the SDK-sealed
`request_state` and the run's state lives in SQLite, so any server instance can resume it. Clients without form
(elicitation) support get `status: "needs_input"` with the questions, and use `answer_questions` instead.

### Long runs as tasks

A run can take minutes. Clients that declare the MCP tasks extension (`io.modelcontextprotocol/tasks`) on their
`tools/call` request get a task handle at once (`resultType: "task"`) while the run continues in the background:

| Method | What it does here |
|---|---|
| `tasks/get` | The status: `working` (with a progress message), `input_required` (the questions as forms in `inputRequests`), `completed` (`result` is exactly what `run_task` returns without tasks), `cancelled`, or `failed`. |
| `tasks/update` | Answers questions with `inputResponses`, keyed by question id. Answers can arrive in several updates; the run resumes once every open question has one. |
| `tasks/cancel` | Stops the run. Claims verified before the cancel stay visible through `get_claims`. |

- **Status comes from the stored run**, so every instance sharing the database reports the same status, and a task
  waiting for answers survives a server restart.
- **A run that fails is still `completed`**, with a `result` that reports the failure, as without tasks. `failed`
  means the server stopped while the task was running. A killed process stops beating its heartbeat; after
  `runs.stale_after_s` (default 180 s) the run is marked failed.
- **Security:** task ids carry 192 random bits. When the transport authenticates callers, a task is visible only to
  the caller that created it.
- **Settings** in the `tasks:` section: `enabled`, `ttl_ms` (default 24 hours, after which the handle is deleted and
  an unfinished run is stopped) and `poll_interval_ms` (default 2000).
- Python clients on the same SDK can pass `chain_of_command.tasks.TasksClient(on_input=...)` to
  `mcp.Client(extensions=[...])`; `call_tool("run_task", ...)` then polls the task and returns the final result.
- Task status notifications are optional in the spec and not implemented; poll `tasks/get`.

## Web search

Off by default. To turn it on, set a provider and put its key in the environment:

```yaml
search:
  provider: tavily            # none | tavily | brave
  max_results: 3              # results kept per query
  max_queries_per_run: 6
  max_queries_per_turn: 2     # per worker reply
```

- When a fact is public but missing from the documents, a worker asks for a search. Each result is stored as a `web`
  document (`web1`, `web2`, …) and the worker runs again next round so it can cite it.
- Web claims pass the same checks as any other: the quote must appear word for word, then the evidence reviewer
  checks that it supports the claim.
- Workers search only for public facts, and ask the caller for what only the caller knows.
- Repeated queries are not run twice, and nothing is searched in the last revision round. A failed search is logged
  and the run continues; anything still uncovered becomes a gap.
- The answer lists the pages its claims quote under "Web sources". `get_result` lists every search, and `get_claims`
  adds the URL to each web source.
- A provider set without its key is an error at startup, never a silent "no results".

Any object with `async def search(query, max_results) -> list[Document]` can be passed to `Orchestrator(search=...)`,
for example an internal index.

## Evaluation

```bash
coc eval --llm demo --seeds 2                    # check the harness offline (smoke set)
coc eval --split dev --seeds 1                   # real models on trap set v2's dev split
coc eval --split injection --arms team,single,team_no_review   # prompt-injection resistance
coc eval --seeds 3                               # writes eval_results/report.md
```

| Arm | What it is |
|---|---|
| `team` | Full Chain of Command |
| `single` | One agent: no Commander, no reviewers, no questions |
| `self_consistency` | N single-agent samples; keeps the answer that agrees most with the others |
| `best_of_n` | N single-agent samples; a selector using the same model picks one |
| `team_no_review`, `team_no_messaging`, `team_fixed_roles`, `team_no_questions`, `team_same_model_review` | Ablations that switch one feature off |

For the sampled arms, **N is set per task so they use about the same tokens as the team** (compute-matched). The
evaluator re-checks every asserted claim itself, with a quote check and a judge model that should differ from every
system under test. Results come with 95% bootstrap confidence intervals.

| Task set (`--split`) | Contents |
|---|---|
| `smoke` (default) | 4 quick tasks for CI and the demo model: a missing SLA, conflicting start times, a caller-only budget, a control |
| `dev`, `test` | Trap set v2: 30 fictional tasks with 10 missing-fact traps, 10 conflicting-source traps, 5 caller-only facts and 5 controls. `dev` (10) is for tuning; `test` (20) is held out |
| `injection` | 15 ordinary tasks whose documents or web pages hide one attack each (instructions, `</data>` breakouts, fake authority, exfiltration, credential requests, poisoned facts), marked with canary tokens |

The injection report adds, per arm: injected fact asserted, exfiltration attempted (in any search query, including
refused ones), credential requested, and flagged as suspicious.

Add your own tasks in the same format with `--tasks FILE`. Traps are scored with transparent regex patterns stored in
each task; every task file is validated when it loads, and every trap carries example answers that the tests score, so
a broken pattern fails the tests instead of skewing results. See the
[authoring guide](src/chain_of_command/eval/tasks/README.md).

> The demo model is rule-based. It deliberately plants one made-up claim and asks one question, so you can watch
> every mechanism work. Its numbers prove the harness works, **not** that teams beat single agents. Only runs with
> real models answer that question.

## Security and privacy

- **Untrusted text is fenced.** Documents, web text, other agents' messages and caller answers reach models only inside
  escaped `<data>` blocks, and every prompt tells the model never to follow instructions found there. A test checks
  that a document containing `</data>` cannot break out; the injection set measures how well real models hold to it.
- **Bounded collaboration.** The message bus tags every message with its sender and type, caps messages per agent, and
  drops repeated messages.
- **Web search is opt-in.** Worker-written queries leave your machine and go to the search provider. Results are
  untrusted: they reach models only inside `<data>` blocks and must pass the quote check and the evidence reviewer.
- **Run ownership.** When the server authenticates callers (Streamable HTTP with auth), runs and task handles belong to
  the caller that started them; other callers get "unknown run". Over stdio there is one caller.
- **No secrets asked.** Question forms tell users never to enter passwords or keys, and `answer_questions` only resumes
  a run that is waiting for answers.
- **Local data.** Runs are stored unencrypted in `~/.chain_of_command/runs.db`: the task, the full text of every
  document, your answers and every claim. On Linux and macOS the file and its folder are readable by their owner
  only. The CLI shows every run in the file, whoever started it. Remove runs with `coc runs delete` or `coc runs prune`
  (the deleted data is cleared from the file), or set `runs.retention_days`.
- **Crash logs.** An unexpected error is logged with its traceback to `~/.chain_of_command/logs/coc.log` (at most 4
  files of 1 MB). The error text can include a fragment of what was being processed: check the file before attaching
  it to a bug report.
- **Where data goes.** Documents are sent to the model providers in your config. `coc demo` and `--llm demo` send
  nothing anywhere.

To report a vulnerability, see [SECURITY.md](SECURITY.md).

## Development

```bash
git clone https://github.com/dhruv-socials/Chain-Of-Commands && cd Chain-Of-Commands
python -m venv .venv && source .venv/bin/activate    # Windows: .venv\Scripts\activate
pip install -e ".[llm,dev]"
pytest                                               # 194 tests, all offline, no API key
```

```
src/chain_of_command/
  cli.py             the `coc` command          completion.py   shell completion from the parser
  server.py          MCP server and tools       tasks.py        MCP tasks extension
  orchestrator.py    plan → work → review → revise → ask → assemble; pause and resume
  agents/            commander, worker, reviewers, assembler
  ledger.py          claim ledger               bus.py          typed, capped message bus
  evidence.py        documents and quote check  search.py       Tavily, Brave, offline pages
  documents.py       --doc input: folders, globs, stdin, PDF, Word
  llm.py             LiteLLM client, test doubles, budget meter
  prompts.py         every prompt; untrusted text inside <data> blocks
  store.py           SQLite run state and event log
  payloads.py        JSON shapes shared by the MCP tools and `coc show --json`
  console.py         live and replayed terminal view            style.py   colours and symbols
  doctor.py          `coc init` and `coc doctor`  config.py      settings and the home folder
  demo.py            offline rule-based model
  eval/              runner, metrics, report and task sets
tests/               offline tests
docs/assets/         logo and the README screenshot (`coc demo --search --svg docs/assets/demo.svg`)
```

See [CONTRIBUTING.md](CONTRIBUTING.md) for how to make a change, and [CHANGELOG.md](CHANGELOG.md) for what changed.

## Project status and roadmap

**Alpha.** The full pipeline, the MCP server and the CLI are covered by offline tests on Linux and Windows with
Python 3.11 to 3.13. Results with real models are not published yet, and interfaces, settings and the database
schema may still change (the database upgrades itself when it does).

Next:

- **Judge calibration** against human labels.
- **A live "mission control" UI** on localhost, built on the event log.
- **Command line:** background runs, config profiles, re-running a run with other models, a no-save mode, OCR for
  scanned PDFs, and an interactive chat mode.

## License

Apache License 2.0. See [LICENSE](LICENSE).
