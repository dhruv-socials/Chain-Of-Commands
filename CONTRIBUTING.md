# Contributing

Thanks for helping. Bug reports, trap tasks for the evaluation and small fixes are all welcome.

## Set up

Requires Python 3.11+.

```bash
python -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -e ".[llm,dev]"
pytest                             # all tests run offline, no API key needed
coc demo                           # watch a full run with the offline demo model
```

## Making a change

- Keep changes small and focused, one topic per pull request.
- Add or update a test. Tests must stay offline: use `DemoLLM` or `ScriptedLLM` for models, `StaticSearch` for web search and `RunStore(":memory:")` for storage.
- Untrusted text (documents, web pages, agent messages, caller answers) reaches a model only inside a `<data>` block from `prompts.py`. Keep it that way.
- If you change the terminal view, regenerate the README screenshot: `coc demo --search --svg docs/assets/demo.svg`.
- Note user-visible changes under "Unreleased" in [CHANGELOG.md](CHANGELOG.md).

## Adding evaluation tasks

Trap tasks live in `src/chain_of_command/eval/tasks/`: `trap_tasks.jsonl` (smoke) and `traps_v2.jsonl` (dev and test). Each line is one task with its documents, the regex patterns that score its traps, and example answers the tests score. Follow the authoring guide in that folder's `README.md`, then run `pytest tests/test_eval_tasks.py` and `coc eval --llm demo --seeds 1 --split dev`.

## Releases

A release happens only after every item in [RELEASE_CHECKLIST.md](RELEASE_CHECKLIST.md) is ticked.

## Reporting security issues

Please don't open a public issue. See [SECURITY.md](SECURITY.md).

## Licence

By contributing you agree that your contribution is licensed under the [Apache License 2.0](LICENSE).
