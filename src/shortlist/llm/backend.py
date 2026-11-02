"""Backend-agnostic LLM interface.

Every pipeline role (parser, gate, generator, verifier, judge) talks to the model
through `structured()`: a system prompt, a user prompt, and a pydantic model that
defines the JSON the model must return. Backends only move JSON; validation and
retries live here so every backend behaves the same.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Protocol, TypeVar

import pydantic

T = TypeVar("T", bound=pydantic.BaseModel)


class LLMError(RuntimeError):
    """The backend failed, or the model never produced valid output."""


@dataclass(frozen=True)
class LLMRequest:
    system: str
    prompt: str
    schema: dict[str, Any]
    model: str
    effort: str = ""  # "" leaves it to the backend

    def cache_key(self) -> str:
        """Stable identity of the request, used by the response cache."""
        key = {"system": self.system, "prompt": self.prompt, "schema": self.schema, "model": self.model}
        if self.effort:
            key["effort"] = self.effort  # only when set, so earlier cache entries stay valid
        return json.dumps(key, sort_keys=True, ensure_ascii=False)


@dataclass
class LLMResponse:
    data: dict[str, Any]
    cost_usd: float = 0.0
    duration_ms: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cached: bool = False
    raw: dict[str, Any] = field(default_factory=dict, repr=False)


class LLMBackend(Protocol):
    def complete(self, request: LLMRequest) -> LLMResponse: ...


def schema_for(model: type[pydantic.BaseModel]) -> dict[str, Any]:
    return model.model_json_schema()


def structured(
    backend: LLMBackend,
    *,
    system: str,
    prompt: str,
    output: type[T],
    model: str,
    effort: str = "",
    retries: int = 2,
) -> tuple[T, LLMResponse]:
    """Run one request and validate the reply against `output`.

    On a validation failure the request is repeated with the error appended to
    the prompt, up to `retries` extra attempts.
    """
    schema = schema_for(output)
    attempt_prompt = prompt
    last_error: Exception | None = None
    for _ in range(retries + 1):
        response = backend.complete(LLMRequest(system=system, prompt=attempt_prompt, schema=schema, model=model, effort=effort))
        try:
            return output.model_validate(response.data), response
        except pydantic.ValidationError as e:
            last_error = e
            attempt_prompt = (
                f"{prompt}\n\n---\nYour previous reply did not match the required schema:\n{e}\n"
                "Reply again with output that matches the schema exactly."
            )
    raise LLMError(f"Model output never matched {output.__name__} after {retries + 1} attempts: {last_error}")
