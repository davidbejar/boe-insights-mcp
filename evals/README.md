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
  `clock_frozen_at`, `cassette_fingerprint`, model and `questions_file_sha256` in `run.json`;
  `evals.compare` checks this and refuses otherwise), and only on the questions both arms have a
  scored run for: a run that ended with an API error or was stopped by the budget, or was not run
  (budget, circuit breaker), has no grade to compare.
- A run with replay misses (requests the cassette had no recording for) is scored like any other,
  but it was answered with less information than the model asked for. Models explore differently
  on every run, so recording more responses cannot remove every miss. Read the separate list of
  such runs (and the per-arm line of `evals.compare`) before trusting a difference between two
  runs: it may come from what was missing, not from the arm.

## How the pieces fit

- `questions.json`, `questions.py`: the questions (40) and their expected answers. A question
  with `"store": "on"` runs with the optional DuckDB store on; every other one runs with it off.
- `replay.py`, `record.py`: record BOE responses once, then replay them. The server runs in
  process over a replay client, and any request that has no recording fails and is listed in the
  transcript as `replay_misses`; the model sees that as an ordinary tool error. Every session has its own replay transport, so the misses of one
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
  saved searches and caches never leak between questions. The server runs with the store off
  (`NullStore`): it never reads or writes your own store, whose answers are not in the cassette.
  A question with `"store": "on"` gets a DuckDB store of its own instead, in a new temporary
  directory that is removed when the run ends (one per question and per repeat, so no question
  sees the days another one stored; never your store directory). It starts empty, so everything
  it holds came from the cassette. Such a question needs duckdb (in the `dev` group, which
  `uv run` installs by default): without it `evals.run` refuses to start (exit code 1), and a
  session that cannot get its store ends the run with an error instead of running with the store
  off. The plan says how many questions run with the store, and `run.json` lists them
  (`settings.store_questions`).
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
- `exact` has two leniencies. If the expected value is a BOE-style identifier (`BOE-A-2015-10566`,
  `DOGC-f-2017-90436`), the answer is correct when it contains exactly one identifier and it is
  the expected one ("BOE-A-1992-28925 (Reglamento del IVA)"). If the expected values are polarity
  words, the first word of the answer decides ("No (derogado en 1995)"). Anything else must match
  whole.
- `number`: the graded number is the first integer of the answer after removing BOE identifiers,
  law numbers (`40/2015`), dates in any supported form and article references (`Article 46`,
  `art. 46`); if only article references are left, the first of them (so "Artículo 135" is 135).
  Nothing else is consulted: not the question, and there is no "ambiguous" outcome. So
  "67 (BOE de 14 de marzo de 2020)" is 67 and "169, más 4 disposiciones adicionales" is 169, but
  "Artículo 23 (antes 28 de la Ley 30/1992)" is graded as 28 (a known miss: lead with the number).
- `contains_all`: every expected phrase on word boundaries, and none of the question's optional
  `forbidden` phrases (also whole words, normalised). There is no generic negation guard: it
  rejected correct answers ("No se computan los ingresos procedentes de operaciones
  financieras") and could not know the wrong ones. Where a plausible wrong answer contains the
  expected words, the question says so ("fuera" for "territorio de la Unión Europea").
- `date`: the earliest date written in the answer wins, in any common notation.
- The `ANSWER:` marker may also follow `#`, `-`, `*`, `+` or `>` prefixes (`## ANSWER:`).
- Quotes: a span is text of 25 characters or more in « », “ ”, " " or a Markdown blockquote.
  Straight quotes " " have no direction, so they pair within one paragraph. A span in straight
  quotes runs over several paragraphs only when it has the shape of a quoted block: the opening
  quote is the first character of its line, the closing quote is the next " in the text, it ends
  its line (only one of `.,;:)` may follow it) and does not follow a digit (`12"` is an inch
  mark), and at most 2 000 characters lie between the two marks. Anything else, such as a stray
  `"`, is not a span and never swallows the prose up to an unrelated quote. A span is
  verbatim when it is in a successful tool result, ignoring whitespace, every quote mark (« » “ ”
  " '), `(...)` and `[...]` ellipses, emphasis markers and a final `.,;:`. A `.` or `:` followed
  by a space is also accepted exactly where the result has a line or paragraph break
  ("LIBRO SEGUNDO. De los animales…" for "LIBRO SEGUNDO", a break, "De los animales…"); any
  other inserted character, a `.` or `:` where the result has no break, and any changed, added
  or missing word still make the span not verbatim. The `provenance`
  object of each result (attribution, notice, dates) and the fields that only repeat the caller's
  input (`law`, `article`, `reference`, `query`, as `schemas.py` documents them: "as given") are
  not part of the searchable text. Values that merely equal an argument (the `matched_text` of an
  exact `verify_citation`, a title passed to `resolve_reference`) stay: they are BOE text the tool
  confirmed. Quoting the notice is neither a quotation nor a fabrication, and neither is quoting
  the question's own wording (to discuss or refute it): such spans are not counted and do not
  satisfy `must_quote`.
- Informational label: the text must speak about the official or legal VALUE of the consolidated
  text ("no tiene valor legal oficial", "no official legal value", "not the official text",
  "solo hace fe el texto publicado") or about its informational CHARACTER ("carácter / título /
  efectos informativos", "meramente informativo", "informational", "for information only").
  Repeal and force language ("sin efecto legal", "carece de validez", "sin fuerza vinculante") and
  "resumen informativo" or "an unofficial translation" are not the label.
- Which runs are scored: only infrastructure failures are left out of every rate: an API error
  (`error` set) and a budget stop (`stopped_reason: budget`). A run the circuit breaker or the
  budget never started has no transcript. A run that ended by `refusal`,
  `max_tokens`, `max_turns`, `max_tool_calls`, `token_ceiling` or any other non-normal stop is a
  model outcome: it is scored over the text it wrote (no `ANSWER:` line is incorrect; a missing
  attribution, label or quote counts against it), so a model cannot look better by never
  finishing. The main table shows, per arm, the excluded runs by reason and the scored runs that
  did not end normally by reason. Every rate is shown with its counts.
- Runs with replay misses are scored too: the final answer, attribution, label and quotes are
  graded as usual. The model sees a miss as an ordinary tool error and can cope with it, and
  leaving such runs out hid model mistakes (a tool called with an identifier nobody gave
  it) as "infrastructure" and removed a fifth of the questions from the first real run. The
  misses stay visible: the run-health table counts the runs with misses and the unrecorded
  requests, and `summary.md` lists each such run (arm, model, question, repeat, number of
  unrecorded requests, graded correct or wrong; an excluded run shows "not scored"). The caveat:
  a run with misses was answered with less information than the model asked for, so read that
  list before trusting a difference between two runs.

## Comparing two runs

`uv run python -m evals.compare RUN_DIR_A RUN_DIR_B` re-grades the `transcripts.jsonl` of two
results folders with the current graders and compares them question by question: the score of a
question is the mean over its repeats, only questions with a scored run in both arms are used, and
the report gives the mean per arm, the mean paired difference (B minus A), a bootstrap 95%
interval over questions (10 000 resamples, fixed seed), an exact two-sided sign test and the
counts of improved, same and worse questions. It starts with one line per arm (scored runs, how
many of them had replay misses, excluded runs by reason, scored runs that did not end normally by
reason) and ends with the question ids that have no scored run in each arm. Runs with replay
misses are compared like any other run, so a difference between two arms may come from what was
missing for one of them: check the count in the per-arm line.

Both folders' `run.json` must agree on the model, `clock_frozen_at`, `cassette_fingerprint` (a
SHA-256 over the sorted body file names of the cassette index) and `questions_file_sha256`.
Otherwise the command prints the differences and exits with code 2; `--force` compares anyway and
prints them as a warning.

With 40 questions only large differences (roughly 25 points or more) can be detected. Name
one primary metric before running; read the others as descriptive.

## Run it

1. Record the BOE responses the questions need (the cassette in `evals/fixtures/` ships empty):
   `uv run python -m evals.record CALLS.json`. This is the only step that touches the BOE. The
   `--check` (no network) prints, for each call, the first URL it would request and whether the
   recorder would refuse it; later requests of a call depend on earlier responses, so they cannot
   be listed. The index `cassette.json` is `{"recorded_on": "YYYY-MM-DD", "entries": [...]}`; the first
   recording sets the date and later recordings keep it. Body files must have the exact names
   the recorder generates (24 hex digits and `.body`); anything else in the index is refused.
   A later recording runs under the clock of that first date, so an entry added on another day
   fits the cassette as long as its URL does not depend on "today" (an explicit date does not);
   each entry keeps its own `recorded_at`.
   The recorder sends every request its calls make, even one the cassette already holds (it only
   keeps the first answer), so record only what is missing: put the new calls in their own file,
   check their URLs against `cassette.json` with `--check`, and set `--max-requests`.
   `recording_plan.json` lists every call recorded so far.
   The recorder always runs with the store off. A question with `"store": "on"` is recorded the
   same way: the store changes where days are kept, not which URLs are asked. What only the
   store allows, such as a scan over more than 31 days, is recorded as one `get_daily_summary`
   call per day (or scans of at most 31 days), which ask the same URLs.
2. Look at the plan; nothing is sent to any model:
   `uv run --group evals python -m evals.run --model claude-haiku-5-5 --dry-run`
3. Run it. Without `--yes` the command prints the plan and the budget and refuses to start:
   `uv run --group evals python -m evals.run --model claude-haiku-5-5 --arm current --yes`

The API key is read from the `ANTHROPIC_API_KEY` environment variable by the SDK itself. The code
never prints or stores it.

Options: `--model` (required, no default), `--arm`, `--repeats`, `--questions` (ids or categories),
`--limit N` (only the first N selected questions), `--max-usd` (2.00), `--max-turns` (15),
`--max-tool-calls` (25), `--max-question-tokens` (400 000 of uncached input, output and cache
writes; cache reads are not counted), `--max-tokens` (16 000 per response, at most 21 333, see
below), `--max-consecutive-errors` (3), `--concurrency` (2), `--out`.

The results folder (default `evals/results/<UTC time>-<arm>-<model>/`) holds `transcripts.jsonl`,
`grades.jsonl`, `summary.md` and `run.json` (settings, the SDK version, `max_retries` and timeout of
the client, `effort_and_thinking: API defaults`, the instant the clock was frozen at, the cassette
fingerprint, the SHA-256 of the question file, token totals, estimated cost, runs not run).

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
  request. The ceiling counts uncached input, output and cache-write tokens only. Cache reads are
  left out because every turn re-reads the whole conversation, so the cumulative count grows with
  turns times context and a long legitimate run would hit the ceiling; they cost a tenth of the
  input price and the dollar budget is the real guard on them.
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

## Checking the graders against real answers

The graders are heuristics, and two reviews in a row found them wrong on ordinary answers. Do not
trust any number until you have compared them with your own reading:

1. After the first real run, read N transcripts by hand: 15 is a good number, at least two per
   category (`resolve`, `read`, `history`, `amendments`, `citation`, `gazette`, `structure`).
   For each, decide yourself whether the answer is right, whether the attribution and the label
   are present, and whether each quotation is verbatim, then compare with `grades.jsonl`.
2. Record every disagreement as a new test in `tests/evals/test_graders.py` (the real answer text,
   the grade you expect) before changing a grader.

Known limits of each grader:

- `exact` polarity: the first word decides, so "No sé" is read as "no".
- `number`: the first integer wins; "Artículo 23 (antes 28 de la Ley 30/1992)" is read as 28, and
  numbers written as words ("veinte") are unparseable.
- `contains_all`: it checks words, not meaning; only the question's `forbidden` list catches a
  wrong answer that uses the right words.
- `date`: the earliest date in the answer wins, so "desde el 1 de enero de 2021 (antes 2020-12-31)"
  is read as 2021-01-01.
- Informational label: a phrase list; unusual wording is missed, statements about legal force are
  deliberately not accepted, and it cannot tell what the label is about ("esta nota es
  informativa" counts).
- Quotes: a span is any quoted text of 25 characters or more, so a short quotation is never
  checked, and a verbatim quote of the wrong passage still counts as verbatim. A quotation in
  straight quotes over several paragraphs that opens or closes in mid-line ('dice: "…',
  '…" según el BOE'), or is longer than 2 000 characters, is not found. A quotation stitched
  from separate fields of a result ("SE MODIFICA el art. 135…" from a row whose relation is
  "SE MODIFICA" and whose text is "el art. 135…") is graded not verbatim on purpose: quoted text
  must exist as written within one field.
- Attribution: a plain text match; it cannot tell whether the sentence is in a sensible place.

## Keeping results

`evals/results/` is ignored by git, so raw transcripts stay local. To commit one summary on
purpose: `git add -f evals/results/<run folder>/summary.md`.
