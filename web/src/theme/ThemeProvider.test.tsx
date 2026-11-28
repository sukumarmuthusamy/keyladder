import { act, render, screen } from '@testing-library/react';
import { ThemeProvider, useTheme } from './ThemeProvider';

function Probe() {
  const { preference, resolved, setPreference } = useTheme();
  return (
    <div>
      <span>
        {preference}/{resolved}
      </span>
      <button type="button" onClick={() => setPreference('dark')}>
        dark
      </button>
      <button type="button" onClick={() => setPreference('system')}>
        system
      </button>
    </div>
  );
}

describe('ThemeProvider', () => {
  beforeEach(() => {
    localStorage.clear();
    document.documentElement.removeAttribute('data-theme');
  });

  it('persists only the theme key and sets data-theme', () => {
    render(
      <ThemeProvider>
        <Probe />
      </ThemeProvider>,
    );
    expect(screen.getByText('system/light')).toBeInTheDocument();
    act(() => screen.getByText('dark').click());
    expect(document.documentElement.dataset.theme).toBe('dark');
    expect(Object.keys(localStorage)).toEqual(['keyladder.theme']);
    act(() => screen.getByText('system').click());
    expect(document.documentElement.hasAttribute('data-theme')).toBe(false);
    expect(localStorage.length).toBe(0);
  });
});
