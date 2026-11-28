"""Model prices for the cost estimates of the evaluation runner.

``prices.json`` holds the per-million-token prices with the page they were copied from and the
date they were checked. :func:`estimate_cost` turns the usage of ONE request into dollars.
``evals.runner`` calls it after every response and keeps a running total, and ``evals.run`` uses
that total for its budget. Nothing here talks to the network and nothing imports ``anthropic``.
"""

from __future__ import annotations

from datetime import date
from pathlib import Path

from pydantic import BaseModel, ConfigDict

from evals.transcript import Usage

__all__ = [
    "PRICES_PATH",
    "LongPromptRates",
    "ModelPrice",
    "PriceTable",
    "Rates",
    "estimate_cost",
    "load_prices",
]

PRICES_PATH = Path(__file__).with_name("prices.json")
_PER_MILLION = 1_000_000


class Rates(BaseModel):
    """Dollars per million tokens, by kind of token."""

    model_config = ConfigDict(extra="forbid")

    input: float
    cache_write: float
    cache_read: float
    output: float


class LongPromptRates(Rates):
    """Rates that replace the normal ones for a prompt over ``threshold_tokens``."""

    threshold_tokens: int


class ModelPrice(Rates):
    """The prices of one model, with an optional higher tier for long prompts."""

    long_prompt: LongPromptRates | None = None


class PriceTable(BaseModel):
    """The whole price file."""

    model_config = ConfigDict(extra="forbid")

    source_url: str
    checked_on: date
    unit: str
    models: dict[str, ModelPrice]


def load_prices(path: Path = PRICES_PATH) -> PriceTable:
    """Read and validate a price file; raises ``ValueError`` (``ValidationError`` is one)."""
    return PriceTable.model_validate_json(path.read_bytes())


def prompt_tokens(usage: Usage) -> int:
    """The size of the prompt of one request: every input token, cached or not."""
    return usage.input_tokens + usage.cache_read_input_tokens + usage.cache_creation_input_tokens


def rates_for(price: ModelPrice, usage: Usage) -> Rates:
    """The rates that apply to one request with this usage (the long tier above its threshold)."""
    long = price.long_prompt
    if long is not None and prompt_tokens(usage) > long.threshold_tokens:
        return long
    return price


def estimate_cost(usage: Usage, model: str, table: PriceTable | None = None) -> float | None:
    """Dollars for the usage of ONE request, or ``None`` when ``model`` has no listed price.

    ``usage`` must be a single response's usage and not a sum over turns: the long-prompt tier of
    some models is chosen per request, and a sum could not say which requests crossed it.
    ``input_tokens`` excludes cached tokens (the API reports them separately), so the four kinds
    never overlap.
    """
    prices = table if table is not None else load_prices()
    price = prices.models.get(model)
    if price is None:
        return None
    rates = rates_for(price, usage)
    return (
        usage.input_tokens * rates.input
        + usage.cache_creation_input_tokens * rates.cache_write
        + usage.cache_read_input_tokens * rates.cache_read
        + usage.output_tokens * rates.output
    ) / _PER_MILLION
