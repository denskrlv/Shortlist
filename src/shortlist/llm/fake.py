"""Scripted backend for tests: no subprocess, no network."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from typing import Any

from .backend import LLMError, LLMRequest, LLMResponse

Responder = Callable[[LLMRequest], dict[str, Any]]


class FakeBackend:
    """Returns queued replies in order, or delegates to a responder function.

    Every request is recorded in `calls` so tests can assert on what each role saw.
    """

    def __init__(self, replies: Iterable[dict[str, Any]] | Responder) -> None:
        self.responder: Responder | None = replies if callable(replies) else None
        self.queue: list[dict[str, Any]] = [] if callable(replies) else list(replies)
        self.calls: list[LLMRequest] = []

    def complete(self, request: LLMRequest) -> LLMResponse:
        self.calls.append(request)
        if self.responder is not None:
            return LLMResponse(data=self.responder(request))
        if not self.queue:
            raise LLMError("FakeBackend ran out of scripted replies")
        return LLMResponse(data=self.queue.pop(0))
