# Benchmark with public defects

`bench/bench.py` gives public defects to the delivery flow. Hidden tests then check each change that a person would review.

| Date | Dataset | Model | Solved | Wrong changes for review | Cost |
|---|---|---|---|---|---|
| 2026-12-26 | QuixBugs, 31 Python defects | DeepSeek Flash | 29 | 0 | 0.12 USD |

- One miss was a wrong check in the triage test. A second triage box now corrects such a test. The full run was not repeated after that change.
- One miss was a time limit of the benchmark on a busy computer. The agent did not start.
- QuixBugs has small, well-known programs. The model can know them. The result does not show the quality on large projects.
- The run with defects of SWE-bench Verified is not complete.
