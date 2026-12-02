'use client';

/**
 * Opt-in Architect X-Ray per-turn AI Gateway telemetry bar.
 *
 * Aggregates `data-telemetry` SSE frames emitted by `backend/app/agent.py`,
 * showing active tier, `servedModel`, token counts, latency, and a 2-hop
 * failover waterfall whenever AI Gateway or the synthetic 503 drill reroutes
 * to a fallback model.
 */

import React from 'react';
import type { TelemetryData } from '@/lib/types';

interface TelemetryStripProps {
  entries: TelemetryData[];
  onOpenFinOps?: () => void;
}

export function TelemetryStrip({ entries, onOpenFinOps }: TelemetryStripProps) {
  if (entries.length === 0) {
    return null;
  }

  const first = entries[0];
  const last = entries[entries.length - 1];
  const failoverEntry = entries.find(
    (entry) =>
      entry.failover === 'gateway' ||
      entry.failover === 'simulated' ||
      entry.failover === 'retry',
  );
  const toolChosenByPlaybook = entries.some((entry) => entry.toolChosenBy === 'playbook');
  const fallbackEntry = entries.find((entry) => entry.summarySource === 'fallback');

  const totalInputTokens = entries.reduce((sum, item) => sum + item.inputTokens, 0);
  const totalCachedTokens = entries.reduce((sum, item) => sum + item.cachedTokens, 0);
  const totalOutputTokens = entries.reduce((sum, item) => sum + item.outputTokens, 0);
  const totalLatencyMs = entries.reduce((sum, item) => sum + item.latencyMs, 0);
  const totalCostUsd = entries.reduce((sum, item) => sum + item.costUsd, 0);

  const displayedModel = failoverEntry ? failoverEntry.servedModel : last.servedModel;
  const failoverMode = failoverEntry ? failoverEntry.failover : 'none';

  return (
    <div
      className="telemetry-strip tabular-nums"
      data-testid="telemetry-strip"
      aria-label="Turn model telemetry"
    >
      <span className="telemetry-chip telemetry-tier">
        {`tier: ${first.tier}`}
      </span>
      <span className="telemetry-sep" aria-hidden="true">·</span>
      <span
        className="telemetry-item"
        title={first.routerModel ? `Router model: ${first.routerModel}` : undefined}
        data-testid="telemetry-routed-by"
      >
        {typeof first.routingConfidence === 'number'
          ? `routed: ${first.routedBy} (${Math.round(first.routingConfidence * 100)}%)`
          : `routed: ${first.routedBy}`}
      </span>
      <span className="telemetry-sep" aria-hidden="true">·</span>
      <span className="telemetry-item" data-testid="telemetry-served-model">
        {displayedModel}
      </span>
      <span className="telemetry-sep" aria-hidden="true">·</span>
      <span className="telemetry-item">
        {`${Math.round(totalLatencyMs).toLocaleString('en-US')} ms`}
      </span>
      <span className="telemetry-sep" aria-hidden="true">·</span>
      <span className="telemetry-item">
        {`${totalInputTokens.toLocaleString('en-US')} in (${totalCachedTokens.toLocaleString('en-US')} cached)`}
      </span>
      <span className="telemetry-sep" aria-hidden="true">·</span>
      <span className="telemetry-item">
        {`${totalOutputTokens.toLocaleString('en-US')} out`}
      </span>
      <span className="telemetry-sep" aria-hidden="true">·</span>
      <span className="telemetry-item">{`$${totalCostUsd.toFixed(4)}`}</span>
      {toolChosenByPlaybook ? (
        <>
          <span className="telemetry-sep" aria-hidden="true">·</span>
          <span
            className="telemetry-item"
            data-testid="telemetry-tool-chosen-by"
            title="Starter playbooks run one fixed tool first; no model chose it."
          >
            tool chosen by: playbook
          </span>
        </>
      ) : null}
      {fallbackEntry ? (
        <span
          className="telemetry-failover telemetry-failover-amber"
          data-testid="telemetry-fallback-summary-badge"
        >
          {`Summary written by code · model ${fallbackEntry.modelFailure ?? 'unavailable'}`}
        </span>
      ) : null}
      {failoverMode === 'retry' ? (
        <span
          className="telemetry-failover telemetry-failover-amber"
          data-testid="telemetry-failover-badge"
        >
          {`First model failed · app-level retry → ${displayedModel}`}
        </span>
      ) : null}

      {failoverMode === 'gateway' ? (
        <span
          className="telemetry-failover telemetry-failover-amber"
          data-testid="telemetry-failover-badge"
        >
          {`Gateway failover → ${displayedModel}`}
        </span>
      ) : null}

      {failoverMode === 'simulated' ? (
        <span
          className="telemetry-failover telemetry-failover-amber"
          data-testid="telemetry-failover-badge"
        >
          {`Simulated outage · app-level retry → ${displayedModel}`}
        </span>
      ) : null}

      {onOpenFinOps ? (
        <button
          type="button"
          className="telemetry-finops-btn mono-text"
          onClick={onOpenFinOps}
          data-testid="telemetry-finops-button"
        >
          FinOps math
        </button>
      ) : null}

      {failoverMode !== 'none' && failoverEntry ? (
        <div
          className="telemetry-waterfall mono-text tabular-nums"
          data-testid="telemetry-waterfall"
        >
          <span>{`1. ${failoverEntry.primaryModel} (${failoverMode === 'simulated' ? 'HTTP 503' : 'failed'})`}</span>
          <span aria-hidden="true">{' -> '}</span>
          <strong>
            {`2. ${failoverEntry.servedModel} (200 OK · ${Math.round(failoverEntry.latencyMs).toLocaleString('en-US')} ms)`}
          </strong>
        </div>
      ) : null}
    </div>
  );
}
