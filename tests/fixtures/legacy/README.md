# Frozen pre-P0.3 sources

These are verbatim copies of two modules as they stood at **`1cfa733^`** — the
commit before `1cfa733` ("Delete rubric criteria no collector measures instead
of faking True") changed what an absent evidence key means.

| File | Pinned from | Lines |
| --- | --- | --- |
| `evidence_normalizer.py` | `collectors/openshift/evidence_normalizer.py` | 412 |
| `rubric_evaluator.py` | `engine/rubric_evaluator.py` | 262 |

## Why copies instead of `git show main:…`

`tests/test_absence_parity.py` is a differential test: it asserts that P0.3
changed *nothing* for evidence whose criterion keys are all present. It needs a
fixed "before" implementation to compare the working tree against.

It used to read that baseline from `git show main:<path>`. That was wrong in
two directions at once:

- Once the change merged, `main` *was* the new code, so the comparison was a
  tautology. The one deliberate difference the test pins — the old normalizer
  synthesizing `clone_duration_acceptable` and `inference_latency_acceptable`
  as `True` for criteria no collector observes — then raised `KeyError`,
  because the "old" side no longer emitted those keys.
- In any checkout without a local `main` ref (CI pull-request checkouts, shallow
  clones), the loader called `pytest.skip(...)`. The file went green by not
  running, which is how it passed on pull requests while `main` was red.

A baseline on disk cannot drift and cannot silently disappear.

## Do not edit these files

They are fixtures, not code. Nothing imports them in production; the test
executes them in a namespaced module (`_legacy_evidence_normalizer`,
`_legacy_rubric_evaluator`) because they shadow live modules by name.

- Do not "fix" them to match `main`. Tracking live code destroys the comparison.
- Do not reformat, rename, or lint-away anything in them. `tests/`-wide tooling
  must leave this directory byte-identical; only `ruff`'s correctness rules run,
  and they pass as pinned.
- If a future change moves the deliberate-difference baseline again, pin a new
  snapshot and update `tests/test_absence_parity.py` *deliberately* — in the
  same commit, with the reason in the message — rather than widening the
  exclusion in the test.
