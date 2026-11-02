import json
import subprocess
from pathlib import Path

import pydantic
import pytest

from shortlist.llm import CachedBackend, ClaudeCLIBackend, FakeBackend, LLMError, LLMRequest, structured
from shortlist.llm.claude_cli import parse_output


class Answer(pydantic.BaseModel):
    word: str
    number: int


def cli_result(**overrides):
    result = {
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "result": '{"word": "hi", "number": 7}',
        "structured_output": {"word": "hi", "number": 7},
        "total_cost_usd": 0.0065,
        "duration_ms": 2005,
        "usage": {"input_tokens": 2, "cache_creation_input_tokens": 1448, "output_tokens": 76},
    }
    result.update(overrides)
    return json.dumps(result)


# --- structured() -----------------------------------------------------------


def test_structured_validates_reply():
    backend = FakeBackend([{"word": "hi", "number": 7}])
    answer, _ = structured(backend, system="s", prompt="p", output=Answer, model="sonnet")
    assert answer == Answer(word="hi", number=7)
    assert backend.calls[0].schema["required"] == ["word", "number"]


def test_structured_retries_with_validation_error_in_prompt():
    backend = FakeBackend([{"word": "hi"}, {"word": "hi", "number": 7}])
    answer, _ = structured(backend, system="s", prompt="p", output=Answer, model="sonnet")
    assert answer.number == 7
    assert len(backend.calls) == 2
    assert backend.calls[1].prompt.startswith("p")
    assert "did not match the required schema" in backend.calls[1].prompt


def test_structured_gives_up_after_retries():
    backend = FakeBackend([{"word": "hi"}] * 3)
    with pytest.raises(LLMError, match="never matched Answer after 3 attempts"):
        structured(backend, system="s", prompt="p", output=Answer, model="sonnet", retries=2)


# --- ClaudeCLIBackend ---------------------------------------------------------


def test_command_isolates_the_call():
    request = LLMRequest(system="SYS", prompt="P", schema={"type": "object"}, model="opus")
    cmd = ClaudeCLIBackend().command(request)
    assert cmd[:2] == ["claude", "-p"]
    flags = dict(zip(cmd, cmd[1:], strict=False))
    assert flags["--tools"] == ""
    assert flags["--setting-sources"] == ""
    assert flags["--system-prompt"] == "SYS"
    assert flags["--model"] == "opus"
    assert json.loads(flags["--json-schema"]) == {"type": "object"}
    for flag in ("--strict-mcp-config", "--disable-slash-commands", "--no-session-persistence"):
        assert flag in cmd
    assert "P" not in cmd  # the prompt goes over stdin
    assert "--effort" not in cmd  # unset: Claude Code's default


def test_command_passes_effort_when_set():
    request = LLMRequest(system="SYS", prompt="P", schema={}, model="opus", effort="medium")
    cmd = ClaudeCLIBackend().command(request)
    assert cmd[cmd.index("--effort") + 1] == "medium"


def test_complete_runs_in_empty_temp_dir_with_prompt_on_stdin(monkeypatch):
    seen = {}

    def fake_run(cmd, *, input, cwd, **kwargs):
        seen["input"] = input
        seen["cwd"] = cwd
        seen["cwd_contents"] = list(Path(cwd).iterdir())
        return subprocess.CompletedProcess(cmd, 0, stdout=cli_result(), stderr="")

    monkeypatch.setattr("shortlist.llm.claude_cli.shutil.which", lambda _: "/usr/bin/claude")
    monkeypatch.setattr("shortlist.llm.claude_cli.subprocess.run", fake_run)
    response = ClaudeCLIBackend().complete(LLMRequest(system="s", prompt="job text", schema={}, model="sonnet"))

    assert response.data == {"word": "hi", "number": 7}
    assert seen["input"] == "job text"
    assert seen["cwd_contents"] == []
    assert Path(seen["cwd"]).name.startswith("llm-")
    assert Path.cwd() not in Path(seen["cwd"]).parents
    assert not Path(seen["cwd"]).exists()  # cleaned up afterwards


def test_missing_executable_is_a_clear_error(monkeypatch):
    monkeypatch.setattr("shortlist.llm.claude_cli.shutil.which", lambda _: None)
    with pytest.raises(LLMError, match="not found on PATH"):
        ClaudeCLIBackend().complete(LLMRequest(system="s", prompt="p", schema={}, model="sonnet"))


def test_parse_output_reads_structured_output_and_usage():
    response = parse_output(cli_result(), "", 0)
    assert response.data == {"word": "hi", "number": 7}
    assert response.input_tokens == 1450
    assert response.output_tokens == 76
    assert response.cost_usd == pytest.approx(0.0065)


def test_parse_output_falls_back_to_text_result():
    response = parse_output(cli_result(structured_output=None), "", 0)
    assert response.data == {"word": "hi", "number": 7}


def test_parse_output_reports_cli_errors():
    with pytest.raises(LLMError, match="Not logged in"):
        parse_output(cli_result(is_error=True, result="Not logged in · Please run /login"), "", 1)
    with pytest.raises(LLMError, match="no JSON result"):
        parse_output("", "boom", 2)


# --- CachedBackend ------------------------------------------------------------


def test_cache_returns_stored_reply_without_calling_inner(tmp_path):
    inner = FakeBackend([{"word": "hi", "number": 7}])
    cached = CachedBackend(inner, tmp_path)
    request = LLMRequest(system="s", prompt="p", schema={}, model="sonnet")

    first = cached.complete(request)
    second = cached.complete(request)

    assert len(inner.calls) == 1
    assert not first.cached and second.cached
    assert second.data == first.data


def test_cache_key_depends_on_model_and_prompt(tmp_path):
    cached = CachedBackend(FakeBackend([]), tmp_path)
    base = LLMRequest(system="s", prompt="p", schema={}, model="sonnet")
    other_model = LLMRequest(system="s", prompt="p", schema={}, model="opus")
    other_prompt = LLMRequest(system="s", prompt="q", schema={}, model="sonnet")
    assert len({cached.path_for(r) for r in (base, other_model, other_prompt)}) == 3
    assert cached.path_for(LLMRequest(system="s", prompt="p", schema={}, model="sonnet", effort="low")) != cached.path_for(base)
