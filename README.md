# Chain of Command

A team of AI agents, exposed as an MCP server, that returns answers where **every factual claim is backed by a quoted source or clearly flagged**. Any MCP client (Claude Desktop, Cursor, VS Code, your own agent) can hand it a task.

It also contains an evaluation harness that measures whether the team actually beats a single agent given the **same token budget**, using made-up facts, contradictions and claim precision as the metrics, not just final accuracy.

## How it works

```
Caller ──task──► MCP server ──► Commander ──subtasks──► Workers (parallel)
  ▲               │  ▲            team or solo?            │ claims + quotes
  │  questions ◄──┘  └─────────── needs info ◄─────────────┤ or questions
  │                                                        ▼
  └── verified answer + gaps ◄── Reviewers ◄── Claim ledger
                                  │  evidence · consistency · scope
                                  └── reject: revise with evidence ──► Workers
```

1. **Commander** decides whether the task needs a team or one agent, lists the requirements, and writes a job card per worker (objective, documents, acceptance criteria).
2. **Workers** run in parallel and report small, atomic claims. A factual claim must include an exact quote from a document. Workers can message each other through a typed, capped message bus. If web search is configured, a worker can search for public facts the documents lack: each result becomes a document it must quote word for word, like any other.
3. **Claim ledger** stores every claim with its source, author and status.
4. **Reviewers** check claims, not prose:
   - *Evidence:* first a code check that the quote really is in the document, then a model checks that the quote supports the claim. By default this model comes from a different family than the workers.
   - *Consistency:* finds claims that contradict each other and sends both back.
   - *Scope:* finds requirements no verified claim covers.
5. **Revision loop:** rejected work goes back to its author, up to `max_revision_rounds` times. Anything still unresolved after that becomes a listed gap, never a silent guess.
6. **Ask, don't invent:** if information is missing, the run pauses and asks the caller. A caller's answer becomes a citable document. A skipped question becomes a gap.
7. **Assembler** writes the final answer from verified claims only, cites `[c3]`-style ids, and appends a "Gaps and open questions" section.

## Install

Requires Python 3.11+.

```bash
pip install -e ".[llm,dev]"
coc demo                  # offline demo with a rule-based fake model, no API key needed
coc demo --search         # the same, with offline canned web pages for the workers to search
pytest                    # 46 tests, all offline
```

## Use it from Claude Desktop

1. Copy `config.example.yaml` to `config.yaml` and choose your models. Any provider LiteLLM supports works, including Bedrock and local Ollama. The defaults are Claude Sonnet 5.5 for the team and a different model family for the reviewers.
   Current Claude models reject sampling parameters, so `temperature` is unset by default and never sent. Set it only when all your models accept it (for example local Ollama models).
2. Optional: turn on web search in the `search:` section (`tavily` or `brave`) and set its API key (`TAVILY_API_KEY` or `BRAVE_API_KEY`) in the server's environment. It is off by default. See [Web search](#web-search).
3. Add the server to Claude Desktop's config. See `examples/claude_desktop_config.json`.
4. Ask Claude for something substantial and give it the source text, for example: *"Use chain-of-command to compare these two vendor fact sheets for our ops team…"*

### MCP tools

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

Built on the official Python SDK (`mcp` 2.3), which implements spec **2026-07-28**. When the team needs information, `run_task` returns an `input_required` result (a Multi Round-Trip Request) with one form per question. The client shows the forms and retries the call with the answers. The run id travels in the SDK-sealed `request_state`, and the run's state lives in SQLite, so any server instance can resume it.

Clients without form (elicitation) support get `status: "needs_input"` plus the questions, and use `answer_questions` instead.

## Web search

Off by default. To turn it on, set `search.provider` to `tavily` or `brave` and put the API key in the server's environment:

```yaml
search:
  provider: tavily            # none | tavily | brave
  max_results: 3              # results kept per query
  max_queries_per_run: 6
  max_queries_per_turn: 2     # per worker reply
```

How it works:

- When a fact is public but missing from the documents, a worker adds `"searches"` to its reply. The server runs the queries, stores each result as a `web` document (`web1`, `web2` …), and runs that worker again next round so it can cite them.
- Web claims go through the same checks as any other claim: the quote must appear word for word in the result text, then the evidence reviewer checks it supports the claim.
- Workers are told to search for public facts and to ask the caller only for what the caller alone knows, such as their budget.
- Limits: repeated queries are not run twice. Nothing is searched in the last revision round, because no worker turn would be left to use the results. Skipped searches are logged as `search_skipped`.
- A failed search (network, rate limit, bad key) is logged and the run continues; anything still uncovered becomes a gap.
- The final answer lists the web pages its claims quote under "Web sources". `get_result` lists every search and result, and `get_claims` adds the URL to each web source.
- The server refuses to start if a provider is set but its key is missing, rather than silently never searching.

Any object with `async def search(query, max_results) -> list[Document]` can be passed to `Orchestrator(search=...)`, for example an internal index. The evaluation harness does not use search, so all arms are compared on the same documents.

## Evaluate

```bash
coc eval --llm demo --seeds 2                    # check the harness offline
coc --config config.yaml eval --seeds 3          # real models; writes eval_results/report.md
coc eval --arms team,single,self_consistency,best_of_n,team_no_review,team_no_messaging,team_fixed_roles,team_same_model_review
```

| Arm | What it is |
|---|---|
| `team` | Full Chain of Command |
| `single` | One agent: no Commander, no reviewers, no questions |
| `self_consistency` | N single-agent samples; keeps the answer that agrees most with the others |
| `best_of_n` | N single-agent samples; a selector using the same model picks one |
| `team_no_review`, `team_no_messaging`, `team_fixed_roles`, `team_no_questions`, `team_same_model_review` | Ablations that switch one feature off |

For the sampled arms, **N is set per task so they use about the same tokens as the team** (compute-matched). The evaluator re-checks every asserted claim itself: a quote check plus a judge model that should differ from every system under test. Results come with 95% bootstrap confidence intervals.

The built-in task file (`src/chain_of_command/eval/tasks/trap_tasks.jsonl`) has four tasks with planted traps:

- a vendor memo where the uptime SLA is missing;
- an incident report where two sources give conflicting start times;
- a budget question only the caller can answer (a simulated caller answers it);
- a sequential pricing task with no trap.

Add your own tasks in the same format. Traps are scored with transparent regex patterns stored in each task.

> The demo model is rule-based. It deliberately plants one made-up claim and asks one question, so you can watch every mechanism work. Its numbers prove the harness works, **not** that teams beat single agents. Only runs with real models answer that question.

## Project layout

```
src/chain_of_command/
  server.py          MCP server and tools
  orchestrator.py    the run loop: plan → work → review → revise → ask → assemble; pause/resume
  agents/            commander, worker, reviewers, assembler
  ledger.py          claim ledger
  bus.py             typed message bus with caps, loop guard, injection-safe rendering
  evidence.py        documents + verbatim quote check (+ SearchProvider interface)
  search.py          web search providers (Tavily, Brave, offline static pages)
  llm.py             LiteLLM client, test doubles, JSON parsing, budget meter
  prompts.py         all prompts; untrusted text always inside <data> blocks
  store.py           SQLite run state + event log (audit trail)
  demo.py            offline rule-based model
  eval/              runner (arms, compute matching, simulated caller), metrics, report, tasks
tests/               46 offline tests
```

## Security notes

- Documents, web text, other agents' messages and caller answers reach models only inside escaped `<data>` blocks. Every prompt tells the model never to follow instructions found there. A test checks that a document containing `</data>` cannot break out.
- The message bus tags every message with its sender and type, caps messages per agent, and drops repeated messages (loop guard).
- Web search is opt-in. Queries are written by the workers from the task and documents, so they leave your machine and go to the search provider. Search results are untrusted: they reach models only inside `<data>` blocks, and a claim built on one must still pass the quote check and the evidence reviewer.
- Question forms tell users never to enter passwords or keys. The spec requires URL-mode elicitation for secrets, and this server never asks for them.

## Not done yet (next steps)

- **MCP Tasks extension.** Long runs currently happen inside one `run_task` call, with progress notifications.
- **A larger, hand-labelled trap set.** Plus calibrating the judge against human labels, and an injection test set.
- **A live "mission control" UI** built on the event log.
