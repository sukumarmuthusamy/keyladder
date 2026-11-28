import { screen } from '@testing-library/react';
import { useState } from 'react';
import { expectNoAxeViolations } from '@/test/axe';
import { renderUi } from '@/test/render';
import { Checkbox } from './Checkbox';
import { FormField } from './FormField';
import { Input } from './Input';
import { PasswordInput } from './PasswordInput';
import { Select } from './Select';
import { Switch } from './Switch';
import { Textarea } from './Textarea';

describe('FormField wiring', () => {
  it('links label, help and error to the control', async () => {
    const { container } = renderUi(
      <FormField label="Name" help="Shown in traces" error="Already taken" required>
        <Input />
      </FormField>,
    );
    const input = screen.getByRole('textbox', { name: /name/i });
    expect(input).toHaveAttribute('aria-invalid', 'true');
    expect(input).toBeRequired();
    expect(input).toHaveAccessibleDescription('Already taken Shown in traces');
    await expectNoAxeViolations(container);
  });

  it('wires Textarea and Select too', async () => {
    const { container } = renderUi(
      <>
        <FormField label="Note">
          <Textarea />
        </FormField>
        <FormField label="Provider" help="Pick one">
          <Select
            placeholder="Choose…"
            defaultValue=""
            options={[{ value: 'groq', label: 'Groq' }]}
          />
        </FormField>
      </>,
    );
    expect(screen.getByRole('textbox', { name: 'Note' })).toBeInTheDocument();
    expect(screen.getByRole('combobox', { name: 'Provider' })).toHaveAccessibleDescription(
      'Pick one',
    );
    await expectNoAxeViolations(container);
  });
});

describe('PasswordInput', () => {
  it('secret purpose disables autocomplete and asks managers to ignore it', () => {
    renderUi(
      <FormField label="API key">
        <PasswordInput />
      </FormField>,
    );
    const input = screen.getByLabelText('API key');
    expect(input).toHaveAttribute('type', 'password');
    expect(input).toHaveAttribute('autocomplete', 'off');
    expect(input).toHaveAttribute('data-1p-ignore', 'true');
    expect(input).toHaveAttribute('spellcheck', 'false');
    expect(input).toHaveValue('');
  });

  it('reveal toggle is a pressed-state button and re-masks when focus leaves', async () => {
    function Harness() {
      const [v, setV] = useState('');
      return (
        <>
          <FormField label="Password">
            <PasswordInput
              purpose="current-password"
              value={v}
              onChange={(e) => setV(e.target.value)}
            />
          </FormField>
          <button type="button">elsewhere</button>
        </>
      );
    }
    const { user, container } = renderUi(<Harness />);
    const input = screen.getByLabelText('Password');
    expect(input).toHaveAttribute('autocomplete', 'current-password');
    await user.type(input, 'hunter2hunter2');
    const toggle = screen.getByRole('button', { name: 'Show value' });
    await user.click(toggle);
    expect(input).toHaveAttribute('type', 'text');
    expect(screen.getByRole('button', { name: 'Hide value' })).toHaveAttribute(
      'aria-pressed',
      'true',
    );
    await user.click(screen.getByRole('button', { name: 'elsewhere' }));
    expect(input).toHaveAttribute('type', 'password');
    await expectNoAxeViolations(container);
  });
});

describe('Switch and Checkbox', () => {
  it('Switch toggles with keyboard and has a name and description', async () => {
    function Harness() {
      const [on, setOn] = useState(false);
      return (
        <Switch
          checked={on}
          onCheckedChange={setOn}
          label="Allow paid usage"
          description="Also per credential"
        />
      );
    }
    const { user, container } = renderUi(<Harness />);
    const sw = screen.getByRole('switch', { name: 'Allow paid usage' });
    expect(sw).toHaveAccessibleDescription('Also per credential');
    await user.tab();
    await user.keyboard(' ');
    expect(sw).toBeChecked();
    await expectNoAxeViolations(container);
  });

  it('Switch pending is disabled and busy', () => {
    renderUi(<Switch checked onCheckedChange={() => undefined} label="Saving" pending />);
    const sw = screen.getByRole('switch', { name: 'Saving' });
    expect(sw).toBeDisabled();
    expect(sw).toHaveAttribute('aria-busy', 'true');
  });

  it('Checkbox supports indeterminate and labels', async () => {
    const { user, container } = renderUi(
      <>
        <Checkbox label="Free only" description="Skip priced models" />
        <Checkbox label="Some" indeterminate />
      </>,
    );
    const cb = screen.getByRole('checkbox', { name: 'Free only' });
    await user.click(screen.getByText('Free only'));
    expect(cb).toBeChecked();
    expect(screen.getByRole<HTMLInputElement>('checkbox', { name: 'Some' }).indeterminate).toBe(
      true,
    );
    await expectNoAxeViolations(container);
  });
});
