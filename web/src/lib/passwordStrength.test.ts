import { checkPassword } from './passwordStrength';

describe('checkPassword', () => {
  it('rates by length, variety and username reuse', () => {
    expect(checkPassword('short', 'owner').strength).toBe('too-short');
    expect(checkPassword('owner-is-my-password', 'owner').strength).toBe('weak');
    expect(checkPassword('abcdefghijkl', 'owner').strength).toBe('fair');
    expect(checkPassword('Ladder-rungs-9-copper', 'owner').strength).toBe('strong');
  });
});
