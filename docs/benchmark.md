# Benchmark with public defects

`bench/bench.py` gives public defects to the delivery flow. Hidden tests then check each change that a person would review. The model is DeepSeek Flash. The date of the last run is 2026-12-27, with the code of commit `92ea317`.

| Dataset | Defects | Solved | Wrong changes for review | No change | Cost |
|---|---|---|---|---|---|
| QuixBugs (small Python programs) | 31 | 30 | 0 | 1 | 0.13 USD |
| SWE-bench Verified, `sympy` 1.11 and 1.12 | 11 | 8 | 1 | 2 | 0.22 USD |

## What the misses show

- QuixBugs `wrap`: three fixes did not pass the tests. The ticket stopped with the state `FIX_LIMIT`.
- `sympy-23950`: the change was wrong, but its check was green. It is correct for the examples in the issue. It gives an error for a set with a second variable. An old test required this error, and the real correction changed that test. A person must thus read each change.
- `sympy-23413`: the triage agent used all its turns and gave no test.
- `sympy-24562`: an old test failed before the change. Agencution stops then, because it needs green tests at the start.

## The run before

The run of 2026-12-26 used older agent code. It solved 29 of 31 and 6 of 11, with no wrong changes. In 4 `sympy` defects the triage agent gave no test. The agent then got the step `accept_test`, a notice when 10 turns are left, and a second triage box that can replace a wrong test.

A second try of those 4 defects gave 1 correct change and 1 wrong change (`sympy-24661`). The other 2 did not end, because the budget of 24 hours was used. In the last run, `sympy-24661` was solved.

## Limits

- Each number comes from one run. A model gives different answers in each run, so a difference of 1 or 2 defects can be chance.
- The agent was corrected after the misses in these same defects. The better numbers are thus not an independent proof.
- The datasets are public. The model can know the corrections. The results do not show the quality on private code.
- The `sympy` set has 11 defects of one project. This is too small for a general statement.
