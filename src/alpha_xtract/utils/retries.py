"""Retry helpers for LLM calls.

Classifier and reporter both wrap LLM calls in bounded retries with identical
backoff; centralizing the wrapper keeps their per-call intent readable and
ensures both stages share the same retry budget semantics.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TypeVar

from tenacity import (
    retry,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential,
)

T = TypeVar("T")


def max_attempts_from(max_retries: int) -> int:
    """Translate config `max_retries` (retries after the first try) into total attempts."""
    return max(1, max_retries + 1)


def with_retries(
    fn: Callable[[], T],
    *,
    max_attempts: int,
    exc_types: tuple[type[BaseException], ...] = (ValueError, RuntimeError),
    wait_min_s: float = 1.0,
    wait_max_s: float = 10.0,
) -> T:
    """Run `fn` with tenacity-bounded retries on the given exception types.

    Exponential backoff between `wait_min_s` and `wait_max_s` (default 1-10s).
    Callers riding out transient provider/CLI windows can widen the waits —
    e.g. the model reviewer, whose three fast back-to-back failures in one
    run all landed inside the same ~minute-long transient. Re-raises the last
    exception so callers can wrap it in a domain-specific error.
    """
    decorated = retry(
        stop=stop_after_attempt(max_attempts),
        wait=wait_exponential(multiplier=wait_min_s, min=wait_min_s, max=wait_max_s),
        retry=retry_if_exception_type(exc_types),
        reraise=True,
    )(fn)
    return decorated()
