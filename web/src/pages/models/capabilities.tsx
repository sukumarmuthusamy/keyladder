import { STATUS_META } from '@/components/ui/StatusPill';
import { Badge } from '@/components/ui/Badge';
import type { CapabilityValue } from '@/api/untyped';

/** Compact capability cell: the capability name with the evidence icon; the state is in text for AT. */
export function CapabilityChip({
  name,
  state,
}: {
  name: string;
  state: CapabilityValue['state'] | undefined;
}) {
  const s = state ?? 'unknown';
  const meta = STATUS_META[s];
  return (
    <Badge
      tone={meta.tone}
      icon={meta.icon}
      dashed={meta.dashed}
      title={`${name}: ${meta.label}. ${meta.description}`}
    >
      {name.replace('_', ' ')}
      <span className="sr-only">: {meta.label}</span>
    </Badge>
  );
}
