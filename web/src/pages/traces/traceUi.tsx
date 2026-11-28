import { Badge } from '@/components/ui/Badge';
import type { Tone } from '@/components/ui/Badge';
import { CircleCheck, CircleSlash, CircleX, Filter, Scissors } from 'lucide-react';
import type { ReactNode } from 'react';

const STATUS: Record<string, { tone: Tone; label: string; icon: ReactNode }> = {
  success: { tone: 'success', label: 'Success', icon: <CircleCheck /> },
  error: { tone: 'danger', label: 'Error', icon: <CircleX /> },
  rejected: { tone: 'warning', label: 'Rejected', icon: <Filter /> },
  partial: { tone: 'warning', label: 'Incomplete output', icon: <Scissors /> },
  cancelled: { tone: 'neutral', label: 'Cancelled', icon: <CircleSlash /> },
};

/** Trace status with icon + text. "partial" = the stream broke after output reached the client. */
export function TraceStatus({ status }: { status: string }) {
  const s = STATUS[status] ?? { tone: 'neutral' as Tone, label: status, icon: null };
  return (
    <Badge tone={s.tone} icon={s.icon}>
      {s.label}
    </Badge>
  );
}

/** Cost/usage confidence: observed (provider-reported), estimated, uncertain (may have been billed). */
export function Confidence({ value }: { value: string | null | undefined }) {
  if (!value) return null;
  const tone: Tone = value === 'observed' ? 'neutral' : value === 'uncertain' ? 'warning' : 'info';
  return (
    <Badge tone={tone} dashed={value !== 'observed'}>
      {value}
    </Badge>
  );
}
