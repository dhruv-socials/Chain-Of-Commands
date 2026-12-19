# Release checklist

Work through this list before every release. Copy it into the release's tracking issue (or a scratch file), tick each
item, and write a note for anything that failed or was skipped. **Don't release until every item is ticked or has an
agreed reason to skip it.** Items marked *(paid)* call real models and cost money; run them only with the
maintainer's go-ahead.

## 1. Code and tests

- [ ] **CI is green on `master`** for the commit being released: Ubuntu and Windows, Python 3.11, 3.12 and 3.13.
  Check: `gh run list --branch master --limit 1` shows `success` for that commit.
- [ ] **A clean install works.** In a new virtual environment:
  ```bash
  python -m build --wheel --outdir dist .
  pip install dist/chain_of_command-*.whl
  coc --version
  coc demo
  coc demo --search
  coc init        # in an empty COC_HOME
  coc doctor      # exits 1 without keys; every line must name the right fix
  coc run "Summarise the vendor" --doc some.md --llm demo
  coc runs
  coc show <id> --claims
  coc show --last --answer -o answer.md
  coc run "Summarise the vendor" --doc some.md --llm demo --json --answer ""
  coc models
  coc version
  ```
  Pass: every command runs without a traceback. The wheel contains `config.example.yaml` and `eval/tasks/*`.
  With `pip install 'dist/chain_of_command-*.whl[docs]'`, a PDF and a `.docx` passed to `--doc` are read.
- [ ] **Shell completion works in each shell** where you can try it: bash, zsh, fish and PowerShell. Install the line
  from `coc help completion`, then check that `coc sh<Tab>` completes to `show` and `coc show <Tab>` offers run ids.
- [ ] **The lowest supported dependency versions work.** Install the wheel with every direct dependency pinned to its
  floor in `pyproject.toml`, then run `pytest`. Pass: all tests pass and `pip check` is clean.
- [ ] **An existing database still opens.** Copy a `runs.db` made by the previous release (keep one from each
  release), open it with the new version (`COC_DB=old.db coc db status`, then `coc runs` and `coc show <id>`). Pass:
  it is upgraded to the current schema version and every run still shows. If the schema changed, `SCHEMA_VERSION`
  was bumped and a migration step was added in `store.py`.
- [ ] **`coc serve` answers MCP.** Start it over stdio from the clean install with an MCP client (or the SDK's
  `stdio_client`) and call `tools/list` and `list_runs`. Pass: all seven tools are listed, and `list_runs` returns the
  runs the CLI made (they share one database).
- [ ] **No secrets or private files are tracked.** `git ls-files` has no `config.yaml`, `*.db`, `.env`, `docs-private/`
  or `eval_results/`. `git grep` finds no API-key patterns (`sk-`, `sk-ant-`, `AKIA`, `AIza`, `tvly-`, `ghp_`, private
  key blocks) and no personal names or emails.

## 2. Works with real models *(paid)*

- [ ] `coc doctor --ping` passes for every configured model.
- [ ] One real `coc run` on a two-document task finishes with a cited answer and a gaps section.
- [ ] One run from Claude Desktop through MCP, including a question that pauses the run and an answer that resumes it.
- [ ] `coc eval --split dev` and `coc eval --split injection` on a small budget (`--seeds 1`). Read the report. When a
  pattern misfires, add that answer as an example and fix the pattern. Write down the results; don't publish them.

## 3. Security

- [ ] **Code review for security** of everything since the last release (the `/security-review` skill or an
  equivalent manual review). Fix each finding, or write down why it stays.
- [ ] **Known vulnerabilities:** `pip-audit` in the clean install reports none (or each one is assessed).
- [ ] **The README's security notes match the code.** Check each bullet against the code it describes, and add a bullet
  for any new place where data is stored or sent.

## 4. Docs and packaging

- [ ] **README:** the quick start, command list, MCP tool list and test count are correct. Every command in it runs
  as written (the offline ones checked here, the paid ones in section 2).
- [ ] **CHANGELOG:** "Unreleased" lists every user-visible change since the last release, including changed defaults.
- [ ] **`pyproject.toml`:** the version, description, licence, classifiers, Python versions, dependency floors and
  URLs are correct.
- [ ] **The demo screenshot is current:** `coc demo --search --svg docs/assets/demo.svg` produces no visible change, or
  the new one is committed.

## 5. Release decision

Only when sections 1–4 are complete:

- [ ] Choose the version number. Set it in `pyproject.toml` and `src/chain_of_command/__init__.py`, and rename the
  CHANGELOG's "Unreleased" heading to the version and date.
- [ ] Commit, push to `master`, wait for CI to go green, tag `vX.Y.Z` and create the GitHub release from the CHANGELOG
  entry.
