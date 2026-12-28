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

## A Deep Agent on the same defects

`bench/deep.py` gives the same 11 `sympy` defects to a Deep Agent (version 0.7.58) in a [session box](sessions.md). The model, the test command and the hidden tests are the same. The date is 2026-12-28.

| Agent | Solved | Wrong changes for review | No change | Cost |
|---|---|---|---|---|
| Delivery flow of Agencution | 8 of 11 | 1 | 2 | 0.22 USD |
| Deep Agent, first pass with 0.12 USD for each defect | 8 of 11 | 0 | 3 | 0.36 USD |
| Deep Agent, the 3 misses again with 0.30 USD | 10 of 11 | 0 | 1 | 0.44 USD |

- The first limit was too small. The three misses all stopped at it, so they had a second try. The delivery flow had no second try. The number 10 is thus not a fair direct comparison.
- The Deep Agent could make 200 model calls for each defect. The delivery flow permits 60 turns for each box.
- The Deep Agent solved `sympy-23950` and `sympy-23413`, which the delivery flow did not solve. `sympy-23413` needed 190 calls and 0.15 USD.
- `sympy-24562` has an old test that fails before the change. The Deep Agent used all its calls there.
- The Deep Agent can change old tests. The delivery flow protects them or tells the person. A project that uses the adapter must make its own check.
- The last row counts the last try of each defect. All tries together used 0.62 USD.

## Limits

- Each number comes from one run. A model gives different answers in each run, so a difference of 1 or 2 defects can be chance.
- The agent was corrected after the misses in these same defects. The better numbers are thus not an independent proof.
- The datasets are public. The model can know the corrections. The results do not show the quality on private code.
- The `sympy` set has 11 defects of one project. This is too small for a general statement.
