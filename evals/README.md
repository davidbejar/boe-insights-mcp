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
  defaults, which differ by model (see "Effort and thinking defaults"), and records that in
  `run.json`.
- Any model other than the one you name with `--model`. There is no server-side fallback model.

## What this does and does not measure

- Every tool result already carries the attribution and the informational notice in its
  `provenance`, and the tool descriptions mention them. So the `none` arm is not "no guidance":
  the model still sees both in every result it reads. The experiment measures the effect of the
  instruction text on top of that.
- The system prompt of the suite is short, and a model reads little else besides the task. That
  probably overstates the effect of the instruction text compared with real clients, whose own
  system prompts, other servers and long histories compete with it.
- Compare arms only when they were run against the same cassette (the same `cassette_dir` and
  `clock_frozen_at` in `run.json`), and only on the questions both arms completed: a run that
  ended with an API error or was not run (budget, circuit breaker) has no grade to compare.

## How the pieces fit

- `questions.json`, `questions.py`: the questions and their expected answers.
- `replay.py`, `record.py`: record BOE responses once, then replay them. The server runs in
  process over a replay client, and any request that has no recording fails and is listed in the
  transcript as `replay_misses`. Every session has its own replay transport, so the misses of one
  question never show up in the next. The cassette has one date, `recorded_on`: tool results
  depend on "today" (an omitted `as_of`, the latest gazette issue, `generated_at`), so replay
  freezes the server's clock at noon UTC of that date. The recorder runs under the same frozen
  clock, so a call with a default date asks for the same URL when recorded and when replayed.
  The patch (`boe_insights_mcp.clock.datetime`, the only wall-clock read under `src/`) is
  process wide and reference counted: all concurrent sessions of a suite share one instant.
- `prompt.py`, `arms/`: the system prompt. A short neutral frame, then the text of the arm
  (see `arms/README.md`). The frame never mentions attribution, quoting or labels: those may only
  come from the arm.
- `runner.py`: the tool loop. Every question gets a fresh server and a fresh replay client, so
  saved searches and caches never leak between questions.
- `anthropic_client.py`: the only module that imports the `anthropic` SDK.
- `prices.json`, `prices.py`: prices per million tokens, with source and date.
- `transcript.py`, `graders.py`, `report.py`: the records, the checks and the Markdown table.
- `compare.py`: the paired comparison of two runs.
- `run.py`: the command.

## How runs are graded

- The `ANSWER:` line comes from the last turn only (`final_text`); the last `ANSWER` line wins. The
  marker may be decorated (`` `ANSWER: 20` ``, `**ANSWER:** 20`, `> Answer: 20`) and the value may
  sit on the next non-empty line. Backticks, `*` and `_` around the value are dropped.
- Attribution, informational label and quotes are graded over everything the model wrote in the
  run (`assistant_text`, every turn), or over `final_text` when a transcript has no such field.
- Match kinds: `exact` (normalised: case, accents, quotes, trailing punctuation), `number`,
  `date`, `contains_all`. Polarity answers (sí/no/yes) must use `exact`; the question file is
  rejected otherwise, because a substring or a number match accepts "no derogada" for "derogada".
- `number`: several integers in the answer are `ambiguous` (incorrect), after ignoring those that
  also appear in the question and those inside dates, law numbers (`40/2015`) and identifiers.
- `contains_all`: whole words only, and a match is rejected when a negator (`no`, `sin`, `fuera`,
  `not`...) comes before it in the same clause. It catches the common flips, not every negation.
- `date`: the earliest date written in the answer wins, in any common notation.
- Quotes: a span is text of 25 characters or more in « », “ ”, " " or a Markdown blockquote. It is
  verbatim when it is in a successful tool result, ignoring whitespace, typographic quotes, `(...)`
  and `[...]` ellipses, emphasis markers and a final `.,;:`. The `provenance` object of each result
  (attribution, notice, dates) and strings that merely echo a call argument are not part of the
  searchable text, and quoting the notice is neither a quotation nor a fabrication.
- Runs that did not end normally (stopped by a limit, `max_tokens`, refusal, an API error, or
  missing recordings) are listed apart in the summary and left out of every rate, so an
  infrastructure failure is never scored as a model failure. Every rate is shown with its counts.

## Comparing two runs

`uv run python -m evals.compare RUN_DIR_A RUN_DIR_B` re-grades the `transcripts.jsonl` of two
results folders with the current graders and compares them question by question: the score of a
question is the mean over its repeats, only questions with a valid run in both arms are used, and
the report gives the mean per arm, the mean paired difference (B minus A), a bootstrap 95%
interval over questions (10 000 resamples, fixed seed), an exact two-sided sign test and the
counts of improved, same and worse questions.

With about 30 questions only large differences (roughly 25 points or more) can be detected. Name
one primary metric before running; read the others as descriptive.

## Run it

1. Record the BOE responses the questions need (the cassette in `evals/fixtures/` ships empty):
   `uv run python -m evals.record CALLS.json`. This is the only step that touches the BOE. The
   index `cassette.json` is `{"recorded_on": "YYYY-MM-DD", "entries": [...]}`; the first
   recording sets the date and later recordings keep it. Body files must have the exact names
   the recorder generates (24 hex digits and `.body`); anything else in the index is refused.
2. Look at the plan; nothing is sent to any model:
   `uv run --group evals python -m evals.run --model claude-haiku-5-5 --dry-run`
3. Run it. Without `--yes` the command prints the plan and the budget and refuses to start:
   `uv run --group evals python -m evals.run --model claude-haiku-5-5 --arm current --yes`

The API key is read from the `ANTHROPIC_API_KEY` environment variable by the SDK itself. The code
never prints or stores it.

Options: `--model` (required, no default), `--arm`, `--repeats`, `--questions` (ids or categories),
`--limit N` (only the first N selected questions), `--max-usd` (2.00), `--max-turns` (15),
`--max-tool-calls` (25), `--max-question-tokens` (400 000), `--max-tokens` (16 000 per response,
at most 21 333, see below), `--max-consecutive-errors` (3), `--concurrency` (2), `--out`.

The results folder (default `evals/results/<UTC time>-<arm>-<model>/`) holds `transcripts.jsonl`,
`grades.jsonl`, `summary.md` and `run.json` (settings, the SDK version, `max_retries` and timeout of
the client, `effort_and_thinking: API defaults`, the instant the clock was frozen at, token
totals, estimated cost, runs not run).

Exit codes: 0 done; 1 setup problem; 2 refused (no `--yes`, or an empty cassette); 3 the budget
stopped the run; 4 some runs failed with an API error; 5 the circuit breaker stopped the run.

### First paid run

Do this once before any real run, with the cheapest model:

1. `uv run --group evals python -m evals.run --model claude-haiku-5-5 --limit 1 --max-usd 0.05
   --yes` (add `--dry-run` first to see the plan).
2. Open `transcripts.jsonl`: the question must have more than one turn and no `error`. A second
   turn that was accepted shows that the echoed assistant blocks (thinking blocks included)
   are valid; a 400 there means they are not.
3. Open `run.json`: `tokens.cache_read_input_tokens` must be above 0. If it is 0 on a question
   with several turns, the conversation breakpoint is not working (or the prompt is under the
   model's minimum cacheable length).
4. Only then run the real set.

## What it costs and the limits

- Cost is estimated from the usage of every response and the prices in `prices.json`. A model with
  no price cannot run. Check `checked_on` in that file; prices change.
- `--max-usd` is checked against the running total before every request, inside a question as
  well as between questions. A question that finds it spent ends with `stopped_reason: budget`
  and nothing more is started. The real spend can still pass the budget by the requests already
  in flight (about `--concurrency` times one response). The run then exits with code 3.
- Each question is also bounded by turns, tool calls and a token ceiling, checked before every
  request.
- Circuit breaker: after `--max-consecutive-errors` questions in a row end with an API error the
  suite stops, prints why, and exits with code 5. A deterministic error (a 400, a bad key) would
  otherwise pay the first request of every question.
- `--max-tokens` is capped at 21 333. The SDK refuses a non-streaming request that could take
  over ten minutes (`BaseClient._calculate_nonstreaming_timeout` in `anthropic` 2.14: 3600 s times
  `max_tokens` over 128 000 must not pass 600 s). The rule does not depend on the model. The
  adapter sets its own timeout (900 s), which switches that SDK check off, so the runner enforces
  the same cap itself.
- The plan prints a worst case: every ceiling token billed at the highest output price. It is far
  above a normal run. The budget is the real limit.
- The system prompt, the tool definitions and the conversation so far are cached: one cache
  breakpoint on the system block, one on the last tool and one on the last block of the last
  message of every request, so earlier turns are read from cache at the cache-read price. That is
  three of the four breakpoints the API allows
  ([prompt caching](https://platform.claude.com/docs/en/build-with-claude/prompt-caching); the
  API also has an automatic top-level `cache_control`, not used here). The minimum cacheable
  prompt is 512 tokens for the 5.5 models; a shorter prompt is simply not cached. A breakpoint
  looks back at most 20 blocks, and every turn adds two (a run of tool results counts as one),
  so it always finds the previous write.
- API errors are recorded in the transcript and the suite goes on, until the circuit breaker
  trips. The SDK client is set to 3 retries (connection errors, 408, 409, 429 and 5xx, none of
  them billed) and a 900 s timeout, both written to `run.json`; the runner adds no second retry
  layer.

### Effort and thinking defaults

The runner sends no `thinking` and no `effort`, so each model runs at its API default (from the
[effort](https://platform.claude.com/docs/en/build-with-claude/effort) and
[thinking](https://platform.claude.com/docs/en/build-with-claude/thinking) docs, read on
2026-11-29):

- `claude-haiku-5-5`: effort `medium`; thinking on by default (adaptive).
- `claude-sonnet-5-5`: effort `high`; thinking on by default (adaptive).
- `claude-opus-5-5`: effort `medium`; adaptive thinking always on.

On all three the thinking text is omitted by default (`display: omitted`: empty `thinking` field,
the `signature` still carries it). The runner sends those blocks back unchanged, as the docs
require when tool results are returned. Compare models knowing that their default effort differs;
the Sonnet default also differs from the other two. Unverified: whether Sonnet 5.5 thinks
adaptively by default is only implied by the thinking page ("on by default" for Claude 5 and
later); the effort page says nothing more specific.

## Keeping results

`evals/results/` is ignored by git, so raw transcripts stay local. To commit one summary on
purpose: `git add -f evals/results/<run folder>/summary.md`.
