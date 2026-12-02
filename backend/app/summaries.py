"""Code-written turn summaries used when no model produces one in time.

Every sentence is built only from the tool's own output, so the numbers match the
card above the text. These are a reliability backstop: free-tier models can be slow,
throttled, or withdrawn, and a turn that already has a result card should still end
with a readable answer. Telemetry marks such turns `summarySource="fallback"`.
"""

from __future__ import annotations

from typing import Any, Mapping, Sequence


def _money(value: Any) -> str:
    try:
        amount = float(value)
    except (TypeError, ValueError):
        return "$0"
    sign = "-" if amount < 0 else ""
    amount = abs(amount)
    if amount >= 100 or amount == int(amount):
        return f"{sign}${amount:,.0f}"
    return f"{sign}${amount:,.2f}"


def _roas(value: Any) -> str:
    try:
        return f"{float(value):.2f}x"
    except (TypeError, ValueError):
        return "n/a"


def summarize_hygiene(output: Mapping[str, Any]) -> str:
    broken = int(output.get("brokenCount") or 0)
    utm = int(output.get("utmCount") or 0)
    risk = output.get("totalSpendAtRiskPerDay") or 0
    if broken == 0 and utm == 0:
        return "No open broken landing pages or UTM tracking issues right now. Nothing to fix."

    by_campaign: dict[str, float] = {}
    for item in output.get("flaggedItems") or []:
        if not isinstance(item, Mapping):
            continue
        name = str(item.get("campaignName") or item.get("campaignId") or "")
        if name:
            by_campaign[name] = by_campaign.get(name, 0.0) + float(
                item.get("dailySpendAtRisk") or 0.0
            )
    lines = [
        f"- **{broken} broken landing pages and {utm} UTM tracking issues** are open, "
        f"putting **{_money(risk)}/day** of spend at risk."
    ]
    if by_campaign:
        top_name, top_risk = max(by_campaign.items(), key=lambda kv: (kv[1], kv[0]))
        lines.append(f"- **Largest exposure:** {top_name} at {_money(top_risk)}/day.")
    lines.append("- **Next decision:** use the fix buttons in the card above; every fix can be undone.")
    return "\n".join(lines)


def summarize_analysis(output: Mapping[str, Any]) -> str:
    rows = [row for row in (output.get("table") or []) if isinstance(row, Mapping)]
    if not rows:
        return "The query returned no rows for that slice."
    label_key = next(
        (key for key in ("channel", "campaign_name", "campaign_id", "ad_group_id", "date") if key in rows[0]),
        None,
    )
    scored = [row for row in rows if isinstance(row.get("roas"), (int, float))]
    if label_key is None or label_key == "date" or len(scored) < 2:
        return (
            f"- The table above has **{len(rows)} rows** for this slice.\n"
            "- **Next decision:** pick a follow-up below to drill into a channel or campaign."
        )
    best = max(scored, key=lambda row: float(row["roas"]))
    worst = min(scored, key=lambda row: float(row["roas"]))
    return "\n".join(
        [
            f"- **Highest return:** {best[label_key]} at {_roas(best['roas'])} ROAS.",
            f"- **Lowest return:** {worst[label_key]} at {_roas(worst['roas'])} ROAS.",
            "- **Next decision:** consider moving budget from the lowest-return line toward the highest; "
            "the budget playbook drafts that shift for approval.",
        ]
    )


def summarize_reallocation(output: Mapping[str, Any]) -> str:
    source = output.get("fromCampaignName") or output.get("fromCampaign") or "the source campaign"
    target = output.get("toCampaignName") or output.get("toCampaign") or "the target campaign"
    lines = [
        f"- **Draft:** move **{_money(output.get('amountPerDay'))}/day** from {source} to {target}.",
        f"- **Blended ROAS:** {_roas(output.get('blendedRoasBefore'))} today, "
        f"{_roas(output.get('blendedRoasAfter'))} projected.",
    ]
    sim = output.get("simulation")
    if isinstance(sim, Mapping):
        lines.append(
            f"- **30-day pipeline forecast:** {_money(sim.get('incrementalPipelineP50'))} expected "
            f"({_money(sim.get('incrementalPipelineP10'))} to {_money(sim.get('incrementalPipelineP90'))}), "
            f"{float(sim.get('probabilityOfPositiveLiftPct') or 0):.0f}% chance of a positive lift."
        )
    lines.append("- **Next decision:** adjust the amount in the card, then approve or decline. Nothing changes until you approve.")
    return "\n".join(lines)


def summarize_workflow(output: Mapping[str, Any]) -> str:
    title = output.get("title") or "Recurring campaign check"
    channels = output.get("channels") or []
    threshold = output.get("threshold")
    return "\n".join(
        [
            f"- **Saved:** \"{title}\" across {len(channels)} channel{'s' if len(channels) != 1 else ''}, "
            f"alerting when at least {threshold}% of daily spend is at risk.",
            "- **Where to find it:** the Workflows button in the top bar.",
            "- **Next decision:** click Preview check now in the card to see what it would flag today.",
        ]
    )


_SUMMARIZERS = {
    "audit_campaign_hygiene": summarize_hygiene,
    "analyze_in_sandbox": summarize_analysis,
    "propose_budget_reallocation": summarize_reallocation,
    "compile_workflow": summarize_workflow,
}


def build_fallback_summary(tool_results: Sequence[tuple[str, Mapping[str, Any]]]) -> str:
    """Summarize the last result of each distinct tool that ran in this turn."""
    latest: dict[str, Mapping[str, Any]] = {}
    for tool_name, output in tool_results:
        if tool_name in _SUMMARIZERS and isinstance(output, Mapping):
            latest.pop(tool_name, None)
            latest[tool_name] = output
    if not latest:
        return ""
    return "\n\n".join(_SUMMARIZERS[name](output) for name, output in latest.items())
