"""Check that a quote is the user's own words (ADR 0137)."""

from collections.abc import Iterable


def quoted(quote: str, messages: Iterable[str]) -> bool:
    """Whether *quote* is in one of *messages*, the ones the user wrote, ignoring case and runs of
    whitespace. A blank quote is in none."""
    wanted = _normalized(quote)
    return bool(wanted) and any(wanted in _normalized(message) for message in messages)


def _normalized(text: str) -> str:
    return " ".join(text.split()).casefold()
