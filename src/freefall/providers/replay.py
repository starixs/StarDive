"""Keep an adapter resend and a planner retry on the same logical turn."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass


@dataclass
class PlannerReplay:
    stopping: Callable[[], bool]
    negotiated: bool = False
    nontext_overload: bool = False

    @property
    def exhausted(self) -> bool:
        # Only a structured overload without a usable text message has this
        # extra restriction. Ordinary HTTP errors keep their existing policy.
        return self.nontext_overload and self.negotiated

    @contextmanager
    def bind(self) -> Iterator[None]:
        token = current_replay.set(self)
        try:
            yield
        finally:
            current_replay.reset(token)


current_replay: ContextVar[PlannerReplay | None] = ContextVar("planner_replay", default=None)
