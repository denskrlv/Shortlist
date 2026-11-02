"""LLM backend that runs headless Claude Code (`claude -p`) on the user's subscription.

Each request is a fresh subprocess in an empty temporary directory with no tools,
no MCP servers, no slash commands, no settings sources and no saved session. That
keeps roles isolated from each other and from this project: the judge in
particular must not see the toolbox, CLAUDE.md files, or earlier iterations.

`--bare` would isolate further, but it only authenticates with an API key, not
with a subscription login.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile

from .backend import LLMError, LLMRequest, LLMResponse


class ClaudeCLIBackend:
    def __init__(self, executable: str = "claude", timeout_s: float = 600.0) -> None:
        self.executable = executable
        self.timeout_s = timeout_s

    def command(self, request: LLMRequest) -> list[str]:
        effort = ["--effort", request.effort] if request.effort else []
        return [
            self.executable,
            "-p",
            "--output-format", "json",
            "--json-schema", json.dumps(request.schema),
            "--system-prompt", request.system,
            "--model", request.model,
            "--tools", "",
            "--setting-sources", "",
            "--strict-mcp-config",
            "--disable-slash-commands",
            "--no-session-persistence",
            *effort,
        ]  # fmt: skip

    def complete(self, request: LLMRequest) -> LLMResponse:
        if shutil.which(self.executable) is None:
            raise LLMError(f"`{self.executable}` not found on PATH. Install Claude Code and log in first.")

        # The prompt goes over stdin: job descriptions and CVs can exceed argv limits.
        # Neutral prefix: the model sees this cwd, and the tool's name should not leak into it.
        with tempfile.TemporaryDirectory(prefix="llm-") as cwd:
            try:
                proc = subprocess.run(
                    self.command(request),
                    input=request.prompt,
                    cwd=cwd,
                    capture_output=True,
                    text=True,
                    timeout=self.timeout_s,
                )
            except subprocess.TimeoutExpired as e:
                raise LLMError(f"claude -p timed out after {self.timeout_s:.0f}s") from e

        return parse_output(proc.stdout, proc.stderr, proc.returncode)


def parse_output(stdout: str, stderr: str, returncode: int) -> LLMResponse:
    try:
        result = json.loads(stdout)
    except json.JSONDecodeError as e:
        detail = (stderr or stdout).strip()[:500]
        raise LLMError(f"claude -p exited with {returncode} and no JSON result: {detail}") from e

    if result.get("is_error") or result.get("subtype") != "success":
        detail = result.get("result") or result.get("api_error_status") or result.get("subtype")
        raise LLMError(f"claude -p reported an error: {detail}")

    data = result.get("structured_output")
    if data is None:
        # Fall back to the text result in case structured output was not attached.
        try:
            data = json.loads(result.get("result") or "")
        except json.JSONDecodeError as e:
            raise LLMError("claude -p returned no structured output") from e
    if not isinstance(data, dict):
        raise LLMError(f"Expected a JSON object, got {type(data).__name__}")

    usage = result.get("usage") or {}
    return LLMResponse(
        data=data,
        cost_usd=float(result.get("total_cost_usd") or 0.0),
        duration_ms=int(result.get("duration_ms") or 0),
        input_tokens=int(usage.get("input_tokens") or 0)
        + int(usage.get("cache_creation_input_tokens") or 0)
        + int(usage.get("cache_read_input_tokens") or 0),
        output_tokens=int(usage.get("output_tokens") or 0),
        raw=result,
    )
