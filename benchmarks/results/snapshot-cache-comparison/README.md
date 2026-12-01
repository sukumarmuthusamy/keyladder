# Snapshot-cache before/after runs (2026-11-28)

Four runs of `python -m benchmarks.run --iterations 1000 --warmup 50` on the same machine, alternating
before, after, before, after.

- `before-*`: a `git archive` export of commit `c1ae9a2`, the last commit before the routing-snapshot
  cache. It ran outside a git checkout, so the files record no git sha.
- `after-*`: the working tree that was committed as `959c622`, the snapshot-cache commit. It is recorded
  as `f087fa716b01` with uncommitted changes.

`docs/benchmarks.md` summarises them. The recorded run for the current code is
`../2026-12-01-675d5d44.{json,md}`.
