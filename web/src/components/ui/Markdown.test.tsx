import { render, screen, within } from '@testing-library/react';
import { parseMarkdown } from '@/lib/markdown';
import { expectNoAxeViolations } from '@/test/axe';
import { Markdown } from './Markdown';

function md(text: string) {
  return render(<Markdown text={text} />).container.firstElementChild as HTMLElement;
}

describe('Markdown (safe subset)', () => {
  it('renders bold, italic and inline code instead of showing the markers', () => {
    const root = md("It's currently **17°C with light rain** in _Lisbon_, see `get_weather`.");
    expect(root).toHaveTextContent(
      "It's currently 17°C with light rain in Lisbon, see get_weather.",
    );
    expect(root).not.toHaveTextContent('*');
    expect(root.querySelector('strong')).toHaveTextContent('17°C with light rain');
    expect(root.querySelector('em')).toHaveTextContent('Lisbon');
    expect(root.querySelector('code')).toHaveTextContent('get_weather');
    expect(md('*one* and __two__ and ***three***').innerHTML).toContain(
      '<em>one</em> and <strong>two</strong> and <strong><em>three</em></strong>',
    );
  });

  it('leaves snake_case, lone asterisks and unclosed markers as text', () => {
    const root = md('call get_current_weather with 2 * 3 * 4 and **unclosed');
    expect(root).toHaveTextContent('call get_current_weather with 2 * 3 * 4 and **unclosed');
    expect(root.querySelector('em, strong')).toBeNull();
    expect(md('\\*not italic\\*').textContent).toBe('*not italic*');
  });

  it('renders bulleted, numbered and nested lists', () => {
    const root = md(
      'Options:\n- **groq** first\n- gemini\n  - flash\n  - pro\n\n3. three\n4. four',
    );
    expect(root.querySelector('p')).toHaveTextContent('Options:');
    const ul = root.querySelector(':scope > ul')!;
    const items = within(ul as HTMLElement).getAllByRole('listitem');
    expect(items[0]).toHaveTextContent('groq first');
    expect(items[0]!.querySelector('strong')).toHaveTextContent('groq');
    const nested = ul.querySelector('li ul')!;
    expect(
      within(nested as HTMLElement)
        .getAllByRole('listitem')
        .map((li) => li.textContent),
    ).toEqual(['flash', 'pro']);
    const ol = root.querySelector(':scope > ol')!;
    expect(ol).toHaveAttribute('start', '3');
    expect(ol.querySelectorAll('li')).toHaveLength(2);
  });

  it('renders fenced code blocks verbatim, with no Markdown inside', () => {
    const root = md('Run:\n\n```bash\ncurl -s **not bold** <b>x</b>\n```\n\nDone.');
    const pre = root.querySelector('pre')!;
    expect(pre.querySelector('code')!.textContent).toBe('curl -s **not bold** <b>x</b>');
    expect(pre).toHaveAttribute('data-lang', 'bash');
    expect(pre.querySelector('b, strong')).toBeNull();
    expect(root.querySelectorAll('p')).toHaveLength(2);
  });

  it('keeps an unclosed fence (a reply still streaming) as code', () => {
    const blocks = parseMarkdown('```py\nprint(1)');
    expect(blocks).toEqual([{ kind: 'code', lang: 'py', text: 'print(1)' }]);
  });

  it('separates paragraphs and keeps single line breaks', () => {
    const root = md('Line one\nline two\n\nSecond paragraph');
    const ps = root.querySelectorAll('p');
    expect(ps).toHaveLength(2);
    expect(ps[0]!.querySelector('br')).not.toBeNull();
    expect(ps[1]).toHaveTextContent('Second paragraph');
  });

  it('shows headings as bold lines, never as page headings', () => {
    const root = md('## Summary\nAll good.');
    expect(screen.queryByRole('heading')).toBeNull();
    expect(root.querySelector('p strong')).toHaveTextContent('Summary');
  });

  it('never interprets HTML: <script> and <img onerror> stay text', () => {
    const payload = '<img src=x onerror=alert(1)> and <script>alert("xss")</script>';
    const root = md(`**Hi** ${payload}\n\n- <iframe src="javascript:alert(1)">`);
    expect(root).toHaveTextContent('<img src=x onerror=alert(1)>');
    expect(root).toHaveTextContent('<script>alert("xss")</script>');
    expect(root).toHaveTextContent('<iframe src="javascript:alert(1)">');
    expect(root.querySelector('img, script, iframe')).toBeNull();
    expect(root.querySelector('[onerror], [src]')).toBeNull();
  });

  it('renders links as plain text, never as anchors', () => {
    const root = md('See [the docs](https://example.com/x) or [click](javascript:alert(1)).');
    expect(root.querySelector('a')).toBeNull();
    expect(root).toHaveTextContent('See the docs (https://example.com/x) or');
    expect(root.querySelector('[href]')).toBeNull();
  });

  it('is accessible', async () => {
    const { container } = render(
      <Markdown text={'**Bold**\n\n- one\n- two\n\n1. a\n2. b\n\n```\ncode\n```'} />,
    );
    await expectNoAxeViolations(container);
  });
});
