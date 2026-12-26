# Benchmark with public defects

`bench/bench.py` gives public defects to the delivery flow. Hidden tests then check each change that a person would review. The model is DeepSeek Flash. The date is 2026-12-26.

| Dataset | Defects | Solved | Wrong changes for review | No change | Cost |
|---|---|---|---|---|---|
| QuixBugs (small Python programs) | 31 | 29 | 0 | 2 | 0.12 USD |
| SWE-bench Verified, `sympy` 1.11 and 1.12 | 11 | 6 | 0 | 5 | 0.26 USD |

## What the misses show

- QuixBugs: one triage test had a wrong check. A second triage box now replaces such a test. One defect did not start, because the benchmark reached its time limit.
- `sympy`: in 4 defects the triage box gave no test. It had to send the same test again to confirm it. The step `accept_test` now does this.
- `sympy`: in 1 defect an old test failed before the change. Agencution stops then, because it needs green tests at the start.

After the correction, the 4 defects ran again. This is a second try and does not change the table:

- 1 was solved.
- 1 change was wrong. It corrected `<` and `>`, but not `==`. Its check was green. A person must thus read each change.
- 2 did not end, because the budget of 24 hours was used.

## Limits

- The datasets are public. The model can know the corrections. The results do not show the quality on private code.
- The `sympy` set has 11 defects of one project. This is too small for a general statement.
- The hidden tests of the first `sympy` run ran after the run, because the benchmark had a fault in that step. The changes were the same.
- The full sets did not run again with the last code.
