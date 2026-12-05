"""Price model tokens from the exact model name recorded on an event.

Shipped prices are the providers' published per-million-token prices. Anthropic
(https://platform.claude.com/docs/en/about-claude/pricing): cache reads are 0.1x
input, except Claude Fable 5.1 at $0.25 and Claude Opus 5.5 at $0.20; 5-minute
cache writes are 1.25x input. Claude Haiku 5.5 is priced at its rate for prompts up to 100K
tokens. OpenAI (https://developers.openai.com/api/docs/pricing),
at the short-context rate where a model has a long-context one: cached input is 10%
of the input rate, and pro models have no cached-input rate. Cache writes are 1.25x
input from GPT-5.6 on, with no surcharge before it
(https://developers.openai.com/api/docs/guides/prompt-caching).

Shipped windows are the providers' published context windows
(https://platform.claude.com/docs/en/about-claude/models/overview,
https://developers.openai.com/api/docs/models). A model missing from the table has no window.
"""

from __future__ import annotations

from collections.abc import Mapping

from kinby.contracts import TokenTotals
from kinby.instance import Instance, ModelPrice, reload_manifest

TOKENS_PER_MILLION = 1_000_000

SHIPPED_PRICES: Mapping[str, ModelPrice] = {
    "anthropic:claude-fable-5-1": ModelPrice(
        input=10, output=50, cache_read=0.25, cache_write=12.5
    ),
    "anthropic:claude-opus-5-5": ModelPrice(input=4, output=20, cache_read=0.2, cache_write=5),
    "anthropic:claude-opus-5": ModelPrice(input=5, output=25, cache_read=0.5, cache_write=6.25),
    "anthropic:claude-sonnet-5-5": ModelPrice(input=2, output=10, cache_read=0.2, cache_write=2.5),
    "anthropic:claude-sonnet-5": ModelPrice(input=2, output=10, cache_read=0.2, cache_write=2.5),
    "anthropic:claude-sonnet-4-6": ModelPrice(input=3, output=15, cache_read=0.3, cache_write=3.75),
    "anthropic:claude-haiku-5-5": ModelPrice(
        input=0.1, output=0.5, cache_read=0.01, cache_write=0.125
    ),
    "anthropic:claude-haiku-4-5": ModelPrice(input=1, output=5, cache_read=0.1, cache_write=1.25),
    "openai:gpt-6-astra": ModelPrice(input=10, output=50, cache_read=1, cache_write=12.5),
    "openai:gpt-6-sol": ModelPrice(input=2, output=10, cache_read=0.2, cache_write=2.5),
    "openai:gpt-6-luna": ModelPrice(input=0.1, output=0.5, cache_read=0.01, cache_write=0.125),
    "openai:gpt-5.6-sol": ModelPrice(input=4, output=20, cache_read=0.4, cache_write=5),
    "openai:gpt-5.6-terra": ModelPrice(input=2, output=12, cache_read=0.2, cache_write=2.5),
    "openai:gpt-5.6-luna": ModelPrice(input=0.2, output=1.2, cache_read=0.02, cache_write=0.25),
    "openai:gpt-5.5": ModelPrice(input=5, output=30, cache_read=0.5),
    "openai:gpt-5.5-pro": ModelPrice(input=30, output=180),
    "openai:gpt-5.4": ModelPrice(input=2.5, output=15, cache_read=0.25),
    "openai:gpt-5.4-mini": ModelPrice(input=0.75, output=4.5, cache_read=0.075),
    "openai:gpt-5.4-nano": ModelPrice(input=0.2, output=1.25, cache_read=0.02),
    "openai:gpt-5.4-pro": ModelPrice(input=30, output=180),
    "openai:gpt-5.2": ModelPrice(input=1.75, output=14, cache_read=0.175),
    "openai:gpt-5.2-pro": ModelPrice(input=21, output=168),
    "openai:gpt-5.1": ModelPrice(input=1.25, output=10, cache_read=0.125),
    "openai:gpt-5": ModelPrice(input=1.25, output=10, cache_read=0.125),
    "openai:gpt-5-mini": ModelPrice(input=0.25, output=2, cache_read=0.025),
    "openai:gpt-5-nano": ModelPrice(input=0.05, output=0.4, cache_read=0.005),
    "openai:gpt-5-pro": ModelPrice(input=15, output=120),
}

SHIPPED_WINDOWS: Mapping[str, int] = {
    "anthropic:claude-opus-5-5": 1_000_000,
    "anthropic:claude-sonnet-5-5": 1_000_000,
    "anthropic:claude-haiku-5-5": 1_000_000,
    "anthropic:claude-haiku-4-5": 200_000,
    "openai:gpt-5.2": 400_000,
    "openai:gpt-5.2-pro": 400_000,
    "openai:gpt-5.1": 400_000,
    "openai:gpt-5": 400_000,
    "openai:gpt-5-mini": 400_000,
    "openai:gpt-5-nano": 400_000,
    "openai:gpt-5-pro": 400_000,
}


def price_map(overrides: Mapping[str, ModelPrice] | None = None) -> dict[str, ModelPrice]:
    """Return shipped prices with exact-name manifest overrides applied."""
    prices = dict(SHIPPED_PRICES)
    if overrides is not None:
        prices.update(overrides)
    return prices


def instance_prices(instance: Instance) -> dict[str, ModelPrice]:
    """Return the prices of the instance's manifest as it is on disk now."""
    return price_map(reload_manifest(instance).prices)


def instance_windows(instance: Instance) -> dict[str, int]:
    """Return shipped windows with the manifest's windows, as it is on disk now, applied."""
    return {**SHIPPED_WINDOWS, **reload_manifest(instance).windows}


def token_cost(totals: TokenTotals, price: ModelPrice) -> float:
    """Return the cost of *totals* at *price*.

    Cache read and cache write tokens are subsets of input. They price at
    ``cache_read`` and ``cache_write`` when set, otherwise at the input rate.
    """
    cache_read_rate = _cache_read_rate(price)
    cache_write_rate = price.input if price.cache_write is None else price.cache_write
    uncached = totals.input_tokens - totals.cache_read_tokens - totals.cache_creation_tokens
    return (
        uncached * price.input
        + totals.cache_read_tokens * cache_read_rate
        + totals.cache_creation_tokens * cache_write_rate
        + totals.output_tokens * price.output
    ) / TOKENS_PER_MILLION


def cache_read_cost(tokens: float, price: ModelPrice) -> float:
    """Return the cost of *tokens* read from the cache at *price*."""
    return tokens * _cache_read_rate(price) / TOKENS_PER_MILLION


def _cache_read_rate(price: ModelPrice) -> float:
    return price.input if price.cache_read is None else price.cache_read
