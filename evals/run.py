"""Command line of the evaluation suite: ``uv run --group evals python -m evals.run --model ID``.

It selects questions, prints a plan (how many runs, which arm, what the ceilings allow it to
cost), and only with ``--yes`` runs them through ``evals.runner`` against the replayed BOE
cassette, grades the transcripts with ``evals.graders`` and writes the results folder. Without
``--yes``, and with ``--dry-run``, nothing is sent to any model. There is no live mode: the BOE
is never contacted (``evals.record`` is the only command that does that).

Exit codes: 0 done, 1 usage or setup problem, 2 refused to start (no ``--yes``) or the cassette
is empty, 3 the budget stopped the run before every question ran, 4 some runs ended with an API
error, 5 the circuit breaker stopped the run (several questions in a row ended with an API
error). A budget stop wins over 5, and 5 over 4.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import re
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

from boe_insights_mcp.store import duckdb_installed
from evals.graders import Grade, grade
from evals.prices import PriceTable, estimate_cost, load_prices
from evals.prompt import (
    ARMS_DIR,
    CURRENT_ARM,
    ArmError,
    build_system_text,
    resolve_arm_text,
    text_digest,
)
from evals.questions import QUESTIONS_PATH, Question, QuestionFileError, load_questions
from evals.replay import DEFAULT_CASSETTE_DIR, Cassette, cassette_fingerprint, frozen_instant
from evals.report import render_markdown, summarise
from evals.runner import (
    DEFAULT_MAX_CONSECUTIVE_ERRORS,
    DEFAULT_MAX_TOKENS,
    MAX_NONSTREAMING_TOKENS,
    ModelClient,
    RunSettings,
    SessionFactory,
    SuiteResult,
    open_replay_session,
    run_suite,
    tool_definitions,
)
from evals.transcript import Transcript, Usage

__all__ = [
    "EXIT_BUDGET",
    "EXIT_CIRCUIT",
    "EXIT_ERRORS",
    "EXIT_OK",
    "EXIT_REFUSED",
    "EXIT_SETUP",
    "Plan",
    "build_parser",
    "main",
    "select_questions",
]

EXIT_OK = 0
EXIT_SETUP = 1
EXIT_REFUSED = 2
EXIT_BUDGET = 3
EXIT_ERRORS = 4
EXIT_CIRCUIT = 5

RESULTS_DIR = Path(__file__).with_name("results")
_PER_MILLION = 1_000_000

ModelClientFactory = Callable[[], ModelClient]


def build_parser() -> argparse.ArgumentParser:
    """The argument parser; ``--model`` has no default so a paid model is never chosen silently."""
    parser = argparse.ArgumentParser(
        prog="python -m evals.run",
        description="Run the evaluation questions against a model, over the replayed BOE cassette.",
    )
    parser.add_argument("--model", required=True, help="Model id, e.g. claude-haiku-5-5.")
    parser.add_argument(
        "--arm", default=CURRENT_ARM, help="current, none, or the name of evals/arms/NAME.txt."
    )
    parser.add_argument("--repeats", type=int, default=1, help="Runs per question (default 1).")
    parser.add_argument(
        "--questions",
        nargs="+",
        metavar="ID_OR_CATEGORY",
        help="Only these question ids or categories (default: all).",
    )
    parser.add_argument(
        "--limit",
        type=int,
        help="Run only the first N selected questions (a cheap first paid check).",
    )
    parser.add_argument("--max-usd", type=float, default=2.00, help="Budget (default 2.00).")
    parser.add_argument("--max-turns", type=int, default=15, help="Model responses per question.")
    parser.add_argument("--max-tool-calls", type=int, default=25, help="Tool calls per question.")
    parser.add_argument(
        "--max-question-tokens",
        type=int,
        default=RunSettings.max_question_tokens,
        help="Ceiling on the tokens of one question billed at full price or more: uncached "
        "input, output and cache writes. Cache reads are not counted; --max-usd guards them.",
    )
    parser.add_argument(
        "--max-tokens",
        type=int,
        default=DEFAULT_MAX_TOKENS,
        help=f"max_tokens of each request, at most {MAX_NONSTREAMING_TOKENS:,}; thinking counts "
        "against it.",
    )
    parser.add_argument(
        "--max-consecutive-errors",
        type=int,
        default=DEFAULT_MAX_CONSECUTIVE_ERRORS,
        help="Stop after this many questions in a row ending with an API error (default 3).",
    )
    parser.add_argument("--concurrency", type=int, default=2, help="Questions at once.")
    parser.add_argument("--out", type=Path, help="Results folder (default: evals/results/...).")
    parser.add_argument("--dry-run", action="store_true", help="Print the plan; call no model.")
    parser.add_argument("--yes", action="store_true", help="Confirm a paid run.")
    # The three below exist for tests and for experiments with another folder.
    parser.add_argument("--cassette-dir", type=Path, default=DEFAULT_CASSETTE_DIR)
    parser.add_argument("--questions-file", type=Path, default=QUESTIONS_PATH)
    parser.add_argument("--arms-dir", type=Path, default=ARMS_DIR)
    return parser


def select_questions(questions: Sequence[Question], wanted: Sequence[str] | None) -> list[Question]:
    """The questions whose id or category is in ``wanted`` (all of them when it is ``None``).

    Raises ``ValueError`` naming every token that matches nothing, so a typo cannot silently
    shrink a paid run.
    """
    if not wanted:
        return list(questions)
    known = {question.id for question in questions} | {question.category for question in questions}
    unknown = [token for token in wanted if token not in known]
    if unknown:
        raise ValueError(f"no question or category named: {', '.join(unknown)}")
    return [q for q in questions if q.id in wanted or q.category in wanted]


@dataclass(frozen=True)
class Plan:
    """What a run would do and the most it could cost, before anything is sent."""

    questions: int
    repeats: int
    model: str
    arm: str
    arm_digest: str
    arm_length: int | None
    system_length: int
    tools: int
    tools_characters: int
    ceiling_tokens: int
    upper_bound_usd: float
    max_usd: float
    prices_checked_on: str
    cassette_entries: int
    clock_frozen_at: datetime | None
    cassette_fingerprint: str
    store_questions: int = 0
    """Questions that run with a DuckDB store of their own (``Question.store``)."""

    @property
    def runs(self) -> int:
        """Total runs: questions times repeats."""
        return self.questions * self.repeats

    def lines(self) -> list[str]:
        """The plan as text for the terminal."""
        arm_text = "no text" if self.arm_length is None else f"{self.arm_length} characters"
        return [
            f"Model: {self.model}",
            f"Arm: {self.arm} (text hash {self.arm_digest}, {arm_text})",
            f"Runs: {self.questions} questions x {self.repeats} repeats = {self.runs}",
            f"Tools sent each turn: {self.tools} ({self.tools_characters:,} characters of "
            f"definitions, plus {self.system_length:,} characters of system text)",
            f"Cassette: {self.cassette_entries} recordings (BOE is never contacted); "
            + (
                f"clock frozen at {self.clock_frozen_at.isoformat()}"
                if self.clock_frozen_at
                else "clock not frozen (no recording date)"
            ),
            f"Store: {self.store_questions} of {self.questions} questions run with a fresh "
            "temporary DuckDB store each; the rest with the store off",
            f"Ceiling per question: {self.ceiling_tokens:,} tokens (uncached input, output and "
            "cache writes; cache reads are not counted, the budget guards them)",
            f"Worst case from the ceilings (every ceiling token billed as output; cache reads "
            f"are not bounded by them): "
            f"${self.upper_bound_usd:,.2f}; prices checked {self.prices_checked_on}",
            f"Budget: ${self.max_usd:.2f}; checked before every request, so a run in flight "
            "stops at its next one",
        ]


def _worst_rate(table: PriceTable, model: str) -> float:
    """The highest output price per token of ``model``, over its tiers."""
    price = table.models[model]
    rates = [price.output, *([price.long_prompt.output] if price.long_prompt else [])]
    return max(rates) / _PER_MILLION


def _sum_usage(transcripts: Sequence[Transcript]) -> Usage:
    """The token totals of many transcripts."""
    total = Usage()
    for transcript in transcripts:
        total.input_tokens += transcript.usage.input_tokens
        total.output_tokens += transcript.usage.output_tokens
        total.cache_read_input_tokens += transcript.usage.cache_read_input_tokens
        total.cache_creation_input_tokens += transcript.usage.cache_creation_input_tokens
    return total


def _default_model_client() -> ModelClient:
    """The real Anthropic client; imported only here so a dry run never needs the SDK."""
    from evals.anthropic_client import AnthropicModelClient

    return AnthropicModelClient()


def _default_out_dir(arm: str, model: str) -> Path:
    """``evals/results/<UTC timestamp>-<arm>-<model>/``."""
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", f"{arm}-{model}")
    return RESULTS_DIR / f"{stamp}-{safe}"


async def _make_plan(
    args: argparse.Namespace,
    questions: Sequence[Question],
    table: PriceTable,
    session_factory: SessionFactory,
) -> Plan:
    """Open one throwaway session to read the instructions and tools, then work out the plan."""
    async with session_factory() as session:
        arm_text = resolve_arm_text(args.arm, session.instructions, args.arms_dir)
        system_text = build_system_text(arm_text, session.server_name)
        definitions = tool_definitions(await session.server.list_tools())
    runs = len(questions) * args.repeats
    cassette = Cassette.load(args.cassette_dir)
    return Plan(
        questions=len(questions),
        repeats=args.repeats,
        model=args.model,
        arm=args.arm,
        arm_digest=text_digest(arm_text),
        arm_length=None if arm_text is None else len(arm_text),
        system_length=len(system_text),
        tools=len(definitions),
        tools_characters=len(json.dumps(definitions, ensure_ascii=False)),
        ceiling_tokens=args.max_question_tokens,
        upper_bound_usd=runs * args.max_question_tokens * _worst_rate(table, args.model),
        max_usd=args.max_usd,
        prices_checked_on=table.checked_on.isoformat(),
        cassette_entries=len(cassette.entries),
        clock_frozen_at=frozen_instant(cassette.recorded_on),
        cassette_fingerprint=cassette_fingerprint(cassette),
        store_questions=sum(question.store == "on" for question in questions),
    )


def _write_results(
    out_dir: Path,
    questions: Sequence[Question],
    result: SuiteResult,
    args: argparse.Namespace,
    plan: Plan,
    table: PriceTable,
    started: datetime,
    exit_code: int,
    client_record: dict[str, Any],
) -> None:
    """Write ``grades.jsonl``, ``summary.md`` and ``run.json`` (transcripts are already there)."""
    by_id = {question.id: question for question in questions}
    graded: list[tuple[Grade, Transcript]] = []
    failed = [t for t in result.transcripts if t.error is not None]
    for transcript in result.transcripts:
        # Every run is graded, partial ones included, and ``summarise`` takes the runs that failed
        # for infrastructure reasons (an API error, a budget stop) out of the rates itself and
        # lists them apart. Runs with replay misses stay in the rates and are listed apart too.
        graded.append((grade(by_id[transcript.question_id], transcript), transcript))
    (out_dir / "grades.jsonl").write_text(
        "".join(g.model_dump_json() + "\n" for g, _ in graded), encoding="utf-8"
    )
    notes = [
        f"Estimated cost: ${result.cost_usd:.4f} (prices checked {plan.prices_checked_on}).",
        f"Runs: {len(result.transcripts)} done, {len(result.not_run)} not run, "
        f"{len(failed)} failed with an API error (listed apart, not scored).",
    ]
    if result.budget_exhausted:
        notes.append(f"STOPPED by the budget of ${args.max_usd:.2f}; the table is partial.")
    if result.circuit_broken:
        notes.append(
            f"STOPPED by the circuit breaker: {args.max_consecutive_errors} runs in a row ended "
            "with an API error; the table is partial."
        )
    misses = sorted({miss for t in result.transcripts for miss in t.replay_misses})
    if misses:
        notes.append(f"{len(misses)} requests had no recording; see replay_misses in transcripts.")
    (out_dir / "summary.md").write_text(
        f"# {args.model}, arm {args.arm}\n\n"
        + render_markdown(summarise(graded))
        + "\n"
        + "\n".join(f"- {note}" for note in notes)
        + "\n",
        encoding="utf-8",
    )
    record: dict[str, Any] = {
        "started": started.isoformat(),
        "finished": datetime.now(UTC).isoformat(),
        "exit_code": exit_code,
        "settings": {
            "model": args.model,
            "arm": args.arm,
            "arm_text_hash": plan.arm_digest,
            "arm_text_characters": plan.arm_length,
            "repeats": args.repeats,
            "questions": [question.id for question in questions],
            "concurrency": args.concurrency,
            "max_usd": args.max_usd,
            "max_turns": args.max_turns,
            "max_tool_calls": args.max_tool_calls,
            "max_question_tokens": args.max_question_tokens,
            "max_tokens": args.max_tokens,
            "limit": args.limit,
            "max_consecutive_errors": args.max_consecutive_errors,
            "effort_and_thinking": "API defaults (not set by the runner)",
            "cassette_dir": str(args.cassette_dir),
            "store_questions": [question.id for question in questions if question.store == "on"],
        },
        "client": client_record,
        "clock_frozen_at": plan.clock_frozen_at.isoformat() if plan.clock_frozen_at else None,
        # With the model, these tell ``evals.compare`` whether two runs saw the same recordings
        # and the same questions; it refuses to compare runs that differ in any of them.
        "cassette_fingerprint": plan.cassette_fingerprint,
        "questions_file_sha256": hashlib.sha256(args.questions_file.read_bytes()).hexdigest(),
        "tokens": _sum_usage(result.transcripts).model_dump(),
        "estimated_cost_usd": result.cost_usd,
        "prices": {"source_url": table.source_url, "checked_on": table.checked_on.isoformat()},
        "runs_done": len(result.transcripts),
        "runs_failed": [(t.question_id, t.repeat, t.error) for t in failed],
        "not_run": result.not_run,
        "budget_exhausted": result.budget_exhausted,
        "circuit_broken": result.circuit_broken,
    }
    (out_dir / "run.json").write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")


def main(
    argv: Sequence[str] | None = None,
    *,
    model_client_factory: ModelClientFactory | None = None,
    session_factory: SessionFactory | None = None,
    out: Callable[[str], None] = print,
) -> int:
    """Run the command and return its exit code.

    ``model_client_factory`` and ``session_factory`` are for tests: the first stands in for the
    Anthropic client (it is only called when a paid run really starts), the second for the
    replayed server.
    """
    args = build_parser().parse_args(sys.argv[1:] if argv is None else argv)
    try:
        everything = load_questions(args.questions_file)
        questions = select_questions(everything.questions, args.questions)
    except (QuestionFileError, ValueError) as error:
        out(f"error: {error}")
        return EXIT_SETUP
    if not questions:
        out(f"error: no questions to run: {args.questions_file} has {len(everything.questions)}")
        return EXIT_SETUP
    if args.repeats < 1:
        out("error: --repeats must be at least 1")
        return EXIT_SETUP
    if args.limit is not None and args.limit < 1:
        out("error: --limit must be at least 1")
        return EXIT_SETUP
    if not 1 <= args.max_tokens <= MAX_NONSTREAMING_TOKENS:
        out(
            f"error: --max-tokens must be between 1 and {MAX_NONSTREAMING_TOKENS:,}: the SDK "
            "refuses larger non-streaming requests (see evals/README.md)"
        )
        return EXIT_SETUP
    if args.max_consecutive_errors < 1:
        out("error: --max-consecutive-errors must be at least 1")
        return EXIT_SETUP
    if args.limit is not None:
        questions = questions[: args.limit]
    needs_store = [question.id for question in questions if question.store == "on"]
    if needs_store and not duckdb_installed():
        # Refused here, before anything is paid: each such run would otherwise end with an error
        # (``StoreUnavailable``), and three in a row would trip the circuit breaker.
        out(
            f"error: {', '.join(needs_store)} run with the store on, but duckdb is not installed; "
            "install the dev group (uv sync --all-groups) or leave those questions out"
        )
        return EXIT_SETUP
    table = load_prices()
    if estimate_cost(Usage(), args.model, table) is None:
        known = ", ".join(sorted(table.models))
        out(f"error: no price for {args.model!r} in evals/prices.json (known: {known})")
        return EXIT_SETUP
    factory = session_factory or open_replay_session(args.cassette_dir)
    try:
        plan = asyncio.run(_make_plan(args, questions, table, factory))
    except ArmError as error:
        out(f"error: {error}")
        return EXIT_SETUP
    for line in plan.lines():
        out(line)
    if args.dry_run:
        out("Dry run: no model was called.")
        return EXIT_OK
    if session_factory is None and plan.cassette_entries == 0:
        out(
            f"error: the cassette in {args.cassette_dir} is empty, so recordings are missing. "
            "Record them first with `python -m evals.record` (see evals/README.md)."
        )
        return EXIT_REFUSED
    if not args.yes:
        out("Not started: this would send paid requests. Add --yes to run it.")
        return EXIT_REFUSED
    return _run(args, questions, plan, table, factory, model_client_factory, out)


def _run(
    args: argparse.Namespace,
    questions: Sequence[Question],
    plan: Plan,
    table: PriceTable,
    session_factory: SessionFactory,
    model_client_factory: ModelClientFactory | None,
    out: Callable[[str], None],
) -> int:
    """The paid part: build the client, run the suite, write the results, pick the exit code."""
    try:
        model_client = (model_client_factory or _default_model_client)()
    except ImportError:
        out("error: the anthropic package is missing; run with `uv run --group evals`.")
        return EXIT_SETUP
    out_dir = args.out or _default_out_dir(args.arm, args.model)
    out_dir.mkdir(parents=True, exist_ok=True)
    started = datetime.now(UTC)
    settings = RunSettings(
        model=args.model,
        arm=args.arm,
        max_turns=args.max_turns,
        max_tool_calls=args.max_tool_calls,
        max_question_tokens=args.max_question_tokens,
        max_tokens=args.max_tokens,
        arms_dir=args.arms_dir,
    )
    with (out_dir / "transcripts.jsonl").open("w", encoding="utf-8") as sink:

        def save(transcript: Transcript) -> None:
            """Append and flush one transcript, so an interrupted run keeps what finished."""
            sink.write(transcript.model_dump_json() + "\n")
            sink.flush()

        result = asyncio.run(
            run_suite(
                questions,
                settings=settings,
                model_client=model_client,
                session_factory=session_factory,
                repeats=args.repeats,
                concurrency=args.concurrency,
                max_usd=args.max_usd,
                on_transcript=save,
                max_consecutive_errors=args.max_consecutive_errors,
            )
        )
    if result.budget_exhausted:
        code = EXIT_BUDGET
    elif result.circuit_broken:
        code = EXIT_CIRCUIT
    elif any(t.error is not None for t in result.transcripts):
        code = EXIT_ERRORS
    else:
        code = EXIT_OK
    # Only the real adapter can say which SDK and settings it uses; a test double need not.
    describe: Any = getattr(model_client, "describe", None)
    client_record: dict[str, Any] = {"note": "client does not describe itself"}
    if callable(describe):
        client_record = cast("dict[str, Any]", describe())
    _write_results(out_dir, questions, result, args, plan, table, started, code, client_record)
    out(f"Results in {out_dir}: estimated cost ${result.cost_usd:.4f}, exit code {code}.")
    if result.budget_exhausted:
        out(f"Budget of ${args.max_usd:.2f} reached: {len(result.not_run)} runs were not run.")
    if result.circuit_broken:
        out(
            f"Stopped: {args.max_consecutive_errors} runs in a row ended with an API error, so "
            f"{len(result.not_run)} runs were not started. Look at the error in transcripts.jsonl "
            "before running again."
        )
    return code


if __name__ == "__main__":
    raise SystemExit(main())
