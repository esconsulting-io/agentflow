import type { CostRange, CostRepository } from './cost';
import { costAmount } from './cost-budget';
import type { ScopeRefResponse as ScopeRef } from '@es-agentflow/sdk';
import type { UsageRange, UsageRepository } from './usage';
import type { WorkspaceContext } from './workspace-scope';
import { sameRef } from './workspace-scope';

export type ChildScopeReportKind = 'cost' | 'usage';
export type ChildScopePeriod = { kind: 'cost'; range: CostRange } | { kind: 'usage'; range: UsageRange };
export type ChildScopeReport = {
  since: string;
  trend: { date: string; value: number }[];
} & (
  { kind: 'cost'; spend: number; funding: { limit: number; recorded: number | null; name: string; shared: boolean } | null } |
  { kind: 'usage'; requests: number; conversations: number; tokens: number }
);
export type ChildScopeReportRead = (context: WorkspaceContext, period: ChildScopePeriod, signal: AbortSignal) => Promise<ChildScopeReport>;

export function supportsChildScopeMetrics(scope: ScopeRef): boolean {
  return scope.provider === 'xplor' && ['hq', 'hq_pool', 'account'].includes(scope.scope_type);
}

export function createChildScopeReportRead(repositories: {
  cost(context: WorkspaceContext): CostRepository;
  usage(context: WorkspaceContext): UsageRepository;
}): ChildScopeReportRead {
  return async (context, period, signal) => {
    if (!context.path || !supportsChildScopeMetrics(context.path.scope)) throw new Error('Child reporting is unavailable for this scope.');
    if (period.kind === 'cost') {
      const root = repositories.cost(context);
      try {
        const host = await root.host(signal);
        if (!host.enabled || host.state !== 'ready' || host.canManageTenant !== true) throw new Error('Child cost is unavailable.');
        const repository = root.forHost?.(host) ?? root;
        const [summary, budget] = await Promise.all([
          repository.summary(period.range, signal),
          repository.budget(signal).catch(() => null),
        ]);
        signal.throwIfAborted();
        const primary = budget?.primary_budget;
        const limit = costAmount(primary?.effective_cap_usd, primary?.effective_cap_usd_exact);
        const target = context.path?.scope;
        const shared = Boolean(primary && target && !sameRef(target, {
          provider: primary.subject.provider,
          scope_type: primary.subject.subject_type,
          scope_id: primary.subject.subject_id,
        }));
        const name = primary?.subject.display_name || (primary?.subject.subject_type === 'tenant' ? 'Tenant level' : null) ||
          context.path?.segments.find(segment => primary && sameRef(segment.ref, {
            provider: primary.subject.provider, scope_type: primary.subject.subject_type, scope_id: primary.subject.subject_id,
          }))?.display_name;
        return {
          kind: 'cost', since: summary.since,
          spend: costAmount(summary.totals.cost_usd, summary.totals.cost_usd_exact) ?? summary.totals.cost_usd,
          funding: limit === null ? null : {
            limit, shared, name: name || (shared ? 'Shared funding' : 'This workspace'),
            recorded: costAmount(primary?.recorded_monthly_cost_usd, primary?.recorded_monthly_cost_usd_exact),
          },
          trend: summary.by_day.map(day => ({ date: day.date, value: day.cost_usd })),
        };
      } finally { root.retire?.(); }
    }

    const repository = repositories.usage(context);
    try {
      const host = await repository.host(signal);
      if (!host.enabled || host.state !== 'ready' || host.canManageTenant !== true || host.metricsAvailable === false) {
        throw new Error('Child usage is unavailable.');
      }
      const metrics = await repository.metrics(period.range, signal);
      signal.throwIfAborted();
      return {
        kind: 'usage', requests: metrics.totals.requests, conversations: metrics.totals.conversations,
        tokens: metrics.totals.total_tokens, since: metrics.since,
        trend: metrics.by_day.map(day => ({ date: day.date, value: day.requests })),
      };
    } finally { repository.retire?.(); }
  };
}
