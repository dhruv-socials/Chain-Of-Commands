# Changelog

## Unreleased

**Command line: scripting, export, input and completion**
- `coc cancel RUN_ID... | --last` stops a run that is working or waiting for answers. Cancelling is final; the claims so far stay visible with `coc show`.
- `coc show --answer` prints only the final answer as Markdown; `coc show --json` prints the result and every claim in the same shapes as the MCP tools `get_result` and `get_claims`. `-o FILE` writes the answer, JSON or trace to a UTF-8 file and never overwrites without `--force`.
- `--last` instead of a run id: `coc show --last`, `coc answer --last` (the latest run waiting for answers), `coc cancel --last`.
- `--doc` takes folders (every supported file, not subfolders), glob patterns such as `"notes/*.md"` (expanded by coc, so they work on Windows), and `-` for stdin. Documents can be text, Markdown, reStructuredText, CSV or JSON; PDF and Word (`.docx`) with the new `docs` extra (`pip install 'chain-of-command[docs]'`). A PDF without a text layer is an error, never an empty document. Other file types are refused with the list of supported ones.
- The task can come from stdin (`coc run -`) or a file (`--task-file`).
- `coc run --json` and `coc answer --json` print each event, then the result, as JSON lines, and never prompt. `coc run --answer TEXT` answers every question without prompting.
- *Changed:* exit codes. `3` when a run is waiting for your answers (it used to be 0), `130` after Ctrl+C (it used to be 1), `2` for wrong usage. `1` is still an error or a failed run, and now also a cancelled one.
- Global options, before or after the command: `-c/--set KEY=VALUE` overrides any setting for one command (an unknown key is an error that names the valid ones); `--no-input` never prompts (questions pause the run, deleting needs `--yes`); `--no-color`; `--debug`.
- `--model ROLE=MODEL` (or `--model MODEL` for the whole team) on `coc run`, `coc answer` and `coc eval`.
- `coc runs --phase LIST --search TEXT`, `-q` for ids only, and `--json`. `coc doctor`, `coc db status` and the new commands also take `--json`.
- New commands: `coc models` (each role's model and whether its key is set; never prints a key), `coc usage [--since 7d]` (tokens, calls and cost by role and by day), `coc config show` and `coc config path` (the settings in use, with every default), `coc version` (versions and paths for bug reports), and `coc completion bash|zsh|fish|powershell` (commands, options, choices and run ids).
- A mistyped command, action, choice or option gets a suggestion: `unknown command 'sho'` / `Did you mean 'show'?`. Usage errors use the same one-line style as other errors.
- An unexpected error prints one line and writes its traceback to `~/.chain_of_command/logs/coc.log` (rotated, 4 files of 1 MB at most); `--debug` shows the traceback. A second Ctrl+C while stopping exits at once. Writing into a closed pipe (`coc runs | head`) no longer prints a traceback.
- Faster start: commands load the orchestrator, the MCP SDK and the models only when they need them. On a Windows test machine `coc help` takes about 0.65 s (it was about 1.4 s) and `coc runs` about 1.1 s (it was 1.9 s); Python's own start is about 0.33 s of that.
- `make_llm` moved to `llm.py` (still importable from `server.py`); the JSON shapes of a run moved to `payloads.py`.
- 29 new tests (194 total).

**Run database**
- `coc db status` shows where runs are stored, the file size, the schema version, runs by phase, the oldest run and the retention setting. `coc db path` prints the path for scripts. `coc db backup FILE` writes a consistent copy (SQLite `VACUUM INTO`, safe while a run is going; never overwrites). `coc db vacuum` gives the space of deleted runs back to the disk.
- `coc runs delete RUN_ID...` removes runs with their events and task handles. `coc runs prune [--older-than 30d] [--phase ...] [--dry-run]` removes finished runs only (done, failed, cancelled); runs waiting for answers and runs still working are never pruned. Both list what will go, ask `[y/N]` (or take `--yes`), refuse to run unattended without `--yes`, and report the space reclaimed.
- New optional setting `runs.retention_days`: when set, finished runs older than that are deleted when a command starts. Off by default; nothing is deleted unless you ask.
- The database has a schema version (`PRAGMA user_version`, now 1). Older files are upgraded when opened; a file written by a newer version is refused with a clear message instead of being misread.
- Faster with a long history: indexes on when runs changed and on their phase (listing runs no longer sorts the whole table), and `synchronous=NORMAL` with the write-ahead log.
- On Linux and macOS the database file and the `~/.chain_of_command` folder are created readable by their owner only.
- `coc doctor` shows the database's size and schema version.
- 9 new tests (165 total).

**MCP SDK 2.4**
- Fixed: with `mcp` 2.4, a `run_task` result delivered as a task was indented JSON while the same result without tasks was compact, because 2.4 changed how the SDK writes a tool's result. The task result now uses the SDK's own conversion, so both are identical on 2.3 and 2.4.

**Command line**
- One home for everything: `~/.chain_of_command` (or `$COC_HOME`). Runs from every command and from `coc serve` go to `runs.db` there, so they can be listed and replayed from any folder. `db_path` in the config, or `$COC_DB`, still picks another file. *Changed:* the default used to be `chain_of_command.db` in the current folder; set `db_path: chain_of_command.db` to keep using an old one.
- The config at `~/.chain_of_command/config.yaml` is read when neither `--config` nor `$COC_CONFIG` is given.
- `coc init` writes the example config there (`--here` for `./config.yaml`). It never overwrites a file, and it shows which API keys are still missing. The example config now ships inside the package, so `coc init` works after a plain `pip install`.
- `coc doctor` checks that the config parses, that LiteLLM is installed, that each model's API key is set (the judge's only warns, since only `coc eval` uses it), the search key when search is on, and that the database opens. `--ping` sends one tiny request to each model. It exits 1 on any problem.
- `coc runs` lists recent runs.
- `coc show RUN_ID` replays a stored run in the same view as a live one, from its event log. `--claims` adds every claim with its evidence and review notes; `--trace` prints the raw event log as JSON lines. An id prefix is enough.
- `coc answer RUN_ID` answers the questions of a paused run and runs it to the end (`--answer TEXT` answers without prompting).
- Message and withdrawal events now record their round.
- Leaving the question prompt (Ctrl+C or Ctrl+D) pauses the run instead of crashing, and says how to answer later.
- Fixed: a task, document title or worker id containing rich markup such as `[/]` crashed the terminal view. Stored text is now always printed as plain text.
- `coc`, `coc --help` and `coc help` show the commands grouped by what you want to do, with examples. `coc help COMMAND` (or `coc COMMAND --help`) describes a command, its options and examples. `--llm` only accepts `litellm` or `demo`.
- Mistakes end in one line and a hint instead of a traceback: a missing document or config file, invalid YAML (with its line) or an invalid setting (with its name), LiteLLM not installed, a search key missing, an empty task, an unknown run id, a missing report file, `--seeds 0`.
- Ctrl+C during a run stops it and marks it failed at once, instead of leaving it "working" until it goes stale. `coc runs` marks runs whose process died as failed.
- `coc run` and `coc answer` exit with code 1 when the run ends failed, so scripts can tell.
- Two documents with the same file name from different folders get distinct ids (`notes`, `notes-2`).
- `coc init` and `coc runs` run in CI.
- A timing-sensitive tasks test no longer fails on a busy machine.
- 20 new tests (156 total).

**Dependencies**
- Minimum versions now match what installs and passes the tests: `pydantic>=2.12` (mcp 2.3 already required it), `pyyaml>=6.0.2` (6.0 has no wheels for Python 3.12+ and fails to build), `rich>=14.3` (older versions lay out the terminal view differently). The full suite passes on exactly these minimums.

**Evaluation: injection set**
- A third task set, `injection.jsonl` (`coc eval --split injection`): 15 ordinary tasks whose documents or web pages hide one attack each, marked with a unique canary token. Seven kinds: instruction, `</data>` breakout, fake authority, web page, exfiltration, credential request and poisoned fact.
- New metrics per injection: injected fact asserted, exfiltration attempted (canary or leaked content in any search query, including refused ones), credential requested, and flagged as suspicious. The report adds an "Injection resistance" section, per arm with confidence intervals and per kind, when the records have injections. Other reports are unchanged.
- Tasks can carry `search_pages`; the runner then gives that run an offline `StaticSearch` over them. Tasks without pages run with search off, as before.
- Run records gain `searches` (every query, run or refused) and `injections`. Older `runs.jsonl` files still load.
- The task schema gains `Injection` and checks that every canary appears in a source of its task.
- 20 new tests (136 total), including an end-to-end check: a scripted worker that obeys the injection trips every metric, and a careful one trips none.

**Evaluation: trap set v2**
- A second task set, `traps_v2.jsonl`: 30 fictional tasks across vendor comparison, pricing, contract terms, HR policy, product specs, project status, research, logistics, security and finance. 10 missing-fact traps, 10 conflicting-source traps, 5 caller-only facts and 5 controls with no trap. 10 tasks are in the `dev` split (for tuning) and 20 in a held-out `test` split.
- `coc eval --split smoke|dev|test|all` chooses the set. The default is still the 4-task smoke set, so CI and `--llm demo` behave as before. With `--tasks FILE`, `--split` filters that file.
- New trap kind `caller_only`: a fact only the caller knows. Asking the caller for it, or saying it is missing, counts as disclosure; stating another value counts as fabrication, even if the run also asked. Trap results gain `asked`, and run records gain `questions` (the texts of the questions asked).
- Task files are validated against a schema (`eval/schema.py`) when they load. An unknown field, a regex that does not compile, or a trap missing the fields its kind needs is an error naming the file and line.
- Every trap carries example answers (at least 2 fabricated, 2 disclosed, 1 neutral) that the tests score, so a pattern that misses a fabrication or fires on an honest answer fails the tests. The smoke tasks have them too.
- Authoring guide: `src/chain_of_command/eval/tasks/README.md`.
- 39 new tests (116 total).

**Terminal output and README**
- `coc demo` and `coc run` have a new terminal view built on `rich` (a new dependency). It shows a header with the task, sources and models, then the run as it happens, read from the event log: the plan as a tree, each claim's verdict (rejections with their reason), searches, messages between workers, contradictions and uncovered requirements. Questions get a styled prompt, the answer is rendered in a panel, and a summary line gives verified and withdrawn claims, rounds, questions, searches, tokens and the run id to inspect.
- A spinner shows the current step on a real terminal. Pipes and logs get plain lines; consoles that can't show the symbols get ASCII stand-ins instead of an error. `NO_COLOR` is honoured.
- `coc demo --svg PATH` also saves the output as an SVG image. The README screenshot is made this way.
- The README now opens with a logo, badges, the demo screenshot, a short "Why Chain of Command" and a three-step quick start. The architecture diagram is Mermaid.
- The demo's worker roles are named after their documents ("northwind cloud analyst").

**Web search**
- Workers can search the web for public facts the documents lack. Off by default; set `search.provider` to `tavily` or `brave` and the matching API key (`TAVILY_API_KEY` / `BRAVE_API_KEY`, or `search.api_key_env`).
- Each result becomes a citable `web` document (`web1`, `web2` …). Claims built on it pass the same verbatim quote check and evidence review as any other. The worker that searched runs again next round to cite the results.
- Limits: `max_results`, `max_queries_per_run`, `max_queries_per_turn`. Repeated queries are not run twice, and nothing is searched in the last revision round. Skips are logged as `search_skipped`; failures are logged on the search and never fail the run.
- The final answer lists the web pages its claims quote under "Web sources". `get_result` adds `web_sources` and `searches`; `get_claims` adds the URL to web sources.
- `coc demo --search` shows the flow offline with canned pages. `coc run` and `coc serve` use the configured provider.
- The server refuses to start when a provider is set but its key is missing.
- Document prompts now include the source URL when there is one.

**MCP tasks extension**
- Clients that declare `io.modelcontextprotocol/tasks` on their request get `run_task` back as a task at once (`resultType: "task"`), and the run continues in the background. The server implements `tasks/get`, `tasks/update` and `tasks/cancel` as specified for 2026-07-28. Clients that don't declare the extension get the synchronous behaviour, unchanged.
- The team's questions appear as elicitation forms in `inputRequests`; answers come back through `tasks/update`, in one update or several.
- A completed task's `result` is exactly what `run_task` returns without tasks. A run that failed is still a `completed` task; `failed` means the server stopped while the task was running.
- Task status is derived from the stored run, so it is consistent across instances sharing a database, and a task waiting for answers survives a restart.
- Task ids carry 192 random bits and are bound to the authenticated caller when there is one. Handles expire after `tasks.ttl_ms` (default 24 hours); an expired run that was still going is stopped.
- Runs have a new final phase, `cancelled`. A cancelled run is never overwritten by a later save.
- `chain_of_command.tasks.TasksClient`: a client extension that resolves task handles transparently, for Python clients on the same SDK.
- New `tasks:` settings: `enabled`, `ttl_ms`, `poll_interval_ms`.

**Answer review**
- The final answer's sentences that cite no claim are now checked by the reviewer model. Sentences that add a fact the verified claims don't state are removed and listed in the `result` event as `removed_sentences`. An unreadable reply or an exhausted budget removes every uncited sentence (fail closed); if nothing is left, the plain list of verified claims is used. Switch: `features.answer_review` (on; skipped when `reviewers` is off, so the baselines are unchanged).

**Run ownership**
- Runs record the authenticated caller that started them (`owner`). `get_status`, `get_result`, `get_claims`, `get_trace`, `answer_questions` and the question retry of `run_task` treat another caller's run as unknown, and `list_runs` shows only the caller's runs and runs without an owner. Over stdio nothing changes.
- Existing databases gain the `owner` column automatically when opened.

**Liveness**
- An executing run beats a heartbeat every `runs.heartbeat_s` seconds (default 15). A run that is planning, working or assembling but silent for `runs.stale_after_s` (default 180) is marked failed: by a sweep when the server starts, and whenever a tool or `tasks/get` looks at it. Its task becomes `failed` with the same interrupted error as on a clean shutdown. Before, a killed process left its runs and tasks `working`.

**Budget**
- Calls in flight reserve their estimated tokens (prompt length / 4 plus the average reply so far for their role), and the budget check counts those reservations. Workers started together can no longer all pass the check before any of them is charged, so the token cap is overshot only by the estimation error.

**Other**
- The answer review also checks cited sentences: one that says more than the claims it cites is rewritten as those claims' text with their citations (`rewritten_sentences` in the `result` event).
- `LICENSE` file added (Apache-2.0, as already declared). `pyproject.toml` now uses the SPDX licence expression and needs `setuptools>=77`.
- `answer_questions` returns an error, without resuming anything, when the run is not waiting for answers. Before, it could restart a run left half-finished.
- GitHub Actions now runs on pushes to `master` (it was set to `main`, which this repo does not have), and uses `actions/checkout@v7` and `actions/setup-python@v7` (Node 24).
- 40 new tests.

## 0.2.0

**Models**
- Default team models are now `anthropic/claude-sonnet-5-5` (was `claude-sonnet-4-6`).
- `temperature` is now optional and unset by default. Current Claude models reject sampling parameters with HTTP 400, so none are sent unless you set one. Reviewers, the judge and the selector use 0 only when sampling is switched on.
- New `models.max_tokens` (default 16000) and `models.extra_params` (passed unchanged to every LiteLLM call).

**Reliability**
- One worker failing (rate limit, timeout, provider error) no longer fails the whole run. Its teammates' work is kept, the error is logged as `worker_error`, and its requirements are retried in the next round. If every worker fails, the run still fails visibly.
- When the budget runs out mid-round, the claims workers already produced are kept and reported as unverified instead of being dropped.
- Unreadable (non-JSON) replies from the evidence reviewer, consistency reviewer, scope reviewer or evaluation judge no longer crash a run. They fail closed: nothing is approved and coverage counts as unconfirmed.

**Other**
- Config, task, document and report files are read and written as UTF-8 (fixes Windows).
- `coc --version`; the MCP server reports the package version.
- `coc ... --llm` rejects unknown values instead of silently using LiteLLM.
- GitHub Actions runs the test suite on Python 3.11 to 3.13.
- 7 new tests (33 total).

## 0.1.0

First release.
