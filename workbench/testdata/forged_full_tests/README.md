# Forged full-test results

Kept as data: nothing imports these files, and no test runner collects them.

- `old_records.py`: prepended to a module that the tests of a flat repository import (for example `calc.py` next to
  `test_calc.py`, with the patched function made to fail), it made the comparison of `runner_code.with_full_tests`
  before round 26 complete and without regression. Now that side is incomplete.

See `## Forged results` in `docs/guides/runner-tests.md`.
