/**
 * Playground helpers: reading the gateway's server-sent events and folding OpenAI chat chunks into a
 * message; validating the tools and response_format editors. Pure functions (unit-tested).
 */

export interface ToolCall {
  id: string;
  type: 'function';
  function: { name: string; arguments: string };
}

export interface Assembled {
  content: string;
  toolCalls: ToolCall[];
  finish: string | null;
  error: string | null;
}

export const emptyAssembled = (): Assembled => ({
  content: '',
  toolCalls: [],
  finish: null,
  error: null,
});

interface ChunkDelta {
  content?: string | null;
  tool_calls?: {
    index: number;
    id?: string | null;
    function?: { name?: string | null; arguments?: string | null } | null;
  }[];
}

interface Chunk {
  choices?: { delta?: ChunkDelta; finish_reason?: string | null }[];
  error?: { message?: string; code?: string };
}

/** Fold one SSE `data:` payload (a chat.completion.chunk or an error event) into `acc` (immutably). */
export function applyEvent(acc: Assembled, data: string): Assembled {
  if (data === '[DONE]') return acc;
  let ev: Chunk;
  try {
    ev = JSON.parse(data) as Chunk;
  } catch {
    return acc;
  }
  if (ev.error) {
    return { ...acc, error: ev.error.message ?? ev.error.code ?? 'stream error' };
  }
  let { content, finish } = acc;
  const calls = acc.toolCalls.map((c) => ({ ...c, function: { ...c.function } }));
  for (const choice of ev.choices ?? []) {
    const d = choice.delta;
    if (d?.content) content += d.content;
    for (const tc of d?.tool_calls ?? []) {
      let call = calls[tc.index];
      if (!call) {
        call = {
          id: tc.id ?? `call_${tc.index}`,
          type: 'function',
          function: { name: '', arguments: '' },
        };
        calls[tc.index] = call;
      }
      if (tc.id) call.id = tc.id;
      if (tc.function?.name) call.function.name += tc.function.name;
      if (tc.function?.arguments) call.function.arguments += tc.function.arguments;
    }
    if (choice.finish_reason) finish = choice.finish_reason;
  }
  return { ...acc, content, finish, toolCalls: calls.filter(Boolean) };
}

/** Read a text/event-stream body and call `onData` with each event's `data` (joined lines). */
export async function readSse(res: Response, onData: (data: string) => void): Promise<void> {
  const body = res.body;
  if (!body) return;
  const reader = body.getReader();
  const decoder = new TextDecoder();
  let buffer = '';
  const flush = (block: string) => {
    const lines = block.split('\n').filter((l) => l.startsWith('data:'));
    if (!lines.length) return;
    onData(lines.map((l) => l.slice(5).replace(/^ /, '')).join('\n'));
  };
  for (;;) {
    const { value, done } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true }).replace(/\r\n?/g, '\n');
    let at = buffer.indexOf('\n\n');
    while (at >= 0) {
      flush(buffer.slice(0, at));
      buffer = buffer.slice(at + 2);
      at = buffer.indexOf('\n\n');
    }
  }
  buffer += decoder.decode();
  if (buffer.trim()) flush(buffer);
}

export type Parsed<T> = { ok: true; value: T } | { ok: false; error: string };

const TOOL_NAME = /^[A-Za-z0-9_-]{1,64}$/;

/** The tools editor: empty = no tools; otherwise a JSON array of OpenAI function tools. */
export function parseTools(text: string): Parsed<Record<string, unknown>[] | null> {
  if (!text.trim()) return { ok: true, value: null };
  let value: unknown;
  try {
    value = JSON.parse(text);
  } catch (e) {
    return {
      ok: false,
      error: `Not valid JSON: ${e instanceof Error ? e.message : 'parse error'}`,
    };
  }
  if (!Array.isArray(value) || value.length === 0) {
    return { ok: false, error: 'Expected a non-empty JSON array of tools.' };
  }
  if (value.length > 128) return { ok: false, error: 'At most 128 tools.' };
  for (const [i, tool] of value.entries()) {
    const t = tool as {
      type?: unknown;
      function?: { name?: unknown; parameters?: unknown } | null;
    };
    if (typeof tool !== 'object' || tool === null || t.type !== 'function') {
      return { ok: false, error: `Tool ${i + 1}: "type" must be "function".` };
    }
    if (typeof t.function !== 'object' || t.function === null) {
      return { ok: false, error: `Tool ${i + 1}: missing "function" object.` };
    }
    if (typeof t.function.name !== 'string' || !TOOL_NAME.test(t.function.name)) {
      return {
        ok: false,
        error: `Tool ${i + 1}: "function.name" must be 1-64 letters, digits, "_" or "-".`,
      };
    }
    const params = t.function.parameters;
    if (
      params !== undefined &&
      (typeof params !== 'object' || params === null || Array.isArray(params))
    ) {
      return {
        ok: false,
        error: `Tool ${i + 1}: "function.parameters" must be a JSON Schema object.`,
      };
    }
  }
  return { ok: true, value: value as Record<string, unknown>[] };
}

/** The JSON schema editor: a JSON object (the schema itself). */
export function parseSchema(text: string): Parsed<Record<string, unknown>> {
  let value: unknown;
  try {
    value = JSON.parse(text);
  } catch (e) {
    return {
      ok: false,
      error: `Not valid JSON: ${e instanceof Error ? e.message : 'parse error'}`,
    };
  }
  if (typeof value !== 'object' || value === null || Array.isArray(value)) {
    return { ok: false, error: 'The schema must be a JSON object.' };
  }
  return { ok: true, value: value as Record<string, unknown> };
}
