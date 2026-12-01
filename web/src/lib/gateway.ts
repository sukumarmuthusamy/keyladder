/** The gateway's OpenAI-compatible base URL as seen from this browser (same origin as the dashboard). */
export function gatewayBaseUrl(): string {
  return window.location.origin + '/v1';
}

/** Built-in route presets (docs/routing.md). An owner route with the same name replaces the preset. */
export const ROUTE_PRESETS: { name: string; description: string }[] = [
  { name: 'auto', description: 'Every enabled deployment, in priority order.' },
  { name: 'free', description: 'Like auto, free deployments only.' },
  { name: 'fast', description: 'Lowest observed latency first.' },
  { name: 'cheap', description: 'Lowest estimated cost first.' },
  { name: 'reliable', description: 'Highest observed success rate first.' },
  {
    name: 'reasoning',
    description: 'Only models with the reasoning capability, in priority order.',
  },
  {
    name: 'exact',
    description:
      'Strict JSON: only models with documented json_schema support; never falls back to one without.',
  },
];
