import type { ChainStep } from '@/components/ui/FallbackChain';
import type { Decision } from '@/api/untyped';

/** Merge the plan with what happened: attempts, admission denials and skips, in plan order. */
export function chainFromDecision(d: Decision): ChainStep[] {
  const attempts = d.attempts ?? [];
  const denials = d.admission_denials ?? [];
  const skips = d.skipped ?? [];
  return (d.plan?.candidates ?? []).map((c) => {
    const att = [...attempts].reverse().find((a) => a.deployment_id === c.deployment_id);
    const denial = denials.find((x) => x.deployment_id === c.deployment_id);
    const skip = skips.find((x) => x.deployment_id === c.deployment_id);
    const base = {
      id: c.deployment_id,
      label: c.credential,
      sublabel: `${c.provider}/${c.model}${c.paid ? ' · paid' : ''}`,
    };
    if (att) {
      const dur =
        att.started_at && att.ended_at
          ? new Date(att.ended_at).getTime() - new Date(att.started_at).getTime()
          : undefined;
      const ok = att.outcome === 'success';
      return {
        ...base,
        status: ok ? ('succeeded' as const) : ('failed' as const),
        durationMs: dur,
        reasons: ok
          ? undefined
          : [
              {
                code: att.error_class ?? att.outcome,
                label: [att.http_status, att.error_class ?? att.outcome].filter(Boolean).join(' '),
              },
            ],
      };
    }
    if (denial) {
      return {
        ...base,
        status: 'rejected' as const,
        reasons: [
          {
            code: 'limit_exhausted',
            label: `limit ${denial.limit_name ?? ''}: ${denial.used ?? '?'}+${denial.requested ?? 1} > ${(denial.cap ?? 0) - (denial.reserve ?? 0)}`,
          },
        ],
      };
    }
    if (skip)
      return {
        ...base,
        status: 'rejected' as const,
        reasons: [{ code: skip.reason ?? 'skipped' }],
      };
    return { ...base, status: 'skipped' as const };
  });
}
