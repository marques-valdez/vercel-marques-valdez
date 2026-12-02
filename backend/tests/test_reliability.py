"""Tests for free-tier reliability: playbook fast path, fallback summaries, model
failure handling, repeated tool calls, and catalog-aware model lists."""

from __future__ import annotations

import asyncio
import json
from typing import Any, AsyncIterator, Callable, Sequence

from fastapi.testclient import TestClient
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, AIMessageChunk, BaseMessage, HumanMessage
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult
from pydantic import ConfigDict
import pytest

from app import agent as agent_module
from app import router as router_module
from app.agent import (
    PLAYBOOK_IDS,
    build_agent_graph,
    classify_model_error,
    normalize_playbook_id,
    resolve_playbook_tool_call,
)
from app.main import app, reset_rate_limiter
from app.router import (
    describe_skipped_models,
    get_tier_models,
    route_turn,
    update_model_catalog,
)
from app.summaries import build_fallback_summary
from app.twin import compute_twin_state
from app.ui_stream import stream_langgraph_to_sse


class _GatewayError(Exception):
    def __init__(self, status_code: int) -> None:
        super().__init__(f"gateway returned {status_code}")
        self.status_code = status_code


Step = Callable[[], AsyncIterator[ChatGenerationChunk]]


class _Shared:
    """Mutable script and call log shared by every model instance in one turn.

    Held as an arbitrary object because pydantic copies list fields on init.
    """

    def __init__(self, steps: list[Any], log: list[dict[str, Any]]) -> None:
        self.steps = steps
        self.log = log


class ScriptedModel(BaseChatModel):
    """Chat model double that plays one scripted async step per call."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    name_for_log: str
    shared: _Shared

    @property
    def steps(self) -> list[Any]:
        return self.shared.steps

    @property
    def log(self) -> list[dict[str, Any]]:
        return self.shared.log

    @property
    def _llm_type(self) -> str:
        return "scripted"

    def bind_tools(self, tools: Sequence[Any], **kwargs: Any) -> Any:
        self.log.append({"event": "bind_tools", "model": self.name_for_log})
        return self

    def _generate(self, messages: list[BaseMessage], **kwargs: Any) -> ChatResult:
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content=""))])

    async def _astream(
        self, messages: list[BaseMessage], stop: Any = None, run_manager: Any = None, **kwargs: Any
    ) -> AsyncIterator[ChatGenerationChunk]:
        self.log.append(
            {
                "event": "call",
                "model": self.name_for_log,
                "max_tokens": kwargs.get("max_tokens"),
                "last_message": str(messages[-1].content),
            }
        )
        step = self.steps.pop(0) if len(self.steps) > 1 else self.steps[0]
        async for chunk in step():
            yield chunk


def text_step(*pieces: str) -> Step:
    async def _run() -> AsyncIterator[ChatGenerationChunk]:
        for piece in pieces:
            yield ChatGenerationChunk(message=AIMessageChunk(content=piece))

    return _run


def tool_step(name: str, args: dict[str, Any], call_id: str) -> Step:
    async def _run() -> AsyncIterator[ChatGenerationChunk]:
        yield ChatGenerationChunk(
            message=AIMessageChunk(
                content="",
                tool_call_chunks=[
                    {"name": name, "args": json.dumps(args), "id": call_id, "index": 0,
                     "type": "tool_call_chunk"}
                ],
            )
        )

    return _run


def error_step(exc: Exception) -> Step:
    async def _run() -> AsyncIterator[ChatGenerationChunk]:
        raise exc
        yield  # pragma: no cover

    return _run


def silent_step(seconds: float) -> Step:
    async def _run() -> AsyncIterator[ChatGenerationChunk]:
        await asyncio.sleep(seconds)
        yield ChatGenerationChunk(message=AIMessageChunk(content="late"))

    return _run


def empty_step() -> Step:
    async def _run() -> AsyncIterator[ChatGenerationChunk]:
        yield ChatGenerationChunk(message=AIMessageChunk(content=""))

    return _run


async def run_turn(
    steps: list[Any],
    *,
    playbook_id: str | None = None,
    prompt: str = "Audit broken ad links & UTM tags",
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    log: list[dict[str, Any]] = []
    shared = _Shared(list(steps), log)

    def factory(primary: str, fallbacks: Sequence[str]) -> ScriptedModel:
        log.append({"event": "factory", "model": primary, "fallbacks": list(fallbacks)})
        return ScriptedModel(name_for_log=primary, shared=shared)

    graph = build_agent_graph(
        route=route_turn(prompt, tier_hint="reasoning"),
        model_factory=factory,
        playbook_id=playbook_id,
    )
    raw = "".join(
        [
            frame
            async for frame in stream_langgraph_to_sse(
                graph,
                {"messages": [HumanMessage(content=prompt)], "model_calls": 0, "pending_telemetry": None},
            )
        ]
    )
    assert raw.endswith("data: [DONE]\n\n")
    frames = [
        json.loads(line[6:])
        for line in raw.split("\n\n")
        if line.startswith("data: {")
    ]
    return frames, log


def _types(frames: list[dict[str, Any]]) -> list[str]:
    return [f["type"] for f in frames]


def _text(frames: list[dict[str, Any]]) -> str:
    return "".join(f["delta"] for f in frames if f["type"] == "text-delta")


def _telemetry(frames: list[dict[str, Any]]) -> dict[str, Any]:
    return [f["data"] for f in frames if f["type"] == "data-telemetry"][-1]


@pytest.fixture(autouse=True)
def _isolated(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in ("DATABASE_URL", "POSTGRES_URL", "POSTGRES_PRISMA_URL", "FAST_MODELS",
                "REASONING_MODELS", router_module.ALLOW_PAID_MODELS_ENV):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("SANDBOX_DISABLED", "1")
    update_model_catalog(None)
    reset_rate_limiter()
    yield
    update_model_catalog(None)


async def test_playbook_fast_path_streams_card_before_any_model_call() -> None:
    frames, log = await run_turn(
        [text_step("Summary ", "from the model.")], playbook_id="creative-404-guard"
    )
    types = _types(frames)
    assert types.index("tool-input-available") < types.index("tool-output-available")
    assert types.index("tool-output-available") < types.index("text-delta")
    assert "error" not in types

    tool_input = next(f for f in frames if f["type"] == "tool-input-available")
    assert tool_input["toolName"] == "audit_campaign_hygiene"
    assert tool_input["toolCallId"].startswith("pb_")
    output = next(f for f in frames if f["type"] == "tool-output-available")["output"]
    assert output["brokenCount"] == 14 and output["utmCount"] == 9

    calls = [e for e in log if e["event"] == "call"]
    assert len(calls) == 1
    assert calls[0]["max_tokens"] == agent_module.PLAYBOOK_SUMMARY_MAX_TOKENS
    assert not any(e["event"] == "bind_tools" for e in log)
    assert '"brokenCount":14' in calls[0]["last_message"]
    assert "Do not call tools." in calls[0]["last_message"]

    assert _text(frames) == "Summary from the model."
    telemetry = _telemetry(frames)
    assert telemetry["toolChosenBy"] == "playbook"
    assert telemetry["summarySource"] == "model"


@pytest.mark.parametrize(
    ("step", "reason"),
    [
        (error_step(_GatewayError(402)), "credits"),
        (error_step(_GatewayError(429)), "rate_limited"),
        (error_step(RuntimeError("boom")), "unavailable"),
        (empty_step(), "empty"),
    ],
)
async def test_playbook_turn_ends_with_code_written_summary_when_model_fails(
    step: Step, reason: str
) -> None:
    frames, log = await run_turn([step], playbook_id="creative-404-guard")
    assert "error" not in _types(frames)
    text = _text(frames)
    assert "14 broken landing pages and 9 UTM tracking issues" in text
    assert "$1,567/day" in text
    telemetry = _telemetry(frames)
    assert telemetry["summarySource"] == "fallback"
    assert telemetry["modelFailure"] == reason
    assert telemetry["servedModel"] == agent_module.FALLBACK_SERVED_MODEL
    assert telemetry["outputTokens"] == 0
    expected_attempts = 1 if reason == "empty" else 2
    assert len([e for e in log if e["event"] == "call"]) == expected_attempts


async def test_playbook_summary_deadline_triggers_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(agent_module, "PLAYBOOK_SUMMARY_FIRST_OUTPUT_SECONDS", 0.05)
    frames, _log = await run_turn([silent_step(5.0)], playbook_id="daily-pacing-guardrail")
    assert "error" not in _types(frames)
    assert "late" not in _text(frames)
    assert "Daily pacing & broken-link check" in _text(frames)
    telemetry = _telemetry(frames)
    assert telemetry["summarySource"] == "fallback"
    assert telemetry["modelFailure"] == "timeout"


async def test_free_typed_prompt_tries_next_model_then_reports_plainly() -> None:
    frames, log = await run_turn(
        [error_step(_GatewayError(402))], prompt="What should I do about LinkedIn?"
    )
    factories = [e for e in log if e["event"] == "factory"]
    assert [f["model"] for f in factories] == list(get_tier_models("reasoning"))[:2]
    errors = [f for f in frames if f["type"] == "error"]
    assert len(errors) == 1
    assert "out of free quota" in errors[0]["errorText"]
    assert "402" not in errors[0]["errorText"]
    assert "data-telemetry" not in _types(frames)


async def test_free_typed_prompt_recovers_on_second_model() -> None:
    frames, log = await run_turn(
        [error_step(_GatewayError(402)), text_step("Recovered answer.")],
        prompt="What should I do about LinkedIn?",
    )
    assert "error" not in _types(frames)
    assert _text(frames) == "Recovered answer."
    telemetry = _telemetry(frames)
    assert telemetry["failover"] == "retry"
    assert telemetry["toolChosenBy"] == "model"
    assert len([e for e in log if e["event"] == "call"]) == 2


async def test_identical_repeated_tool_call_is_not_run_or_rendered_twice() -> None:
    frames, log = await run_turn(
        [
            tool_step("audit_campaign_hygiene", {}, "call_a"),
            tool_step("audit_campaign_hygiene", {}, "call_b"),
            text_step("Done."),
        ],
        prompt="Check my links",
    )
    types = _types(frames)
    assert types.count("tool-input-available") == 1
    assert types.count("tool-output-available") == 1
    assert "error" not in types
    assert _text(frames) == "Done."
    third_call = [e for e in log if e["event"] == "call"][2]
    assert "already ran earlier in this turn" in third_call["last_message"]


def test_every_playbook_maps_to_one_tool_and_budget_shift_goes_social_to_search() -> None:
    state = compute_twin_state([])
    tools = {pid: resolve_playbook_tool_call(pid, state) for pid in PLAYBOOK_IDS}
    assert {name for name, _args in tools.values()} == {
        "audit_campaign_hygiene",
        "analyze_in_sandbox",
        "propose_budget_reallocation",
        "compile_workflow",
    }
    _name, args = tools["paid-social-reallocation"]
    by_id = {c.campaignId: c for c in state.campaigns}
    assert by_id[args["from_campaign"]].channelId in {"linkedin_ads", "meta_ads"}
    assert by_id[args["to_campaign"]].channelId == "google_ads"
    assert args["from_campaign"] == "cmp_linkedin_01" and args["to_campaign"] == "cmp_google_01"

    assert normalize_playbook_id("creative-404-guard") == "creative-404-guard"
    for bad in (None, "", "unknown", 7, "creative-404-guard "):
        assert normalize_playbook_id(bad) is None
    with pytest.raises(ValueError):
        resolve_playbook_tool_call("unknown", state)


async def test_each_playbook_fallback_summary_is_built_from_tool_output() -> None:
    expectations = {
        "creative-404-guard": "broken landing pages",
        "cross-channel-roas": "Highest return:** Google Ads",
        "paid-social-reallocation": "30-day pipeline forecast",
        "daily-pacing-guardrail": "Preview check now",
    }
    for playbook_id, needle in expectations.items():
        frames, _log = await run_turn([error_step(_GatewayError(402))], playbook_id=playbook_id)
        assert "error" not in _types(frames), playbook_id
        assert needle in _text(frames), playbook_id
    assert build_fallback_summary([]) == ""
    assert build_fallback_summary([("unknown_tool", {"a": 1})]) == ""


def test_catalog_filter_skips_missing_and_paid_models(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("REASONING_MODELS", "gone/model, paid/model, free/model-a, free/model-b")
    monkeypatch.setenv("FAST_MODELS", "free/model-a")
    assert get_tier_models("reasoning")[0] == "gone/model"  # catalog unknown: unfiltered

    update_model_catalog({"paid/model": False, "free/model-a": True, "free/model-b": True})
    assert get_tier_models("reasoning") == ("free/model-a", "free/model-b")
    assert route_turn("x", tier_hint="reasoning").primary_model == "free/model-a"
    assert {(s["model"], s["reason"]) for s in describe_skipped_models()} == {
        ("gone/model", "not in the gateway catalog"),
        ("paid/model", "paid model on a free-only deployment"),
    }

    monkeypatch.setenv(router_module.ALLOW_PAID_MODELS_ENV, "1")
    assert get_tier_models("reasoning") == ("paid/model", "free/model-a", "free/model-b")

    monkeypatch.delenv(router_module.ALLOW_PAID_MODELS_ENV)
    update_model_catalog({"other/model": True})
    assert get_tier_models("reasoning")[0] == "gone/model"  # nothing usable: unfiltered

    update_model_catalog(None)
    assert describe_skipped_models() == []


def test_classify_model_error() -> None:
    assert classify_model_error(_GatewayError(402)) == "credits"
    assert classify_model_error(_GatewayError(403)) == "credits"
    assert classify_model_error(_GatewayError(429)) == "rate_limited"
    assert classify_model_error(asyncio.TimeoutError()) == "timeout"
    assert classify_model_error(ValueError("x")) == "unavailable"


def test_chat_endpoint_accepts_playbook_id_and_ignores_unknown_ones(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AI_GATEWAY_API_KEY", "test-key")
    log: list[dict[str, Any]] = []

    shared = _Shared([text_step("Hello.")], log)

    def factory(primary: str, fallbacks: Sequence[str]) -> ScriptedModel:
        return ScriptedModel(name_for_log=primary, shared=shared)

    app.state.model_factory = factory
    try:
        client = TestClient(app)
        body = {
            "messages": [{"id": "u1", "role": "user", "parts": [{"type": "text", "text": "Compare channels"}]}],
            "tierHint": "fast",
        }
        fast = client.post("/api/agent/chat", json={**body, "playbookId": "cross-channel-roas"})
        assert fast.status_code == 200
        assert '"toolName":"analyze_in_sandbox"' in fast.text
        assert '"toolChosenBy":"playbook"' in fast.text

        log.clear()
        plain = client.post("/api/agent/chat", json={**body, "playbookId": "not-a-playbook"})
        assert plain.status_code == 200
        assert "tool-input-available" not in plain.text
        assert '"toolChosenBy":"model"' in plain.text
        assert any(e["event"] == "bind_tools" for e in log)

        assert client.post("/api/agent/chat", json={**body, "playbookId": "x" * 65}).status_code == 422
    finally:
        del app.state.model_factory
