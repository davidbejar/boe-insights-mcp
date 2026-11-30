"""Tests of the price table and the cost estimate."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from evals.prices import PRICES_PATH, PriceTable, estimate_cost, load_prices
from evals.transcript import Usage


def test_the_shipped_table_has_a_source_a_date_and_the_three_models() -> None:
    table = load_prices()

    assert table.source_url.startswith("https://")
    assert table.checked_on.year >= 2026
    assert set(table.models) == {"claude-haiku-5-5", "claude-sonnet-5-5", "claude-opus-5-5"}


def test_cost_adds_the_four_kinds_of_token_at_their_own_rates() -> None:
    usage = Usage(
        input_tokens=1_000_000,
        output_tokens=100_000,
        cache_read_input_tokens=10_000_000,
        cache_creation_input_tokens=400_000,
    )

    cost = estimate_cost(usage, "claude-sonnet-5-5")

    # 1M x 2.00 + 0.4M x 2.50 + 10M x 0.10 + 0.1M x 10.00
    assert cost == pytest.approx(2.0 + 1.0 + 1.0 + 1.0)


def test_cache_tokens_are_not_priced_as_plain_input() -> None:
    plain = estimate_cost(Usage(input_tokens=1_000_000), "claude-opus-5-5")
    read = estimate_cost(Usage(cache_read_input_tokens=1_000_000), "claude-opus-5-5")
    write = estimate_cost(Usage(cache_creation_input_tokens=1_000_000), "claude-opus-5-5")

    assert (plain, read, write) == (pytest.approx(4.0), pytest.approx(0.2), pytest.approx(5.0))


def test_an_unknown_model_has_no_estimate() -> None:
    assert estimate_cost(Usage(input_tokens=1), "claude-unknown") is None


def test_no_usage_costs_nothing() -> None:
    assert estimate_cost(Usage(), "claude-haiku-5-5") == 0.0


def test_a_haiku_request_over_100k_prompt_tokens_pays_the_long_tier_on_all_of_it() -> None:
    # The prompt counts cached tokens too: 60k read + 40k written + 1 plain is over the threshold.
    usage = Usage(
        input_tokens=1,
        cache_read_input_tokens=60_000,
        cache_creation_input_tokens=40_000,
        output_tokens=1_000_000,
    )

    cost = estimate_cost(usage, "claude-haiku-5-5")

    expected = (1 * 0.50 + 60_000 * 0.05 + 40_000 * 0.625 + 1_000_000 * 2.50) / 1_000_000
    assert cost == pytest.approx(expected)


def test_exactly_100k_prompt_tokens_is_still_the_normal_tier() -> None:
    cost = estimate_cost(Usage(input_tokens=100_000), "claude-haiku-5-5")

    assert cost == pytest.approx(100_000 * 0.10 / 1_000_000)


def test_a_price_file_with_an_unknown_field_is_rejected() -> None:
    text = PRICES_PATH.read_text(encoding="utf-8").replace('"unit"', '"surprise": 1, "unit"')

    with pytest.raises(ValidationError):
        PriceTable.model_validate_json(text)
