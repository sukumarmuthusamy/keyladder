import type { ReactNode } from 'react';
import { cx } from '@/lib/cx';
import { parseMarkdown } from '@/lib/markdown';
import type { MarkdownBlock } from '@/lib/markdown';
import styles from './Markdown.module.css';

/**
 * A deliberately small Markdown renderer for model output (Playground replies).
 *
 * Safety model: the text is parsed into React elements and every piece of text is a React string child,
 * so React escapes it. There is no `dangerouslySetInnerHTML`, no raw-HTML pass-through and no attribute
 * built from the input: `<script>` or `<img onerror>` in a reply show up as literal text. Links are not
 * made clickable: `[text](url)` renders as plain "text (url)".
 *
 * Supported: paragraphs, line breaks, **bold** / __bold__, *italic* / _italic_, `inline code`, fenced
 * code blocks (``` or ~~~), bulleted and numbered lists (nested by indentation), horizontal rules and
 * ATX headings (shown as a bold line, so model output never adds to the page's heading outline).
 * Everything else (tables, block quotes, images, HTML) stays text.
 */

const ESCAPABLE = '\\`*_{}[]()#+-.!>~|<';
const WORD = /[\p{L}\p{N}]/u;
const LINK = /^\[([^\]\n]+)\]\(([^()\s]+)\)/;

/** Where the closing delimiter of an emphasis run opened at `from` is, or -1. */
function findClose(src: string, delim: string, from: number): number {
  const ch = delim.charAt(0);
  let j = src.indexOf(delim, from);
  while (j !== -1) {
    // Use the end of a longer run ("***" closes "**" as its last two characters).
    let end = j + delim.length;
    while (src[end] === ch && delim.length === 2) end++;
    const at = end - delim.length;
    const before = src[at - 1];
    const after = src[end];
    const okSpace = before !== undefined && !/\s/.test(before) && at > from;
    const okRun = delim.length === 2 || (before !== ch && after !== ch);
    const okWord = ch !== '_' || after === undefined || !WORD.test(after);
    if (okSpace && okRun && okWord) return at;
    j = src.indexOf(delim, j + 1);
  }
  return -1;
}

function renderInline(src: string, key: string): ReactNode[] {
  const out: ReactNode[] = [];
  let buf = '';
  let n = 0;
  const flush = () => {
    if (buf) out.push(buf);
    buf = '';
  };
  const k = () => `${key}.${n++}`;
  let i = 0;
  while (i < src.length) {
    const c = src.charAt(i);
    if (c === '\\' && i + 1 < src.length && ESCAPABLE.includes(src.charAt(i + 1))) {
      buf += src.charAt(i + 1);
      i += 2;
      continue;
    }
    if (c === '\\' && src[i + 1] === '\n') {
      flush();
      out.push(<br key={k()} />);
      i += 2;
      continue;
    }
    if (c === '\n') {
      flush();
      out.push(<br key={k()} />);
      i++;
      continue;
    }
    if (c === '`') {
      let run = 1;
      while (src[i + run] === '`') run++;
      const fence = '`'.repeat(run);
      let close = src.indexOf(fence, i + run);
      while (close !== -1 && src[close + run] === '`') {
        let skip = close;
        while (src[skip] === '`') skip++;
        close = src.indexOf(fence, skip);
      }
      if (close !== -1) {
        flush();
        let code = src.slice(i + run, close).replace(/\n/g, ' ');
        if (code.length > 2 && code.startsWith(' ') && code.endsWith(' ')) code = code.slice(1, -1);
        out.push(<code key={k()}>{code}</code>);
        i = close + run;
        continue;
      }
      buf += fence;
      i += run;
      continue;
    }
    if (c === '*' || c === '_') {
      const delim = src[i + 1] === c ? c + c : c;
      const prev = src[i - 1];
      const next = src[i + delim.length];
      const canOpen =
        next !== undefined &&
        !/\s/.test(next) &&
        !(c === '_' && prev !== undefined && WORD.test(prev));
      const close = canOpen ? findClose(src, delim, i + delim.length) : -1;
      if (close !== -1) {
        flush();
        const inner = renderInline(src.slice(i + delim.length, close), k());
        out.push(
          delim.length === 2 ? <strong key={k()}>{inner}</strong> : <em key={k()}>{inner}</em>,
        );
        i = close + delim.length;
        continue;
      }
      buf += delim;
      i += delim.length;
      continue;
    }
    if (c === '[') {
      const m = LINK.exec(src.slice(i));
      if (m) {
        // Links are never made clickable: the text, then the address as plain text.
        flush();
        const text = m[1] ?? '';
        const url = m[2] ?? '';
        out.push(...renderInline(text, k()));
        if (url !== text) buf += ` (${url})`;
        i += m[0].length;
        continue;
      }
    }
    buf += c;
    i++;
  }
  flush();
  return out;
}

function renderBlocks(blocks: MarkdownBlock[], key: string, tight = false): ReactNode[] {
  return blocks.map((b, idx) => {
    const k = `${key}.${idx}`;
    switch (b.kind) {
      case 'p':
        // A tight list item's single paragraph renders inline, without a <p>.
        return tight && blocks.length === 1 ? (
          <span key={k}>{renderInline(b.text, k)}</span>
        ) : (
          <p key={k}>{renderInline(b.text, k)}</p>
        );
      case 'heading':
        return (
          <p key={k} className={styles.heading}>
            <strong>{renderInline(b.text, k)}</strong>
          </p>
        );
      case 'rule':
        return <hr key={k} />;
      case 'code':
        return (
          <pre key={k} className={styles.codeBlock} data-lang={b.lang || undefined}>
            <code>{b.text}</code>
          </pre>
        );
      case 'list': {
        const items = b.items.map((item, j) => (
          <li key={`${k}.${j}`}>{renderBlocks(item, `${k}.${j}`, true)}</li>
        ));
        return b.ordered ? (
          <ol key={k} start={b.start === 1 ? undefined : b.start}>
            {items}
          </ol>
        ) : (
          <ul key={k}>{items}</ul>
        );
      }
    }
  });
}

export interface MarkdownProps {
  /** Untrusted Markdown text (for example a model's reply). Never interpreted as HTML. */
  text: string;
  className?: string;
}

export function Markdown({ text, className }: MarkdownProps) {
  return (
    <div className={cx(styles.markdown, className)}>{renderBlocks(parseMarkdown(text), 'md')}</div>
  );
}
