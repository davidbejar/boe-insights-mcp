"""Tests of the ``evals.run`` command: its plan, its gates, its exit codes and its results folder.

No test builds an Anthropic client: the default factory is replaced by one that fails the test,
and a scripted model is injected where a run is meant to happen.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest

from evals import run
from evals.prompt import text_digest
from evals.run import (
    EXIT_BUDGET,
    EXIT_CIRCUIT,
    EXIT_ERRORS,
    EXIT_OK,
    EXIT_REFUSED,
    EXIT_SETUP,
    main,
    select_questions,
)
from evals.runner import ModelClient, open_replay_session
from evals.transcript import Transcript, Usage
from tests.evals.support import (
    READ_ARTICLE,
    Loader,
    StubModel,
    final,
    question,
    record_tiny_cassette,
    tool_turn,
    write_questions,
)

MODEL = "claude-haiku-5-5"


@pytest.fixture(autouse=True)
def no_real_client(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make building the real Anthropic client fail the test that tries it."""

    def refuse() -> ModelClient:
        raise AssertionError("a test tried to build the real Anthropic client")

    monkeypatch.setattr(run, "_default_model_client", refuse)


@pytest.fixture
async def cassette(tmp_path: Path, load_fixture: Loader) -> Path:
    """A cassette with ``read_article`` and ``get_law_overview`` of Ley 40/2015."""
    directory = tmp_path / "cassette"
    await record_tiny_cassette(directory, load_fixture)
    return directory


@pytest.fixture
def questions_file(tmp_path: Path) -> Path:
    """Three questions, two of them in the ``read`` category and one in ``history``."""
    history = question("q-hist").model_copy(update={"category": "history"})
    return write_questions(tmp_path / "q.json", [question("q-a"), question("q-b"), history])


class Calls:
    """A model factory that counts how often it is asked for a client."""

    def __init__(self, model: StubModel | None = None) -> None:
        """Hand out ``model`` (or a fresh scripted one that answers at once)."""
        self.model = model or StubModel(final("42"))
        self.built = 0

    def __call__(self) -> StubModel:
        """Build the client."""
        self.built += 1
        return self.model


def command(
    cassette: Path, questions_file: Path, tmp_path: Path, *extra: str
) -> tuple[list[str], list[str]]:
    """The base command line (the arguments) and an empty output buffer."""
    args = [
        "--model",
        MODEL,
        "--questions-file",
        str(questions_file),
        "--cassette-dir",
        str(cassette),
        "--out",
        str(tmp_path / "out"),
        *extra,
    ]
    return args, []


def test_the_model_has_no_default() -> None:
    with pytest.raises(SystemExit) as stop:
        run.build_parser().parse_args([])

    assert stop.value.code == 2


def test_selecting_by_id_or_category_and_a_typo_is_an_error() -> None:
    questions = [question("q-a"), question("q-b").model_copy(update={"category": "history"})]

    assert [q.id for q in select_questions(questions, ["history"])] == ["q-b"]
    assert [q.id for q in select_questions(questions, ["q-a", "history"])] == ["q-a", "q-b"]
    assert len(select_questions(questions, None)) == 2
    with pytest.raises(ValueError, match="q-typo"):
        select_questions(questions, ["q-typo"])


def test_a_dry_run_prints_the_plan_and_calls_no_model(
    cassette: Path, questions_file: Path, tmp_path: Path
) -> None:
    args, lines = command(cassette, questions_file, tmp_path, "--dry-run", "--repeats", "2")
    model = Calls()

    code = main(args, model_client_factory=model, out=lines.append)

    text = "\n".join(lines)
    assert code == EXIT_OK
    assert model.built == 0
    assert "3 questions x 2 repeats = 6" in text
    assert "Arm: current (text hash" in text
    assert re.search(r"Tools sent each turn: [1-9]\d* \(", text)
    assert "Dry run: no model was called." in text
    assert not (tmp_path / "out").exists()


def test_the_plan_shows_the_arm_text_hash_and_length(
    cassette: Path, questions_file: Path, tmp_path: Path
) -> None:
    arms = tmp_path / "arms"
    arms.mkdir()
    (arms / "mine.txt").write_text("Twelve chars", encoding="utf-8")
    args, lines = command(
        cassette, questions_file, tmp_path, "--dry-run", "--arm", "mine", "--arms-dir", str(arms)
    )

    main(args, out=lines.append)

    text = "\n".join(lines)
    assert f"text hash {text_digest('Twelve chars')}, 12 characters" in text


def test_the_plan_for_the_none_arm_says_there_is_no_text(
    cassette: Path, questions_file: Path, tmp_path: Path
) -> None:
    args, lines = command(cassette, questions_file, tmp_path, "--dry-run", "--arm", "none")

    main(args, out=lines.append)

    assert "Arm: none (text hash -, no text)" in "\n".join(lines)


def test_the_upper_bound_follows_the_ceilings(
    cassette: Path, questions_file: Path, tmp_path: Path
) -> None:
    args, lines = command(
        cassette,
        questions_file,
        tmp_path,
        "--dry-run",
        "--max-question-tokens",
        "1000000",
    )

    main(args, out=lines.append)

    # 3 runs x 1M tokens x the highest haiku output price (2.50 per million).
    assert "$7.50" in "\n".join(lines)


def test_a_dry_run_works_with_an_empty_cassette(questions_file: Path, tmp_path: Path) -> None:
    empty = tmp_path / "empty"
    args, lines = command(empty, questions_file, tmp_path, "--dry-run")

    assert main(args, out=lines.append) == EXIT_OK
    assert "Cassette: 0 recordings" in "\n".join(lines)


def test_without_yes_it_prints_the_plan_and_budget_and_refuses(
    cassette: Path, questions_file: Path, tmp_path: Path
) -> None:
    args, lines = command(cassette, questions_file, tmp_path, "--max-usd", "1.25")
    model = Calls()

    code = main(args, model_client_factory=model, out=lines.append)

    text = "\n".join(lines)
    assert code == EXIT_REFUSED
    assert model.built == 0
    assert "Budget: $1.25" in text
    assert "Add --yes" in text
    assert not (tmp_path / "out").exists()


def test_an_empty_cassette_says_recordings_are_missing_and_exits(
    questions_file: Path, tmp_path: Path
) -> None:
    args, lines = command(tmp_path / "empty", questions_file, tmp_path, "--yes")
    model = Calls()

    code = main(args, model_client_factory=model, out=lines.append)

    assert code == EXIT_REFUSED
    assert model.built == 0
    assert "recordings are missing" in "\n".join(lines)


def test_a_model_without_a_price_is_a_setup_error(
    cassette: Path, questions_file: Path, tmp_path: Path
) -> None:
    args, lines = command(cassette, questions_file, tmp_path, "--yes")
    args[1] = "claude-unknown"

    assert main(args, out=lines.append) == EXIT_SETUP
    assert "no price" in "\n".join(lines)


def test_an_unknown_arm_file_is_a_setup_error(
    cassette: Path, questions_file: Path, tmp_path: Path
) -> None:
    args, lines = command(
        cassette, questions_file, tmp_path, "--arm", "ghost", "--arms-dir", str(tmp_path)
    )

    assert main(args, out=lines.append) == EXIT_SETUP
    assert "ghost" in "\n".join(lines)


def test_an_unknown_question_filter_is_a_setup_error(
    cassette: Path, questions_file: Path, tmp_path: Path
) -> None:
    args, lines = command(cassette, questions_file, tmp_path, "--questions", "q-typo")

    assert main(args, out=lines.append) == EXIT_SETUP
    assert "q-typo" in "\n".join(lines)


def test_a_full_run_writes_the_results_folder(
    cassette: Path, questions_file: Path, tmp_path: Path
) -> None:
    args, lines = command(
        cassette, questions_file, tmp_path, "--yes", "--questions", "read", "--concurrency", "1"
    )
    model = Calls(
        StubModel(
            tool_turn("t", "read_article", READ_ARTICLE, usage=Usage(input_tokens=100)),
            final("42", usage=Usage(output_tokens=40, cache_read_input_tokens=7)),
        )
    )

    code = main(
        args,
        model_client_factory=model,
        session_factory=open_replay_session(cassette),
        out=lines.append,
    )

    out = tmp_path / "out"
    assert code == EXIT_OK
    assert model.built == 1
    assert sorted(path.name for path in out.iterdir()) == [
        "grades.jsonl",
        "run.json",
        "summary.md",
        "transcripts.jsonl",
    ]
    transcripts = [Transcript.model_validate_json(x) for x in (out / "transcripts.jsonl").open()]
    assert [t.question_id for t in transcripts] == ["q-a", "q-b"]
    grades = [json.loads(x) for x in (out / "grades.jsonl").open()]
    assert [g["correct"] for g in grades] == [True, True]
    record: dict[str, Any] = json.loads((out / "run.json").read_text())
    assert record["settings"]["model"] == MODEL
    assert record["settings"]["arm"] == "current"
    assert record["settings"]["max_usd"] == 2.0
    assert record["settings"]["effort_and_thinking"].startswith("API defaults")
    # The script's last step repeats, so the second question is one 40-token answer.
    assert record["tokens"] == {
        "input_tokens": 100,
        "output_tokens": 80,
        "cache_read_input_tokens": 14,
        "cache_creation_input_tokens": 0,
    }
    assert record["estimated_cost_usd"] > 0
    assert record["not_run"] == []
    assert record["exit_code"] == EXIT_OK
    assert "claude-haiku-5-5, arm current" in (out / "summary.md").read_text()


def test_the_budget_stops_the_run_marks_the_rest_not_run_and_exits_nonzero(
    cassette: Path, questions_file: Path, tmp_path: Path
) -> None:
    args, lines = command(
        cassette, questions_file, tmp_path, "--yes", "--max-usd", "0.50", "--concurrency", "1"
    )
    model = Calls(StubModel(final("42", usage=Usage(output_tokens=1_200_000))))

    code = main(
        args,
        model_client_factory=model,
        session_factory=open_replay_session(cassette),
        out=lines.append,
    )

    record = json.loads((tmp_path / "out" / "run.json").read_text())
    assert code == EXIT_BUDGET
    assert record["budget_exhausted"] is True
    assert record["not_run"] == [["q-b", 0], ["q-hist", 0]]
    assert record["runs_done"] == 1
    assert "STOPPED by the budget" in (tmp_path / "out" / "summary.md").read_text()
    assert "were not run" in "\n".join(lines)


def test_api_errors_are_recorded_listed_and_exit_with_their_own_code(
    cassette: Path, questions_file: Path, tmp_path: Path
) -> None:
    args, lines = command(cassette, questions_file, tmp_path, "--yes", "--concurrency", "1")
    model = Calls(StubModel(RuntimeError("down"), final("42")))

    code = main(
        args,
        model_client_factory=model,
        session_factory=open_replay_session(cassette),
        out=lines.append,
    )

    out = tmp_path / "out"
    record = json.loads((out / "run.json").read_text())
    assert code == EXIT_ERRORS
    assert record["runs_failed"] == [["q-a", 0, "RuntimeError: down"]]
    assert len((out / "grades.jsonl").read_text().splitlines()) == 3
    assert "1 failed with an API error" in (out / "summary.md").read_text()


def test_the_default_results_folder_is_named_from_the_time_arm_and_model() -> None:
    folder = run._default_out_dir("current", "claude-haiku-5-5")

    assert folder.parent.name == "results"
    assert folder.name.endswith("Z-current-claude-haiku-5-5")


def test_an_empty_question_file_and_zero_repeats_are_setup_errors(
    cassette: Path, tmp_path: Path, questions_file: Path
) -> None:
    empty = write_questions(tmp_path / "none.json", [])
    args, lines = command(cassette, empty, tmp_path, "--dry-run")
    assert main(args, out=lines.append) == EXIT_SETUP
    assert "has 0" in "\n".join(lines)

    args, lines = command(cassette, questions_file, tmp_path, "--dry-run", "--repeats", "0")
    assert main(args, out=lines.append) == EXIT_SETUP
    assert "--repeats" in "\n".join(lines)


# --limit: the smoke run.


def test_limit_runs_only_the_first_n_selected_questions(
    cassette: Path, questions_file: Path, tmp_path: Path
) -> None:
    args, lines = command(cassette, questions_file, tmp_path, "--dry-run", "--limit", "2")

    assert main(args, out=lines.append) == EXIT_OK
    assert "2 questions x 1 repeats = 2" in "\n".join(lines)


def test_limit_applies_after_the_selection(
    cassette: Path, questions_file: Path, tmp_path: Path
) -> None:
    args, lines = command(
        cassette,
        questions_file,
        tmp_path,
        "--yes",
        "--questions",
        "history",
        "read",
        "--limit",
        "1",
    )
    model = Calls()

    main(
        args,
        model_client_factory=model,
        session_factory=open_replay_session(cassette),
        out=lines.append,
    )

    record = json.loads((tmp_path / "out" / "run.json").read_text())
    assert record["settings"]["questions"] == ["q-a"]
    assert record["settings"]["limit"] == 1


@pytest.mark.parametrize("value", ["0", "-1"])
def test_a_limit_below_one_is_a_setup_error(
    cassette: Path, questions_file: Path, tmp_path: Path, value: str
) -> None:
    args, lines = command(cassette, questions_file, tmp_path, "--dry-run", "--limit", value)

    assert main(args, out=lines.append) == EXIT_SETUP
    assert "--limit" in "\n".join(lines)


# --max-tokens above what the SDK sends without streaming.


def test_max_tokens_above_the_non_streaming_limit_is_refused_up_front(
    cassette: Path, questions_file: Path, tmp_path: Path
) -> None:
    args, lines = command(cassette, questions_file, tmp_path, "--dry-run", "--max-tokens", "21334")

    assert main(args, out=lines.append) == EXIT_SETUP
    assert "21,333" in "\n".join(lines)


def test_the_limit_itself_is_accepted(cassette: Path, questions_file: Path, tmp_path: Path) -> None:
    args, lines = command(cassette, questions_file, tmp_path, "--dry-run", "--max-tokens", "21333")

    assert main(args, out=lines.append) == EXIT_OK


# The circuit breaker.


def test_repeated_api_errors_stop_the_run_with_their_own_exit_code_and_message(
    cassette: Path, questions_file: Path, tmp_path: Path
) -> None:
    args, lines = command(cassette, questions_file, tmp_path, "--yes", "--concurrency", "1")
    model = Calls(StubModel(RuntimeError("400 bad request")))
    args += ["--max-consecutive-errors", "2"]

    code = main(
        args,
        model_client_factory=model,
        session_factory=open_replay_session(cassette),
        out=lines.append,
    )

    record = json.loads((tmp_path / "out" / "run.json").read_text())
    assert code == EXIT_CIRCUIT != EXIT_ERRORS
    assert len(model.model.requests) == 2
    assert record["circuit_broken"] is True
    assert record["not_run"] == [["q-hist", 0]]
    assert "2 runs in a row ended with an API error" in "\n".join(lines)
    assert "STOPPED" in (tmp_path / "out" / "summary.md").read_text()


# What run.json records about the client, the clock and the limit.


class DescribedStub(StubModel):
    """A scripted model that describes its client settings like the real adapter."""

    def describe(self) -> dict[str, Any]:
        """Fixed settings."""
        return {"sdk_version": "9.9", "max_retries": 3, "timeout_seconds": 900.0}


def test_run_json_records_the_client_settings_and_the_frozen_clock(
    cassette: Path, questions_file: Path, tmp_path: Path
) -> None:
    index = cassette / "cassette.json"
    document = json.loads(index.read_text())
    document["recorded_on"] = "2020-06-15"
    index.write_text(json.dumps(document))
    args, lines = command(cassette, questions_file, tmp_path, "--yes", "--limit", "1")

    main(
        args,
        model_client_factory=lambda: DescribedStub(final("42")),
        session_factory=open_replay_session(cassette),
        out=lines.append,
    )

    record = json.loads((tmp_path / "out" / "run.json").read_text())
    assert record["client"] == {"sdk_version": "9.9", "max_retries": 3, "timeout_seconds": 900.0}
    assert record["clock_frozen_at"] == "2020-06-15T12:00:00+00:00"
    assert "2020-06-15" in "\n".join(lines)


def test_run_json_says_when_the_client_cannot_describe_itself(
    cassette: Path, questions_file: Path, tmp_path: Path
) -> None:
    args, lines = command(cassette, questions_file, tmp_path, "--yes", "--limit", "1")

    main(
        args,
        model_client_factory=Calls(),
        session_factory=open_replay_session(cassette),
        out=lines.append,
    )

    record = json.loads((tmp_path / "out" / "run.json").read_text())
    assert "client" in record
    assert "sdk_version" not in record["client"]


def test_run_json_records_the_cassette_fingerprint_and_the_question_file_hash(
    cassette: Path, questions_file: Path, tmp_path: Path
) -> None:
    import hashlib

    from evals.replay import Cassette, cassette_fingerprint

    args, lines = command(cassette, questions_file, tmp_path, "--yes", "--limit", "1")

    main(
        args,
        model_client_factory=lambda: StubModel(final("42")),
        session_factory=open_replay_session(cassette),
        out=lines.append,
    )

    record = json.loads((tmp_path / "out" / "run.json").read_text())
    assert record["cassette_fingerprint"] == cassette_fingerprint(Cassette.load(cassette))
    assert (
        record["questions_file_sha256"] == hashlib.sha256(questions_file.read_bytes()).hexdigest()
    )


def store_questions_file(tmp_path: Path) -> Path:
    """Two questions, the second of which runs with the store on."""
    return write_questions(
        tmp_path / "store-q.json", [question("q-off"), question("q-on", store=True)]
    )


def test_the_plan_counts_the_cases_that_run_with_the_store(
    cassette: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A dry run builds no session, so duckdb only has to look installed.
    monkeypatch.setattr(run, "duckdb_installed", lambda: True)
    args, lines = command(cassette, store_questions_file(tmp_path), tmp_path, "--dry-run")

    code = main(args, model_client_factory=Calls(), out=lines.append)

    assert code == EXIT_OK
    assert any(line.startswith("Store: 1 of 2 questions") for line in lines)


def test_a_store_case_without_duckdb_is_a_setup_error_before_any_model_is_built(
    cassette: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(run, "duckdb_installed", lambda: False)
    model = Calls()

    for extra in (("--dry-run",), ("--yes",)):
        args, lines = command(cassette, store_questions_file(tmp_path), tmp_path, *extra)
        code = main(args, model_client_factory=model, out=lines.append)
        assert code == EXIT_SETUP
        assert "q-on" in "\n".join(lines) and "duckdb" in "\n".join(lines)

    assert model.built == 0


def test_without_duckdb_questions_with_the_store_off_still_run(
    cassette: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(run, "duckdb_installed", lambda: False)
    args, lines = command(
        cassette, store_questions_file(tmp_path), tmp_path, "--dry-run", "--questions", "q-off"
    )

    assert main(args, model_client_factory=Calls(), out=lines.append) == EXIT_OK


def test_run_json_lists_the_cases_that_ran_with_the_store(cassette: Path, tmp_path: Path) -> None:
    pytest.importorskip("duckdb")  # the store case opens a real store session
    args, lines = command(cassette, store_questions_file(tmp_path), tmp_path, "--yes")

    code = main(
        args,
        model_client_factory=lambda: StubModel(final("42")),
        session_factory=open_replay_session(cassette),
        out=lines.append,
    )

    assert code == EXIT_OK
    record = json.loads((tmp_path / "out" / "run.json").read_text())
    assert record["settings"]["store_questions"] == ["q-on"]
    transcripts = (tmp_path / "out" / "transcripts.jsonl").read_text().splitlines()
    assert all(json.loads(line)["error"] is None for line in transcripts)
