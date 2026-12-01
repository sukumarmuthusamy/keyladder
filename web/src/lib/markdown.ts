/**
 * Block parser for the small, safe Markdown subset the dashboard renders (see components/ui/Markdown.tsx):
 * paragraphs, fenced code blocks, bulleted/numbered lists (nested by indentation), ATX headings and
 * horizontal rules. It only splits text into blocks; it never produces HTML.
 */

export type MarkdownBlock =
  | { kind: 'p'; text: string }
  | { kind: 'heading'; text: string }
  | { kind: 'code'; lang: string; text: string }
  | { kind: 'rule' }
  | { kind: 'list'; ordered: boolean; start: number; items: MarkdownBlock[][] };

const FENCE = /^ {0,3}(`{3,}|~{3,})\s*([^`\s]*)[^`]*$/;
const HEADING = /^ {0,3}#{1,6}[ \t]+(.*?)(?:[ \t]+#+)?[ \t]*$/;
const ITEM = /^( *)([-*+]|\d{1,9}[.)])[ \t]+(.*)$/;
const BLANK = /^\s*$/;
const RULE = /^ {0,3}([-*_])(?:[ \t]*\1){2,}[ \t]*$/;

/** Capture group `n` of a match ('' when it did not take part). */
function group(m: RegExpExecArray, n: number): string {
  return m[n] ?? '';
}

function leadingSpaces(line: string): number {
  return line.length - line.replace(/^ +/, '').length;
}

/** A list marker that may start a list here. Inside a paragraph only "-", "*", "+" or "1." may. */
function listMarker(line: string, interrupting: boolean): RegExpExecArray | null {
  const m = ITEM.exec(line);
  if (!m) return null;
  if (interrupting && /^\d/.test(group(m, 2)) && parseInt(group(m, 2), 10) !== 1) return null;
  return m;
}

function parseBlocks(lines: string[]): MarkdownBlock[] {
  const blocks: MarkdownBlock[] = [];
  let i = 0;
  while (i < lines.length) {
    const line = lines[i] ?? '';
    if (BLANK.test(line)) {
      i++;
      continue;
    }

    const fence = FENCE.exec(line);
    if (fence) {
      const marker = group(fence, 1);
      const body: string[] = [];
      i++;
      // An unclosed fence (a reply still streaming) runs to the end.
      while (i < lines.length) {
        const raw = lines[i] ?? '';
        const close = raw.trim();
        if (close.startsWith(marker) && close[0] === marker[0] && /^(`+|~+)$/.test(close)) {
          i++;
          break;
        }
        body.push(raw);
        i++;
      }
      blocks.push({ kind: 'code', lang: group(fence, 2), text: body.join('\n') });
      continue;
    }

    if (RULE.test(line)) {
      blocks.push({ kind: 'rule' });
      i++;
      continue;
    }

    const heading = HEADING.exec(line);
    if (heading) {
      blocks.push({ kind: 'heading', text: group(heading, 1) });
      i++;
      continue;
    }

    const first = listMarker(line, false);
    if (first) {
      const indent = group(first, 1).length;
      const ordered = /^\d/.test(group(first, 2));
      const items: string[][] = [];
      let current: string[] = [];
      let content = indent + group(first, 2).length + 1;
      let blankBefore = false;
      while (i < lines.length) {
        const l = lines[i] ?? '';
        const m = RULE.test(l) ? null : ITEM.exec(l);
        if (m && group(m, 1).length === indent) {
          if (/^\d/.test(group(m, 2)) !== ordered) break; // a different kind of list starts here
          if (current.length) items.push(current);
          current = [group(m, 3)];
          content = indent + group(m, 2).length + 1;
          blankBefore = false;
          i++;
          continue;
        }
        if (BLANK.test(l)) {
          blankBefore = true;
          current.push('');
          i++;
          continue;
        }
        const spaces = leadingSpaces(l);
        if (spaces > indent) {
          // continuation or nested block: strip the item's content indent
          current.push(l.slice(Math.min(spaces, content)));
          blankBefore = false;
          i++;
          continue;
        }
        if (!blankBefore && !FENCE.test(l) && !HEADING.test(l) && !RULE.test(l) && !ITEM.test(l)) {
          current.push(l); // lazy continuation of the item's paragraph
          i++;
          continue;
        }
        break;
      }
      if (current.length) items.push(current);
      blocks.push({
        kind: 'list',
        ordered,
        start: ordered ? parseInt(group(first, 2), 10) : 1,
        items: items.map((item) => parseBlocks(trimBlankEnd(item))),
      });
      continue;
    }

    const para: string[] = [line.trim()];
    i++;
    while (i < lines.length) {
      const l = lines[i] ?? '';
      if (BLANK.test(l) || FENCE.test(l) || HEADING.test(l) || RULE.test(l) || listMarker(l, true))
        break;
      para.push(l.trim());
      i++;
    }
    blocks.push({ kind: 'p', text: para.join('\n') });
  }
  return blocks;
}

function trimBlankEnd(lines: string[]): string[] {
  let end = lines.length;
  while (end > 0 && BLANK.test(lines[end - 1] ?? '')) end--;
  return lines.slice(0, end);
}

/** Parse untrusted Markdown text into blocks. */
export function parseMarkdown(text: string): MarkdownBlock[] {
  return parseBlocks(text.replace(/\r\n?/g, '\n').replace(/\t/g, '    ').split('\n'));
}
