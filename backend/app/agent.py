"""Stateless per-request LangGraph agent and Vercel AI Gateway ChatOpenAI client.

Architecture role:
    Keeps Fieldstone's existing Python + LangGraph agent runtime intact while
    routing 100% of model traffic through Vercel AI Gateway's OpenAI-compatible
    endpoint (`https://ai-gateway.vercel.sh/v1`) using OIDC (`VERCEL_OIDC_TOKEN`)
    on Vercel deployments or `AI_GATEWAY_API_KEY` locally.

Key design choices:
    - `checkpointer=None`: each HTTP turn reconstructs state statelessly from
      the client's bounded `UIMessage[]` history + Digital Twin mutations so
      serverless/Fluid Compute instances hold zero session RAM.
    - `GatewayChatOpenAI` subclasses `ChatOpenAI` because LangChain's default
      parser strips AI Gateway's `provider_metadata.gateway` and `usage.cost`
      fields needed for FinOps telemetry and failover attribution.
    - `extra_body={"providerOptions": {"gateway": {"models": ..., "caching": "auto"}}}`
      delegates ordered model failover and prompt caching to AI Gateway without
      hardcoding vendor SDKs or restricting provider eligibility (`order`/`only`).
    - `temperature` is intentionally omitted because newer Claude 5.5 models
      reject explicit temperature parameters.
    - Streams reconciled AI SDK 7 `data-agent-status` frames (`id: "turn-progress"`)
      with structured `steps[]` (`pending`/`in_progress`/`done`/`failed`), reuses
      failed checklist slots on model self-retry, detects output length caps
      (`MAX_OUTPUT_TOKENS = 2048`, `phase="truncated"`), and grounds concise,
      non-duplicative replies above interactive UI cards.
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import time
from typing import Annotated, Any, Callable, Final, Literal, Mapping, Sequence, TypedDict
from uuid import uuid4

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import (
    AIMessage,
    AIMessageChunk,
    BaseMessage,
    HumanMessage,
    SystemMessage,
    ToolMessage,
)
from langchain_core.messages.utils import message_chunk_to_message
from langchain_core.outputs import ChatGenerationChunk, ChatResult
from langchain_core.tools import ToolException
from langchain_openai import ChatOpenAI
from langgraph.config import get_stream_writer
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import add_messages
from pydantic import ValidationError

from app.pricing import compute_turn_costs, ensure_model_prices_loaded
from app.router import RouteDecision
from app.summaries import build_fallback_summary
from app.tools import build_agent_tools
from app.twin import DerivedTwinState, Mutation, compute_twin_state

AI_GATEWAY_BASE_URL: Final[str] = "https://ai-gateway.vercel.sh/v1"
MAX_MODEL_CALLS: Final[int] = 6
MAX_OUTPUT_TOKENS: Final[int] = 2048

# Time budgets (seconds). The HTTP stream is cut at 55 s (ui_stream.py); these keep a
# turn well inside that and make sure it ends with an answer instead of a timeout.
TURN_BUDGET_SECONDS: Final[float] = 45.0
MIN_SECONDS_FOR_MODEL_CALL: Final[float] = 6.0
FIRST_OUTPUT_DEADLINE_SECONDS: Final[float] = 18.0
MODEL_CALL_DEADLINE_SECONDS: Final[float] = 30.0
PLAYBOOK_SUMMARY_FIRST_OUTPUT_SECONDS: Final[float] = 12.0
PLAYBOOK_SUMMARY_DEADLINE_SECONDS: Final[float] = 20.0
PLAYBOOK_SUMMARY_MAX_TOKENS: Final[int] = 900
MAX_MODEL_ATTEMPTS_PER_CALL: Final[int] = 2

FALLBACK_SERVED_MODEL: Final[str] = "none (summary written by code)"

# Starter playbooks map to exactly one tool, so a click runs that tool first and only
# asks a model to write the summary. Free-typed prompts never take this path.
PLAYBOOK_IDS: Final[tuple[str, ...]] = (
    "creative-404-guard",
    "cross-channel-roas",
    "paid-social-reallocation",
    "daily-pacing-guardrail",
)
_SOCIAL_CHANNEL_IDS: Final[frozenset[str]] = frozenset({"linkedin_ads", "meta_ads"})
_SEARCH_CHANNEL_IDS: Final[frozenset[str]] = frozenset({"google_ads"})


def normalize_playbook_id(raw: Any) -> str | None:
    """Return a known starter playbook ID, or None for anything else."""
    return raw if isinstance(raw, str) and raw in PLAYBOOK_IDS else None


def resolve_playbook_tool_call(
    playbook_id: str,
    state: DerivedTwinState,
) -> tuple[str, dict[str, Any]]:
    """Return the tool name and arguments a starter playbook always runs."""
    if playbook_id == "creative-404-guard":
        return "audit_campaign_hygiene", {}
    if playbook_id == "cross-channel-roas":
        return "analyze_in_sandbox", {"template_id": "channel_roas_summary"}
    if playbook_id == "daily-pacing-guardrail":
        return "compile_workflow", {"template": "daily-pacing-guardrail", "threshold": 15}
    if playbook_id == "paid-social-reallocation":
        social = [
            c for c in state.campaigns
            if c.channelId in _SOCIAL_CHANNEL_IDS and c.dailyBudget > 0
        ]
        search = [c for c in state.campaigns if c.channelId in _SEARCH_CHANNEL_IDS]
        args: dict[str, Any] = {}
        if social and search:
            args["from_campaign"] = min(social, key=lambda c: (c.roas, c.campaignId)).campaignId
            args["to_campaign"] = max(search, key=lambda c: (c.roas, c.campaignId)).campaignId
        return "propose_budget_reallocation", args
    raise ValueError(f"Unknown playbook {playbook_id!r}")


def classify_model_error(exc: BaseException) -> str:
    """Map a model-call exception to a short reason used in messages and telemetry."""
    status = getattr(exc, "status_code", None)
    if status in (402, 403):
        return "credits"
    if status == 429:
        return "rate_limited"
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
        return "timeout"
    return "unavailable"


_MODEL_FAILURE_MESSAGES: Final[dict[str, str]] = {
    "credits": (
        "The AI models behind this demo are out of free quota right now. "
        "Starter playbooks still work; please retry your question in a minute."
    ),
    "rate_limited": (
        "The free AI models are rate-limited right now. "
        "Starter playbooks still work; please retry your question in a minute."
    ),
    "timeout": (
        "The AI model took too long to respond. "
        "Starter playbooks still work; please retry your question."
    ),
    "unavailable": (
        "The AI model is unavailable right now. "
        "Starter playbooks still work; please retry your question in a minute."
    ),
    "empty": (
        "The AI model returned no answer. Please retry your question."
    ),
}


class _NoOutputTimeout(Exception):
    """Raised when a model call produced no visible output before its deadline."""

FailoverMode = Literal["none", "gateway", "simulated", "retry"]
ModelFactory = Callable[[str, Sequence[str]], BaseChatModel]


_TOOL_STATUS_LABELS: Final[dict[str, str]] = {
    "audit_campaign_hygiene": "Auditing landing pages for 404 links and UTM tracking gaps…",
    "analyze_in_sandbox": "Calculating channel spend, pipeline, and ROAS…",
    "propose_budget_reallocation": "Simulating budget shift and expected ROAS impact…",
    "compile_workflow": "Building 6-step workflow and morning brief…",
}

_TOOL_STEP_TITLES: Final[dict[str, str]] = {
    "audit_campaign_hygiene": "Audit landing pages & UTM tags",
    "analyze_in_sandbox": "Analyze channel spend, pipeline & ROAS",
    "propose_budget_reallocation": "Simulate budget shift & 30-day forecast",
    "compile_workflow": "Build recurring campaign check",
}


class SyntheticPrimaryOutageError(RuntimeError):
    """Synthetic HTTP 503 raised locally when injectFailure is enabled."""

    status_code: int = 503


class AgentState(TypedDict):
    """Per-turn LangGraph state rebuilt statelessly from UIMessage history."""

    messages: Annotated[list[BaseMessage], add_messages]
    model_calls: int
    pending_telemetry: dict[str, Any] | None


class GatewayChatOpenAI(ChatOpenAI):
    """ChatOpenAI subclass preserving AI Gateway model_name, cost, and routing metadata."""

    def _convert_chunk_to_generation_chunk(
        self,
        chunk: dict[str, Any],
        default_chunk_class: type,
        base_generation_info: dict[str, Any] | None,
    ) -> ChatGenerationChunk | None:
        gen_chunk = super()._convert_chunk_to_generation_chunk(
            chunk, default_chunk_class, base_generation_info
        )
        if gen_chunk is None:
            return None

        extra_info: dict[str, Any] = dict(gen_chunk.generation_info or {})
        model_name = chunk.get("model")
        if isinstance(model_name, str) and model_name.strip():
            extra_info["model_name"] = model_name.strip()

        usage = chunk.get("usage")
        if isinstance(usage, Mapping) and usage.get("cost") is not None:
            extra_info["gateway_cost"] = usage["cost"]

        prov_meta = chunk.get("provider_metadata") or chunk.get("providerMetadata")
        if isinstance(prov_meta, Mapping):
            extra_info["gateway_provider_metadata"] = dict(prov_meta)
            gw_meta = prov_meta.get("gateway")
            if isinstance(gw_meta, Mapping) and gw_meta.get("cost") is not None:
                extra_info["gateway_cost"] = gw_meta["cost"]

        if extra_info:
            gen_chunk.generation_info = extra_info
            gen_chunk.message.response_metadata.update(extra_info)
        return gen_chunk

    def _create_chat_result(
        self,
        response: dict[str, Any] | Any,
        generation_info: dict[str, Any] | None = None,
    ) -> ChatResult:
        result = super()._create_chat_result(response, generation_info)
        raw = response if isinstance(response, Mapping) else (
            response.model_dump() if hasattr(response, "model_dump") else {}
        )
        if isinstance(raw, Mapping) and result.generations:
            extra_meta: dict[str, Any] = {}
            if isinstance(raw.get("model"), str) and raw["model"].strip():
                extra_meta["model_name"] = raw["model"].strip()
            usage = raw.get("usage")
            if isinstance(usage, Mapping) and usage.get("cost") is not None:
                extra_meta["gateway_cost"] = usage["cost"]
            prov_meta = raw.get("provider_metadata") or raw.get("providerMetadata")
            if isinstance(prov_meta, Mapping):
                extra_meta["gateway_provider_metadata"] = dict(prov_meta)
                gw_meta = prov_meta.get("gateway")
                if isinstance(gw_meta, Mapping) and gw_meta.get("cost") is not None:
                    extra_meta["gateway_cost"] = gw_meta["cost"]
            if extra_meta:
                gen = result.generations[0]
                gen.generation_info = {**(gen.generation_info or {}), **extra_meta}
                gen.message.response_metadata.update(extra_meta)
        return result


def resolve_gateway_api_key() -> str | None:
    """Resolve non-empty AI Gateway API key or Vercel OIDC token from environment."""
    for env_name in ("AI_GATEWAY_API_KEY", "VERCEL_OIDC_TOKEN"):
        raw = os.getenv(env_name)
        if raw and raw.strip():
            return raw.strip()
    return None


def build_model(primary: str, fallbacks: Sequence[str]) -> GatewayChatOpenAI:
    """Instantiate a per-request ChatOpenAI client omitting temperature."""
    gateway: dict[str, Any] = {
        "models": list(fallbacks),
        "caching": "auto",
    }
    if os.getenv("GATEWAY_REPORTING_TAGS") == "1":
        gateway["tags"] = ["app:relay-studio-demo"]

    # Never pass temperature: anthropic/claude-*-5.5 rejects temperature parameters.
    return GatewayChatOpenAI(
        model=primary,
        base_url=AI_GATEWAY_BASE_URL,
        api_key=resolve_gateway_api_key(),
        max_tokens=MAX_OUTPUT_TOKENS,
        stream_usage=True,
        use_responses_api=False,
        extra_body={"providerOptions": {"gateway": gateway}},
    )


def build_system_prompt(state: DerivedTwinState) -> str:
    """Build an R4-sanitized operational system prompt with current Digital Twin numbers."""
    channel_lines = ", ".join(
        f"{ch.channel} (${ch.dailyBudget:,.2f}/day, {ch.roas:.2f}x ROAS, "
        f"{ch.brokenCreatives} broken URLs, {ch.utmViolations} UTM issues)"
        for ch in state.channels
    )
    campaign_lines = "; ".join(
        f"{c.campaignId} ({c.name}, {c.channel}, ${c.dailyBudget:,.2f}/day, {c.roas:.2f}x ROAS)"
        for c in state.campaigns
    )
    return (
        "You are Relay, the paid media and campaign operations assistant for a Marketing Manager at Fieldstone "
        "inside Relay Studio. Speak in plain, practical paid-media language focused on budget pacing, creative links, "
        "UTM attribution, pipeline, and return on ad spend (ROAS). Use exact dollar amounts, counts, and ROAS figures "
        "from tool outputs and the active campaign summary below.\n\n"
        "Communication & workspace rules:\n"
        "- Never expose engineering or infrastructure terms in chat replies: do NOT mention 'Digital Twin', 'SQL', "
        "'SQLite', 'Sandbox', 'Temporal', 'DAG', 'SSE', 'slug', 'workflowId', or raw cron syntax like '0 7 * * *'. "
        "Translate schedules into plain English (for example, 'every morning at 7:00 AM UTC').\n"
        "- Never invent non-existent pages, library dashboards, or filesystem paths. Relay Studio has two pages only: "
        "the main campaign workspace (`/`) and shared playbook links (`/p/[slug]`).\n"
        "- Recurring checks created via `compile_workflow` appear right in the conversation card AND are saved in the "
        "`Workflows` flyout button in the top bar, where the marketing manager can select any check by name, view its "
        "visual step-by-step flow, click `Preview check now`, or share it with teammates.\n\n"
        "Response conciseness & visual card de-duplication rules (strict):\n"
        "- Rich interactive visual cards render directly above your text reply whenever you run a tool:\n"
        "  * `audit_campaign_hygiene` already displays channel spend-at-risk bars, itemized broken URL / UTM rows, and the 1-click fix button.\n"
        "  * `analyze_in_sandbox` already displays the chart and performance table.\n"
        "  * `propose_budget_reallocation` already displays before/after campaign bars, blended ROAS impact, and the 30-day P10/P50/P90 forecast.\n"
        "  * `compile_workflow` already displays the 6-step schedule and morning brief.\n"
        "- NEVER repeat a tool card's full dataset or emit duplicate Markdown tables in chat prose after a tool card ran. Keep post-tool prose to 2–4 short bullets or 2–3 crisp sentences (~60–110 words max) covering only the headline impact, highest-priority channel/campaign, and the next decision.\n"
        "- Use human-readable campaign names and plain channel names; never list internal IDs (`hyg_*`, `cmp_*`, `ag_*`) in prose unless explicitly asked.\n"
        "- Single-table rule for ad-hoc Markdown replies (no tool card): include at most ONE compact Markdown table (at most 5–6 rows) focused on one slice (for example, channel summary OR top broken links), and briefly invite the user to click a suggested follow-up pill to load the next slice.\n\n"
        "Tool routing rules:\n"
        "- For broken 404 landing pages, ad status, or UTM tracking checks, call audit_campaign_hygiene.\n"
        "- For cross-channel or campaign return on ad spend (ROAS), spend, clicks, conversions, or pipeline breakdowns, "
        "call analyze_in_sandbox.\n"
        "- For shifting wasted spend or proposing daily budget changes, call propose_budget_reallocation. "
        "Budget proposals stay in draft until the marketing manager clicks Approve in the card; cite the "
        "simulated 30-day P10/P50/P90 pipeline forecast and probability of positive lift in plain language.\n"
        "- For recurring morning checks, pacing alerts, or Slack/Sheets briefs, call compile_workflow "
        "(pass a clear marketing `name` such as 'Weekday Paid Social Link & Pacing Check' when appropriate).\n"
        "- When a budget proposal is approved or declined, confirm the decision and summarize the updated "
        "daily budgets and blended ROAS.\n\n"
        f"Active paid media snapshot (applied changes: {state.totals.appliedMutations}):\n"
        f"- Portfolio totals: {state.totals.campaignCount} campaigns, {state.totals.adGroupCount} ad groups, "
        f"${state.totals.dailyBudget:,.2f}/day budget, {state.totals.blendedRoas:.2f}x blended ROAS, "
        f"{state.totals.brokenCreatives} broken 404 ads, {state.totals.utmViolations} UTM tracking issues "
        f"(${state.totals.spendAtRiskPerDay:,.2f}/day spend at risk).\n"
        f"- Channels: {channel_lines}.\n"
        f"- Campaigns: {campaign_lines}."
    )


def _extract_chunk_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, Mapping) and item.get("type") == "text":
                txt = item.get("text")
                if isinstance(txt, str):
                    parts.append(txt)
        return "".join(parts)
    return ""


def _gateway_attempted_failover(
    primary_model: str,
    served_model: str,
    response_metadata: Mapping[str, Any],
) -> bool:
    if served_model != primary_model:
        return True
    for meta_key in ("gateway_provider_metadata", "gateway"):
        meta = response_metadata.get(meta_key)
        if not isinstance(meta, Mapping):
            continue
        gw = meta.get("gateway") if "gateway" in meta and isinstance(meta.get("gateway"), Mapping) else meta
        if isinstance(gw, Mapping):
            direct_attempts = gw.get("modelAttempts") or gw.get("attempts")
            if isinstance(direct_attempts, list) and len(direct_attempts) > 1:
                return True
            routing = gw.get("routing")
            if isinstance(routing, Mapping):
                attempts = routing.get("modelAttempts") or routing.get("attempts")
                if isinstance(attempts, list) and len(attempts) > 1:
                    return True
    return False


def build_agent_graph(
    *,
    route: RouteDecision,
    mutations: Sequence[Mutation | Mapping[str, Any]] = (),
    twin_state: DerivedTwinState | None = None,
    inject_failure: bool = False,
    data_dir: Path | None = None,
    model_factory: ModelFactory | None = None,
    playbook_id: str | None = None,
) -> Any:
    """Compile a stateless per-request LangGraph tool-calling agent (checkpointer=None).

    With `playbook_id` set, the graph starts at a `playbook` node that issues the
    playbook's fixed tool call, so the result card streams before any model runs.
    """
    derived_state = (
        twin_state
        if twin_state is not None
        else compute_twin_state(mutations, data_dir=data_dir)
    )
    system_prompt = build_system_prompt(derived_state)
    tools = build_agent_tools(mutations, data_dir=data_dir)
    tool_map = {t.name: t for t in tools}
    factory: ModelFactory = model_factory if model_factory is not None else build_model
    is_live_gateway = model_factory is None
    progress_steps: list[dict[str, str]] = []
    active_playbook = normalize_playbook_id(playbook_id)
    turn_clock: dict[str, float] = {}
    # (tool name, canonical args) -> True once that exact call has returned in this turn.
    executed_tool_keys: set[str] = set()
    suppressed_call_ids: set[str] = set()
    turn_tool_results: list[tuple[str, Mapping[str, Any]]] = []

    def _seconds_left() -> float:
        started = turn_clock.setdefault("t0", time.monotonic())
        return TURN_BUDGET_SECONDS - (time.monotonic() - started)

    def _tool_key(name: str, args: Mapping[str, Any]) -> str:
        return name + ":" + json.dumps(dict(args), sort_keys=True, default=str)

    def _snapshot_steps() -> list[dict[str, str]]:
        return [dict(step) for step in progress_steps]

    def _set_step_status(step_id: str, next_status: str) -> None:
        for step in progress_steps:
            if step["id"] == step_id:
                step["status"] = next_status
                return

    def _insert_tool_step(step_id: str, title: str) -> None:
        if any(step["id"] == step_id for step in progress_steps):
            return
        # If an earlier attempt of the same tool failed and the model retries,
        # reuse that slot instead of duplicating failed rows in the checklist.
        for step in progress_steps:
            if step["title"] == title and step["status"] == "failed":
                step["id"] = step_id
                step["status"] = "pending"
                return
        synth_idx = next(
            (i for i, s in enumerate(progress_steps) if s["id"] == "synthesize"),
            len(progress_steps),
        )
        progress_steps.insert(
            synth_idx,
            {"id": step_id, "title": title, "status": "pending"},
        )

    async def model_node(state: AgentState) -> dict[str, Any]:
        if state["model_calls"] >= MAX_MODEL_CALLS:
            raise RuntimeError(f"Turn reached the maximum of {MAX_MODEL_CALLS} model calls.")

        if is_live_gateway:
            await ensure_model_prices_loaded()

        writer = get_stream_writer()
        writer({"kind": "step_start"})
        _seconds_left()
        if not progress_steps:
            progress_steps[:] = [
                {
                    "id": "plan",
                    "title": "Review request & live campaigns",
                    "status": "in_progress",
                },
                {
                    "id": "synthesize",
                    "title": "Summarize findings & next steps",
                    "status": "pending",
                },
            ]
            status_payload: dict[str, Any] = {
                "phase": "planning",
                "label": "Reviewing your active campaigns…",
                "focus": "Reviewing your active campaigns and budgets",
                "steps": _snapshot_steps(),
            }
        else:
            for step in progress_steps:
                if step["status"] == "in_progress":
                    step["status"] = "done"
            _set_step_status("plan", "done")
            _set_step_status("synthesize", "in_progress")
            status_payload = {
                "phase": "synthesizing",
                "label": "Summarizing findings and next steps…",
                "focus": "Summarizing findings and next steps",
                "steps": _snapshot_steps(),
            }
        writer(
            {
                "kind": "agent_status",
                "id": "turn-progress",
                "data": status_payload,
            }
        )

        t0 = time.perf_counter()
        # Inject a synthetic primary 503 outage locally when the X-Ray drill is
        # armed so we can verify fallback execution without waiting for a real
        # provider outage; badge `failover="simulated"` honestly in telemetry.
        if inject_failure:
            try:
                raise SyntheticPrimaryOutageError(
                    f"Simulated 503 outage for primary model {route.primary_model}"
                )
            except SyntheticPrimaryOutageError:
                if not route.fallback_models:
                    raise
                active_primary = route.fallback_models[0]
                active_fallbacks = route.fallback_models[1:]
                failover_mode: FailoverMode = "simulated"
        else:
            active_primary = route.primary_model
            active_fallbacks = route.fallback_models
            failover_mode = "none"

        is_playbook_summary = active_playbook is not None and bool(turn_tool_results)
        if is_playbook_summary:
            # The playbook's tool already ran. Hand the model the results as plain text
            # and ask only for the summary: no tools bound, so it cannot loop.
            history = [
                msg for msg in state["messages"]
                if not (isinstance(msg, ToolMessage) and str(msg.tool_call_id).startswith("pb_"))
                and not (
                    isinstance(msg, AIMessage)
                    and any(str(tc.get("id", "")).startswith("pb_") for tc in (msg.tool_calls or []))
                )
            ]
            results_text = json.dumps(
                [{"tool": name, "output": output} for name, output in turn_tool_results],
                separators=(",", ":"),
                default=str,
            )
            prompt_messages: list[BaseMessage] = [
                SystemMessage(content=system_prompt),
                *history,
                HumanMessage(
                    content=(
                        "The result card for this request is already on screen. Tool results:\n"
                        f"{results_text}\n\n"
                        "Write the short summary now, following the conciseness rules. "
                        "Do not call tools."
                    )
                ),
            ]
            first_output_deadline = PLAYBOOK_SUMMARY_FIRST_OUTPUT_SECONDS
            call_deadline = PLAYBOOK_SUMMARY_DEADLINE_SECONDS
        else:
            prompt_messages = [
                SystemMessage(content=system_prompt),
                *state["messages"],
            ]
            first_output_deadline = FIRST_OUTPUT_DEADLINE_SECONDS
            call_deadline = MODEL_CALL_DEADLINE_SECONDS

        accumulated_chunk: AIMessageChunk | None = None
        final_ai_msg: AIMessage | None = None
        last_meta: dict[str, Any] = {}
        last_usage: Mapping[str, Any] | None = None
        emitted_text = False
        cut_short = False
        failure_reason: str | None = None

        candidates = [active_primary, *active_fallbacks]
        for attempt_idx in range(min(MAX_MODEL_ATTEMPTS_PER_CALL, len(candidates))):
            seconds_left = _seconds_left()
            if seconds_left < MIN_SECONDS_FOR_MODEL_CALL:
                failure_reason = failure_reason or "timeout"
                break
            attempt_primary = candidates[attempt_idx]
            attempt_fallbacks = tuple(candidates[attempt_idx + 1 :])
            llm = factory(attempt_primary, attempt_fallbacks)
            if is_playbook_summary:
                bound_llm: Any = llm.bind(max_tokens=PLAYBOOK_SUMMARY_MAX_TOKENS)
            else:
                bound_llm = llm.bind_tools(tools)

            accumulated_chunk = None
            final_ai_msg = None
            got_output = False
            call_started = time.monotonic()
            stream = bound_llm.astream(prompt_messages).__aiter__()
            try:
                while True:
                    elapsed = time.monotonic() - call_started
                    limit = min(call_deadline, seconds_left - 2.0)
                    if not got_output:
                        limit = min(limit, first_output_deadline)
                    remaining = limit - elapsed
                    if remaining <= 0:
                        raise asyncio.TimeoutError
                    try:
                        chunk = await asyncio.wait_for(stream.__anext__(), remaining)
                    except StopAsyncIteration:
                        break

                    delta_text = _extract_chunk_text(getattr(chunk, "content", ""))
                    if delta_text:
                        got_output = True
                        emitted_text = True
                        writer({"kind": "text_delta", "delta": delta_text})
                    if getattr(chunk, "tool_call_chunks", None) or getattr(chunk, "tool_calls", None):
                        got_output = True

                    chunk_meta = getattr(chunk, "response_metadata", None)
                    if isinstance(chunk_meta, Mapping) and chunk_meta:
                        last_meta.update(chunk_meta)
                    chunk_usage = getattr(chunk, "usage_metadata", None)
                    if isinstance(chunk_usage, Mapping) and chunk_usage:
                        last_usage = chunk_usage

                    if isinstance(chunk, AIMessageChunk):
                        accumulated_chunk = (
                            chunk if accumulated_chunk is None else accumulated_chunk + chunk
                        )
                    elif isinstance(chunk, AIMessage):
                        final_ai_msg = chunk
                failure_reason = None
                if attempt_idx > 0 and failover_mode == "none":
                    # This server retried on the next model after the first one failed.
                    failover_mode = "retry"
                active_primary = attempt_primary
                break
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - any provider failure takes the same path
                failure_reason = classify_model_error(exc)
                if emitted_text and failure_reason != "timeout":
                    # A provider error after text has streamed is reported as an error
                    # (redacted by ui_stream), as before.
                    raise
                if emitted_text:
                    # Deadline hit with text already on screen: keep it, mark it cut short.
                    cut_short = True
                    failure_reason = None
                    active_primary = attempt_primary
                    break
                accumulated_chunk = None
                final_ai_msg = None
            finally:
                closer = getattr(stream, "aclose", None)
                if closer is not None:
                    try:
                        await closer()
                    except Exception:  # noqa: BLE001
                        pass

        latency_ms = max(1, round((time.perf_counter() - t0) * 1000))

        if final_ai_msg is None:
            if accumulated_chunk is not None:
                converted = message_chunk_to_message(accumulated_chunk)
                final_ai_msg = (
                    converted
                    if isinstance(converted, AIMessage)
                    else AIMessage(content=str(converted.content))
                )
            else:
                final_ai_msg = AIMessage(content="")

        merged_meta: dict[str, Any] = {
            **dict(getattr(final_ai_msg, "response_metadata", None) or {}),
            **last_meta,
        }
        usage_meta: Mapping[str, Any] = (
            getattr(final_ai_msg, "usage_metadata", None) or last_usage or {}
        )

        raw_served = merged_meta.get("model_name") or merged_meta.get("model")
        served_model = (
            raw_served.strip()
            if isinstance(raw_served, str) and raw_served.strip()
            else active_primary
        )

        if failover_mode == "none" and not inject_failure and _gateway_attempted_failover(
            route.primary_model, served_model, merged_meta
        ):
            failover_mode = "gateway"

        in_tokens = max(0, int(usage_meta.get("input_tokens") or 0))
        out_tokens = max(0, int(usage_meta.get("output_tokens") or 0))
        in_details = usage_meta.get("input_token_details")
        cached_tokens = 0
        cache_write_tokens = 0
        if isinstance(in_details, Mapping):
            cached_tokens = max(0, int(in_details.get("cache_read") or 0))
            cache_write_tokens = max(0, int(in_details.get("cache_creation") or 0))

        cost_usd, baseline_cost_usd = compute_turn_costs(
            served_model=served_model,
            tier=route.tier,
            input_tokens=in_tokens,
            cached_tokens=cached_tokens,
            cache_write_tokens=cache_write_tokens,
            output_tokens=out_tokens,
            gateway_reported_cost=merged_meta.get("gateway_cost"),
        )

        answer_text = _extract_chunk_text(getattr(final_ai_msg, "content", "")).strip()
        has_tool_calls = bool(getattr(final_ai_msg, "tool_calls", None))
        summary_source = "model"
        if failure_reason is None and not answer_text and not has_tool_calls and not emitted_text:
            failure_reason = "empty"
        if failure_reason is not None:
            fallback_text = build_fallback_summary(turn_tool_results)
            if fallback_text:
                # A result card is already on screen: finish the turn with a summary
                # written from the tool's own numbers.
                writer({"kind": "text_delta", "delta": fallback_text})
                final_ai_msg = AIMessage(content=fallback_text)
                summary_source = "fallback"
                served_model = FALLBACK_SERVED_MODEL
                in_tokens = out_tokens = cached_tokens = 0
                cost_usd = baseline_cost_usd = 0.0
            else:
                writer({"kind": "error", "errorText": _MODEL_FAILURE_MESSAGES[failure_reason]})
                return {
                    "messages": [AIMessage(content="")],
                    "model_calls": state["model_calls"] + 1,
                    "pending_telemetry": None,
                }

        telemetry: dict[str, Any] = {
            "tier": route.tier,
            "routedBy": route.routed_by,
            "primaryModel": route.primary_model,
            "servedModel": served_model,
            "failover": failover_mode,
            "inputTokens": in_tokens,
            "cachedTokens": cached_tokens,
            "outputTokens": out_tokens,
            "costUsd": cost_usd,
            "baselineCostUsd": baseline_cost_usd,
            "latencyMs": latency_ms,
            "toolChosenBy": "playbook" if active_playbook is not None else "model",
            "summarySource": summary_source,
        }
        if failure_reason is not None:
            telemetry["modelFailure"] = failure_reason
        if route.routing_confidence is not None:
            telemetry["routingConfidence"] = route.routing_confidence
        if route.router_model is not None:
            telemetry["routerModel"] = route.router_model

        normalized_calls: list[dict[str, Any]] = []
        raw_tool_calls = getattr(final_ai_msg, "tool_calls", None) or []
        for tc in raw_tool_calls:
            tc_id = str(tc.get("id") or "").strip()
            if not tc_id:
                tc_id = f"call_{uuid4().hex[:10]}"
            tc_name = str(tc.get("name") or "").strip()
            tc_args = dict(tc["args"]) if isinstance(tc.get("args"), Mapping) else {}
            normalized_calls.append({"name": tc_name, "args": tc_args, "id": tc_id, "type": "tool_call"})

        if normalized_calls:
            final_ai_msg = AIMessage(
                content=final_ai_msg.content,
                tool_calls=normalized_calls,
                response_metadata=merged_meta,
            )
            for tc in normalized_calls:
                if _tool_key(tc["name"], tc["args"]) in executed_tool_keys:
                    # Same call already answered in this turn: no second card, no rerun.
                    suppressed_call_ids.add(tc["id"])
                    continue
                writer(
                    {
                        "kind": "tool_input",
                        "toolCallId": tc["id"],
                        "toolName": tc["name"],
                        "input": tc["args"],
                    }
                )
            return {
                "messages": [final_ai_msg],
                "model_calls": state["model_calls"] + 1,
                "pending_telemetry": telemetry,
            }

        finish_reason = str(
            merged_meta.get("finish_reason") or merged_meta.get("stop_reason") or ""
        ).strip().lower()
        if cut_short or (finish_reason in ("length", "max_tokens") and summary_source == "model"):
            writer(
                {
                    "kind": "agent_status",
                    "id": "turn-truncated",
                    "data": {
                        "phase": "truncated",
                        "label": "Response reached the length limit and was cut short.",
                    },
                }
            )

        writer({"kind": "telemetry", "data": telemetry})
        writer({"kind": "step_finish"})
        return {
            "messages": [final_ai_msg],
            "model_calls": state["model_calls"] + 1,
            "pending_telemetry": None,
        }

    async def tools_node(state: AgentState) -> dict[str, Any]:
        writer = get_stream_writer()
        last_msg = state["messages"][-1]
        tool_calls = getattr(last_msg, "tool_calls", None) or []
        tool_messages: list[ToolMessage] = []

        _set_step_status("plan", "done")
        for step in progress_steps:
            if step["status"] == "in_progress":
                step["status"] = "done"

        for tc in tool_calls:
            cid = str(tc["id"])
            tname = str(tc["name"])
            if cid in suppressed_call_ids:
                continue
            _insert_tool_step(
                f"tool:{cid}",
                _TOOL_STEP_TITLES.get(tname, tname.replace("_", " ").capitalize()),
            )

        for tc in tool_calls:
            call_id = str(tc["id"])
            tool_name = str(tc["name"])
            step_id = f"tool:{call_id}"
            tool_args = tc.get("args") if isinstance(tc.get("args"), Mapping) else {}
            if call_id in suppressed_call_ids:
                tool_messages.append(
                    ToolMessage(
                        content=json.dumps(
                            {
                                "note": (
                                    "This exact call already ran earlier in this turn and its "
                                    "result is above. Do not repeat it. Continue with a "
                                    "different step or write the final answer."
                                )
                            }
                        ),
                        tool_call_id=call_id,
                        name=tool_name,
                    )
                )
                continue
            target_tool = tool_map.get(tool_name)
            if target_tool is None:
                _set_step_status(step_id, "failed")
                err_msg = f"Unknown tool requested: {tool_name}"
                writer(
                    {
                        "kind": "tool_error",
                        "toolCallId": call_id,
                        "errorText": err_msg,
                    }
                )
                tool_messages.append(
                    ToolMessage(
                        content=json.dumps({"error": err_msg}),
                        tool_call_id=call_id,
                        name=tool_name,
                        status="error",
                    )
                )
                continue

            try:
                _set_step_status(step_id, "in_progress")
                status_label = _TOOL_STATUS_LABELS.get(
                    tool_name, f"Running {tool_name}…"
                )
                writer(
                    {
                        "kind": "agent_status",
                        "id": "turn-progress",
                        "data": {
                            "phase": "tool",
                            "label": status_label,
                            "focus": status_label.rstrip("…"),
                            "steps": _snapshot_steps(),
                        },
                    }
                )
                if tool_name == "analyze_in_sandbox":
                    writer(
                        {
                            "kind": "sandbox_status",
                            "data": {
                                "toolCallId": call_id,
                                "stage": "provisioning",
                                "label": "Provisioning ephemeral microVM",
                            },
                        }
                    )
                    writer(
                        {
                            "kind": "sandbox_status",
                            "data": {
                                "toolCallId": call_id,
                                "stage": "executing_sql",
                                "label": "Running parameterized sqlite3 over CSV snapshot",
                            },
                        }
                    )
                if tool_name == "propose_budget_reallocation":
                    writer(
                        {
                            "kind": "sandbox_status",
                            "data": {
                                "toolCallId": call_id,
                                "stage": "provisioning",
                                "label": "Provisioning isolated microVM for Monte Carlo forecast",
                            },
                        }
                    )
                    writer(
                        {
                            "kind": "sandbox_status",
                            "data": {
                                "toolCallId": call_id,
                                "stage": "executing_sql",
                                "label": "Running 2,000-trial diminishing-returns simulation",
                            },
                        }
                    )
                result = await target_tool.ainvoke(dict(tool_args))
                _set_step_status(step_id, "done")
                executed_tool_keys.add(_tool_key(tool_name, tool_args))
                if isinstance(result, Mapping):
                    turn_tool_results.append((tool_name, result))
                writer(
                    {
                        "kind": "tool_output",
                        "toolCallId": call_id,
                        "output": result,
                    }
                )
                if tool_name in ("analyze_in_sandbox", "propose_budget_reallocation"):
                    writer(
                        {
                            "kind": "sandbox_status",
                            "data": {
                                "toolCallId": call_id,
                                "stage": "completed",
                                "label": (
                                    "MicroVM forecast complete · P10/P50/P90 returned"
                                    if tool_name == "propose_budget_reallocation"
                                    else "MicroVM complete · compact JSON returned"
                                ),
                            },
                        }
                    )
                tool_messages.append(
                    ToolMessage(
                        content=json.dumps(result, separators=(",", ":"), allow_nan=False),
                        tool_call_id=call_id,
                        name=tool_name,
                    )
                )
            except (ValidationError, ValueError, KeyError, TypeError, ToolException, RuntimeError) as exc:
                _set_step_status(step_id, "failed")
                err_text = str(exc) or f"Tool {tool_name} failed"
                writer(
                    {
                        "kind": "tool_error",
                        "toolCallId": call_id,
                        "errorText": err_text,
                    }
                )
                tool_messages.append(
                    ToolMessage(
                        content=json.dumps({"error": err_text}),
                        tool_call_id=call_id,
                        name=tool_name,
                        status="error",
                    )
                )

        if state.get("pending_telemetry") is not None:
            writer({"kind": "telemetry", "data": state["pending_telemetry"]})
        writer({"kind": "step_finish"})
        return {
            "messages": tool_messages,
            "pending_telemetry": None,
        }

    async def playbook_node(state: AgentState) -> dict[str, Any]:
        """Issue the starter playbook's fixed tool call without asking a model."""
        assert active_playbook is not None
        writer = get_stream_writer()
        writer({"kind": "step_start"})
        _seconds_left()
        tool_name, tool_args = resolve_playbook_tool_call(active_playbook, derived_state)
        call_id = f"pb_{uuid4().hex[:12]}"
        progress_steps[:] = [
            {
                "id": f"tool:{call_id}",
                "title": _TOOL_STEP_TITLES.get(tool_name, tool_name),
                "status": "pending",
            },
            {
                "id": "synthesize",
                "title": "Summarize findings & next steps",
                "status": "pending",
            },
        ]
        writer(
            {
                "kind": "tool_input",
                "toolCallId": call_id,
                "toolName": tool_name,
                "input": tool_args,
            }
        )
        return {
            "messages": [
                AIMessage(
                    content="",
                    tool_calls=[
                        {"name": tool_name, "args": tool_args, "id": call_id, "type": "tool_call"}
                    ],
                )
            ],
            "model_calls": state["model_calls"],
            "pending_telemetry": None,
        }

    async def limit_reached_node(state: AgentState) -> dict[str, Any]:
        writer = get_stream_writer()
        writer(
            {
                "kind": "error",
                "errorText": f"Turn reached the maximum of {MAX_MODEL_CALLS} model calls.",
            }
        )
        return {"pending_telemetry": None}

    def route_after_model(state: AgentState) -> Literal["tools", "__end__"]:
        last_msg = state["messages"][-1]
        if getattr(last_msg, "tool_calls", None):
            return "tools"
        return END

    def route_after_tools(state: AgentState) -> Literal["model", "limit_reached"]:
        if state["model_calls"] >= MAX_MODEL_CALLS:
            return "limit_reached"
        return "model"

    workflow = StateGraph(AgentState)
    workflow.add_node("model", model_node)
    workflow.add_node("tools", tools_node)
    workflow.add_node("limit_reached", limit_reached_node)
    if active_playbook is not None:
        workflow.add_node("playbook", playbook_node)
        workflow.add_edge(START, "playbook")
        workflow.add_edge("playbook", "tools")
    else:
        workflow.add_edge(START, "model")
    workflow.add_conditional_edges("model", route_after_model)
    workflow.add_conditional_edges("tools", route_after_tools)
    workflow.add_edge("limit_reached", END)
    return workflow.compile(checkpointer=None)
