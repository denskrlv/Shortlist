"""On-disk response cache, so re-runs and tests don't repeat identical LLM calls."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from .backend import LLMBackend, LLMRequest, LLMResponse


class CachedBackend:
    def __init__(self, inner: LLMBackend, directory: Path) -> None:
        self.inner = inner
        self.directory = directory

    def path_for(self, request: LLMRequest) -> Path:
        digest = hashlib.sha256(request.cache_key().encode("utf-8")).hexdigest()
        return self.directory / digest[:2] / f"{digest}.json"

    def complete(self, request: LLMRequest) -> LLMResponse:
        path = self.path_for(request)
        if path.exists():
            stored = json.loads(path.read_text(encoding="utf-8"))
            return LLMResponse(data=stored["data"], cached=True)

        response = self.inner.complete(request)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"model": request.model, "data": response.data}, ensure_ascii=False), encoding="utf-8")
        tmp.replace(path)
        return response
