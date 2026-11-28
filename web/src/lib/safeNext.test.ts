import { safeNext } from './safeNext';

describe('safeNext', () => {
  it.each([
    [null, '/'],
    ['', '/'],
    ['/providers', '/providers'],
    ['/traces?id=1#a', '/traces?id=1#a'],
    ['https://evil.example', '/'],
    ['//evil.example', '/'],
    ['/\\evil.example', '/'],
    ['javascript:alert(1)', '/'],
    ['/login', '/'],
    ['/setup?token=x', '/'],
    ['/a\nb', '/'],
  ])('%s → %s', (input, out) => {
    expect(safeNext(input)).toBe(out);
  });
});
