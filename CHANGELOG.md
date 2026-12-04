# Changelog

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
