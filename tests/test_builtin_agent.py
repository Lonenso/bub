from __future__ import annotations

import contextlib
from collections.abc import AsyncGenerator
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
import republic.auth.openai_codex as openai_codex
from republic import AsyncStreamEvents, StreamEvent, TapeContext

import bub.builtin.agent as agent_module
from bub.builtin.agent import Agent
from bub.builtin.settings import AgentSettings


def test_build_llm_passes_codex_resolver_to_republic(monkeypatch) -> None:
    captured: dict[str, Any] = {}
    resolver = object()

    class FakeLLM:
        def __init__(self, *args: object, **kwargs: object) -> None:
            captured["args"] = args
            captured["kwargs"] = kwargs

    monkeypatch.setattr(agent_module, "LLM", FakeLLM)
    monkeypatch.setattr(openai_codex, "openai_codex_oauth_resolver", lambda: resolver)

    settings = AgentSettings(
        model="openai:gpt-5-codex",
        api_key=None,
        api_base=None,
        client_args={"extra_headers": {"HTTP-Referer": "https://openclaw.ai", "X-Title": "OpenClaw"}},
    )
    tape_store = object()

    agent_module._build_llm(settings, tape_store, "ctx")

    assert captured["args"] == ("openai:gpt-5-codex",)
    assert captured["kwargs"]["api_key"] is None
    assert captured["kwargs"]["api_base"] is None
    assert captured["kwargs"]["client_args"] == {
        "extra_headers": {"HTTP-Referer": "https://openclaw.ai", "X-Title": "OpenClaw"},
    }
    assert captured["kwargs"]["api_key_resolver"] is resolver
    assert captured["kwargs"]["tape_store"] is tape_store
    assert captured["kwargs"]["context"] == "ctx"
    assert captured["kwargs"]["verbose"] == 1


def test_build_llm_preserves_explicit_verbose_level(monkeypatch) -> None:
    captured: dict[str, Any] = {}

    class FakeLLM:
        def __init__(self, *args: object, **kwargs: object) -> None:
            captured["kwargs"] = kwargs

    monkeypatch.setattr(agent_module, "LLM", FakeLLM)
    monkeypatch.setattr(openai_codex, "openai_codex_oauth_resolver", lambda: None)

    settings = AgentSettings(model="openai:gpt-5-codex", api_key=None, api_base=None, verbose=2)

    agent_module._build_llm(settings, object(), "ctx")

    assert captured["kwargs"]["verbose"] == 2


def test_restore_openai_codex_completed_response_rebuilds_empty_completed_response() -> None:
    class FakeResponse:
        def __init__(self, output: list[dict[str, object]], usage: dict[str, int]) -> None:
            self.output = output
            self.usage = usage

        def model_dump(self) -> dict[str, object]:
            return {"output": self.output, "usage": self.usage, "status": "completed"}

        @classmethod
        def model_validate(cls, payload: dict[str, object]) -> FakeResponse:
            return cls(payload["output"], payload["usage"])  # type: ignore[arg-type]

    class FakeProvider:
        @staticmethod
        def _normalize_response_usage(usage: dict[str, int]) -> dict[str, int]:
            return usage

    class FakeItem:
        def model_dump(self) -> dict[str, object]:
            return {"type": "message", "content": [{"type": "output_text", "text": "ok"}], "role": "assistant"}

    restored = agent_module._restore_openai_codex_completed_response(
        FakeProvider,
        completed_response=FakeResponse(output=[], usage={"total_tokens": 5}),
        output_items=[FakeItem()],
        usage={"total_tokens": 5},
    )

    assert restored is not None
    assert restored.output == [{"type": "message", "content": [{"type": "output_text", "text": "ok"}], "role": "assistant"}]


def test_restore_openai_codex_completed_response_keeps_existing_output() -> None:
    class FakeResponse:
        def __init__(self) -> None:
            self.output = [{"type": "message"}]

    class FakeProvider:
        @staticmethod
        def _normalize_response_usage(usage: object) -> object:
            return usage

    restored = agent_module._restore_openai_codex_completed_response(
        FakeProvider,
        completed_response=FakeResponse(),
        output_items=[{"type": "message"}],
        usage=None,
    )

    assert restored is None


def test_load_skills_prompt_excludes_telegram_skill_for_telegram_sessions(
    monkeypatch,
    tmp_path: Path,
) -> None:
    captured: dict[str, object] = {}
    agent = _make_agent()

    monkeypatch.setattr(
        agent_module,
        "discover_skills",
        lambda workspace: [
            SimpleNamespace(name="telegram", description="telegram skill"),
            SimpleNamespace(name="shell", description="shell skill"),
        ],
    )

    def fake_render_skills_prompt(skills: list[object], expanded_skills: object = ()) -> str:
        captured["names"] = [skill.name for skill in skills]
        return "prompt"

    monkeypatch.setattr(agent_module, "render_skills_prompt", fake_render_skills_prompt)

    result = agent._load_skills_prompt(
        "prompt",
        tmp_path,
        None,
        state={"session_id": "telegram:123"},
    )

    assert result == "prompt"
    assert captured["names"] == ["shell"]


# ---------------------------------------------------------------------------
# Agent.run() tests: merge_back logic and model passthrough
# ---------------------------------------------------------------------------


def _make_agent() -> Agent:
    """Build an Agent with a mocked framework, bypassing real LLM/tape init."""
    framework = MagicMock()
    framework.get_tape_store.return_value = None
    framework.get_system_prompt.return_value = ""

    with patch.object(Agent, "__init__", lambda self, fw: None):
        agent = Agent.__new__(Agent)

    agent.settings = AgentSettings(model="test:model", api_key="k", api_base="b")
    agent.framework = framework
    return agent


class _ForkCapture:
    """Captures the merge_back kwarg passed to fork_tape."""

    def __init__(self) -> None:
        self.merge_back_values: list[bool] = []

    @contextlib.asynccontextmanager
    async def fork_tape(self, tape_name: str, merge_back: bool = True) -> AsyncGenerator[None, None]:
        self.merge_back_values.append(merge_back)
        yield


class _FakeTapeService:
    """Minimal TapeService stand-in for testing Agent.run()."""

    def __init__(self, fork_capture: _ForkCapture) -> None:
        self._fork = fork_capture
        self.run_tools_model: str | None = None

    def session_tape(self, session_id: str, workspace: Any) -> MagicMock:
        tape = MagicMock()
        tape.name = "test-tape"
        tape.context = TapeContext(state={})

        async def fake_stream_events_async(**kwargs: Any) -> AsyncStreamEvents:
            self.run_tools_model = kwargs.get("model")

            async def iterator():
                yield StreamEvent("final", {"text": "done"})

            return AsyncStreamEvents(iterator())

        tape.stream_events_async = fake_stream_events_async
        return tape

    async def ensure_bootstrap_anchor(self, tape_name: str) -> None:
        pass

    async def append_event(self, tape_name: str, name: str, payload: dict) -> None:
        pass

    @contextlib.asynccontextmanager
    async def fork_tape(self, tape_name: str, merge_back: bool = True) -> AsyncGenerator[None, None]:
        async with self._fork.fork_tape(tape_name, merge_back=merge_back):
            yield


@pytest.mark.asyncio
async def test_agent_run_regular_session_merges_back() -> None:
    """A regular (non-temp) session should merge tape entries back."""
    agent = _make_agent()
    fork_capture = _ForkCapture()
    agent.tapes = _FakeTapeService(fork_capture)  # type: ignore[assignment]

    result = await agent.run_stream(session_id="user/session1", prompt="hello", state={"_runtime_workspace": "/tmp"})  # noqa: S108
    [event async for event in result]

    assert fork_capture.merge_back_values == [True]


@pytest.mark.asyncio
async def test_agent_run_temp_session_does_not_merge_back() -> None:
    """A temp/ session should NOT merge tape entries back."""
    agent = _make_agent()
    fork_capture = _ForkCapture()
    agent.tapes = _FakeTapeService(fork_capture)  # type: ignore[assignment]

    result = await agent.run_stream(session_id="temp/abc123", prompt="hello", state={"_runtime_workspace": "/tmp"})  # noqa: S108
    [event async for event in result]

    assert fork_capture.merge_back_values == [False]


@pytest.mark.asyncio
async def test_agent_run_passes_model_to_llm() -> None:
    """The model parameter should be forwarded to stream_events_async."""
    agent = _make_agent()
    fork_capture = _ForkCapture()
    fake_tapes = _FakeTapeService(fork_capture)
    agent.tapes = fake_tapes  # type: ignore[assignment]

    result = await agent.run_stream(
        session_id="user/s1",
        prompt="hello",
        state={"_runtime_workspace": "/tmp"},  # noqa: S108
        model="openai:gpt-4o",
    )
    [event async for event in result]

    assert fake_tapes.run_tools_model == "openai:gpt-4o"


@pytest.mark.asyncio
async def test_agent_run_empty_prompt_returns_error() -> None:
    agent = _make_agent()
    agent.tapes = MagicMock()  # type: ignore[assignment]

    result = await agent.run_stream(session_id="user/s1", prompt="", state={})
    events = [event async for event in result]

    assert [(event.kind, event.data) for event in events] == [
        ("text", {"delta": "error: empty prompt"}),
        ("final", {"ok": False, "text": "error: empty prompt"}),
    ]


@pytest.mark.asyncio
async def test_agent_run_model_defaults_to_none() -> None:
    """When model is not specified, None should be passed to run_tools_async."""
    agent = _make_agent()
    fork_capture = _ForkCapture()
    fake_tapes = _FakeTapeService(fork_capture)
    agent.tapes = fake_tapes  # type: ignore[assignment]

    result = await agent.run_stream(session_id="user/s1", prompt="hello", state={"_runtime_workspace": "/tmp"})  # noqa: S108
    [event async for event in result]

    assert fake_tapes.run_tools_model is None
