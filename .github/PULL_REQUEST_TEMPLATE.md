## What does this change?

<!-- A short description, in plain words. Link the issue it fixes, if there is one (e.g. "Fixes #12"). -->

## How was it tested?

<!-- The tests you added or ran, and anything you checked by hand. -->

## Checklist

- [ ] Tests pass locally (`uv run pytest -q`, and `cd web && npm run lint && npm test` if the dashboard changed).
- [ ] No real provider keys, virtual keys or other secrets anywhere in the change, including tests and fixtures.
- [ ] No paid API calls in tests.
- [ ] Anything security-related comes with a test that fails without the change.
- [ ] Docs and `CHANGELOG.md` are updated if behaviour changed.
