# Evaluation suite

This suite measures what a language model does when it uses the `boe-insights-mcp` tools, and how
the instruction text of the server changes that.

## What it measures

For each question and each run it records the tool calls, the final answer and the token use. Then
it grades:

- Is the `ANSWER:` line correct?
- Does the reply carry the attribution text and the link to https://www.boe.es?
- Does it say the consolidated texts are informational?
- Are the quoted spans verbatim in a tool result? Did it quote when the question needed a quote?
- How many tool calls and tokens did it use?

## What is NOT measured

- Anything live. The BOE is never contacted by a run. Answers come from recorded responses, so
  they say nothing about today's BOE data.
- Free-form answer quality. Only the short answer, the quotes and the reuse conditions are graded.
- Differences between runs that the model itself causes, unless you use `--repeats`.
- Latency of the real API, and effort or thinking settings. The runner leaves them at the API
  defaults, which differ by model, and records that in `run.json`.
- Any model other than the one you name with `--model`. There is no server-side fallback model.

## How the pieces fit

- `questions.json`, `questions.py`: the questions and their expected answers.
- `replay.py`, `record.py`: record BOE responses once, then replay them. The server runs in
  process over a replay client, and any request that has no recording fails and is listed in the
  transcript as `replay_misses`.
- `prompt.py`, `arms/`: the system prompt. A short neutral frame, then the text of the arm
  (see `arms/README.md`). The frame never mentions attribution, quoting or labels: those may only
  come from the arm.
- `runner.py`: the tool loop. Every question gets a fresh server and a fresh replay client, so
  saved searches and caches never leak between questions.
- `anthropic_client.py`: the only module that imports the `anthropic` SDK.
- `prices.json`, `prices.py`: prices per million tokens, with source and date.
- `transcript.py`, `graders.py`, `report.py`: the records, the checks and the Markdown table.
- `run.py`: the command.

## Run it

1. Record the BOE responses the questions need (the cassette in `evals/fixtures/` ships empty):
   `uv run python -m evals.record CALLS.json`. This is the only step that touches the BOE.
2. Look at the plan; nothing is sent to any model:
   `uv run --group evals python -m evals.run --model claude-haiku-5-5 --dry-run`
3. Run it. Without `--yes` the command prints the plan and the budget and refuses to start:
   `uv run --group evals python -m evals.run --model claude-haiku-5-5 --arm current --yes`

The API key is read from the `ANTHROPIC_API_KEY` environment variable by the SDK itself. The code
never prints or stores it.

Options: `--model` (required, no default), `--arm`, `--repeats`, `--questions` (ids or categories),
`--max-usd` (2.00), `--max-turns` (15), `--max-tool-calls` (25), `--max-question-tokens` (400 000),
`--max-tokens` (16 000 per response), `--concurrency` (2), `--out`.

The results folder (default `evals/results/<UTC time>-<arm>-<model>/`) holds `transcripts.jsonl`,
`grades.jsonl`, `summary.md` and `run.json` (settings, token totals, estimated cost, runs not run).

Exit codes: 0 done; 1 setup problem; 2 refused (no `--yes`, or an empty cassette); 3 the budget
stopped the run; 4 some runs failed with an API error.

## What it costs and the limits

- Cost is estimated from the usage of every response and the prices in `prices.json`. A model with
  no price cannot run. Check `checked_on` in that file; prices change.
- `--max-usd` is checked before each new question starts, against the running total. Questions
  already running finish, so the real spend can pass the budget by about `--concurrency` times the
  cost of one question. The run then stops cleanly and exits with code 3.
- Each question is also bounded by turns, tool calls and a token ceiling.
- The plan prints a worst case: every ceiling token billed at the highest output price. It is far
  above a normal run. The budget is the real limit.
- The system prompt and the tool definitions are cached (one cache breakpoint on each), so after
  the first request they are billed at the cache-read price.
- API errors are recorded in the transcript and the suite goes on. The SDK already retries 429
  and 5xx responses; the runner adds no second retry layer.

## Keeping results

`evals/results/` is ignored by git, so raw transcripts stay local. To commit one summary on
purpose: `git add -f evals/results/<run folder>/summary.md`.
