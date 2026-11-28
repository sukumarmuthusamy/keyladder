import type { Model } from '@/api/types';
import type { EffectiveModel } from '@/api/untyped';

export const effectiveOf = (m: Model): EffectiveModel => m.effective;
export const overridesOf = (m: Model): EffectiveModel => m.overrides;

export const ALL_CAPS = [
  'chat',
  'streaming',
  'tools',
  'tool_choice',
  'parallel_tools',
  'json_object',
  'json_schema',
  'vision',
  'reasoning',
  'embeddings',
  'assistant_prefill',
];
