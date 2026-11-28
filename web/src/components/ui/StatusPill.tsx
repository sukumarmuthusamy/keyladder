import {
  BookOpen,
  CircleCheck,
  CircleHelp,
  CircleMinus,
  CircleX,
  Hourglass,
  CalendarX,
  Lightbulb,
  ShieldCheck,
  ShieldX,
  TriangleAlert,
  Unplug,
} from 'lucide-react';
import type { ReactNode } from 'react';
import { Badge } from './Badge';
import type { Tone } from './Badge';

/** Deployment / credential health as reported by the gateway. */
export type HealthStatus =
  'healthy' | 'degraded' | 'cooldown' | 'open' | 'quarantined' | 'expired' | 'disabled' | 'unknown';
/** Model capability evidence level (architecture §3). */
export type CapabilityState = 'verified' | 'documented' | 'inferred' | 'unknown' | 'unsupported';
export type Status = HealthStatus | CapabilityState;

interface StatusMeta {
  tone: Tone;
  icon: ReactNode;
  label: string;
  description: string;
  dashed?: boolean;
}

/**
 * Every state has a distinct icon shape AND a text label; color is the third cue, never the only one.
 * Exported so tables/legends can reuse the same wording.
 */
// eslint-disable-next-line react-refresh/only-export-components -- shared vocabulary
export const STATUS_META: Record<Status, StatusMeta> = {
  healthy: {
    tone: 'success',
    icon: <CircleCheck />,
    label: 'Healthy',
    description: 'Recent requests succeeded.',
  },
  degraded: {
    tone: 'warning',
    icon: <TriangleAlert />,
    label: 'Degraded',
    description: 'Elevated errors or latency; still receiving traffic.',
  },
  cooldown: {
    tone: 'violet',
    icon: <Hourglass />,
    label: 'Cooldown',
    description: 'Temporarily skipped after a rate limit or quota response.',
  },
  open: {
    tone: 'danger',
    icon: <Unplug />,
    label: 'Circuit open',
    description: 'Circuit breaker open after repeated failures; no traffic until a probe succeeds.',
  },
  quarantined: {
    tone: 'danger',
    icon: <ShieldX />,
    label: 'Quarantined',
    description: 'The provider rejected the key (auth failed). Skipped until a test succeeds.',
  },
  expired: {
    tone: 'danger',
    icon: <CalendarX />,
    label: 'Expired',
    description: 'Past its expiry date; never routed.',
  },
  disabled: {
    tone: 'neutral',
    icon: <CircleMinus />,
    label: 'Disabled',
    description: 'Turned off by the owner.',
    dashed: true,
  },
  unknown: {
    tone: 'neutral',
    icon: <CircleHelp />,
    label: 'Unknown',
    description: 'No evidence yet.',
    dashed: true,
  },
  verified: {
    tone: 'success',
    icon: <ShieldCheck />,
    label: 'Verified',
    description: 'Confirmed by a live probe against this credential.',
  },
  documented: {
    tone: 'info',
    icon: <BookOpen />,
    label: 'Documented',
    description: 'Stated in provider documentation; not yet probed.',
  },
  inferred: {
    tone: 'warning',
    icon: <Lightbulb />,
    label: 'Inferred',
    description: 'Derived from model family or naming; treat as a guess.',
  },
  unsupported: {
    tone: 'danger',
    icon: <CircleX />,
    label: 'Unsupported',
    description: 'Known not to work.',
  },
};

export interface StatusPillProps {
  status: Status;
  /** Override the default label (keep it the same meaning). */
  label?: string;
  /** Extra context appended after the label, e.g. "until 14:05". */
  detail?: string;
  /** Prefix for screen readers, e.g. "Health" → "Health: Cooldown, until 14:05". */
  context?: string;
}

export function StatusPill({ status, label, detail, context }: StatusPillProps) {
  const meta = STATUS_META[status];
  const text = label ?? meta.label;
  return (
    <Badge tone={meta.tone} icon={meta.icon} dashed={meta.dashed} title={meta.description}>
      {context ? <span className="sr-only">{context}: </span> : null}
      {text}
      {detail ? <span className="tabular"> · {detail}</span> : null}
    </Badge>
  );
}
