# Automatic delivery with a model

`agencution serve` reads the open GitHub issues with one label. For each issue it runs these steps:

1. A triage box writes one new test that fails because of the defect.
2. A fix box corrects the code. It can use up to 3 boxes. If the new test has a wrong check, a second triage box replaces the test one time.
3. A test box runs all tests on the exact commit. It has no model and no network.
4. Agencution opens a pull request. The check `agencution` shows the result of the tests.
5. A person reads the change and merges the pull request when the check is green.
6. A test box runs all tests on the merged commit. Agencution then closes the issue.

## The check on the pull request

- Green: all tests pass on the change together with the present `main`.
- Yellow: `main` changed, or a test box must run.
- Red: the tests fail, the change has a conflict with `main`, or a person refused the result.

Agencution looks at `main` each 30 seconds. If `main` changed, it sets each green check to yellow, also while other boxes run. A green check can thus be 30 seconds old, or older if Agencution does not run. The text of the check has the commit of `main` that it tested.

GitHub does not stop a merge without a green check. To make GitHub stop it, add a branch rule for `main`. Require the check `agencution`. If you also require that the branch has the newest `main`, use the button "Update branch" after each change of `main`. Agencution accepts that merge commit, if it has no other change. A private repository can need a paid plan for this.

## Merge

There are two ways:

- **On GitHub:** use the merge button. Agencution finds a merge commit, a squash or a rebase. The end state is `MERGED_ON_GITHUB`.
- **In the dashboard:** accept the finding "Tests passed" of the last test box. Agencution tests the merged commit, merges it and closes the issue. The end state is `MERGED`.

After a merge on GitHub, Agencution tests the merged commit. If the tests pass, it closes the issue. If they fail, the state is `MERGE_TEST_FAILED`, the issue stays open, and `main` already has the fault. Agencution tests again when `main` changes.

If a person adds a commit to the branch, the state is `BRANCH_CHANGED`. If a person closes the pull request, the state is `CLOSED`. Agencution then merges nothing.

## A new round

A ticket with the state `FAILED`, `FIX_LIMIT`, `NOT_REPRODUCED`, `REFUSED`, `STOPPED`, `REOPENED` or `CLOSED` does no more work. To start again, open the page `Deliveries`, write a reason and press `Again`. The new round reads the present issue text and the present `main`. It uses a new branch, for example `agencution/gh-7-2`.

If the model server or Docker is not available, or the budget of 24 hours is used, the ticket waits. Agencution tries again after 30 seconds, then after longer times, up to one hour. This does not use one of the 3 fixes.

## Set up

Log in to Git for the repository first. Then set two variables in the terminal that runs Agencution:

- `MODEL_KEY`: the key of the model server.
- `GITHUB_TOKEN`: a token for issues, pull requests and commit statuses of this one repository.

Write `agencution.toml`:

    tenant = "me"
    store = "sqlite:work/agencution.db"

    [policy]
    auto_run = ["delivery.triage", "delivery.fix", "delivery.test"]

    [model]
    url = "https://api.deepseek.com"
    name = "deepseek-flash"
    key_env = "MODEL_KEY"
    input_usd = 0.30
    cached_usd = 0.006
    output_usd = 1.20
    ticket_usd = 0.50
    day_usd = 1.00
    options = { thinking = { type = "disabled" } }

    [delivery]
    github = "owner/repository"
    image = "python:3.13.7-slim-bookworm"
    test_command = "python -m unittest discover -s tests -t ."
    triage_usd = 0.10
    fix_usd = 0.20

The prices are in USD for 1 million tokens. Use the highest price of your provider. Then run:

    agencution user priya
    agencution serve

Add the label `agencution` to an issue. The page `Deliveries` shows its state, cost and pull request.

If a kind is not in `auto_run`, each box of that kind waits for an approval in the dashboard.

## The model gateway

- The controller holds the model key. A box gets a token that works only for that box and only while it runs.
- The box can reach the gateway only. The gateway sets the model name.
- The gateway refuses images, streams and tools of the model server, because they can send data out or cost more.
- Before each call, the gateway stores the largest possible cost. It refuses the call if the box, the ticket or the last 24 hours go above their limit.
- After the reply, the real cost replaces that value. If the reply is lost, the larger value stays.
- Each call adds one `MODEL_CALL` event with token counts, cost and two digests.

Any box template can use the gateway. Set `model_usd` in the template. The box then gets `OPENAI_BASE_URL`, `OPENAI_API_KEY` and `OPENAI_MODEL`. The path is `/v1/chat/completions`.

## Safety

- Each person who can add the label can start boxes and use the budget. Give that right to persons that you trust.
- The text of an issue and the files go to the model server. Do not use the label for secret data.
- Agencution removes text that a person cannot see from the issue: HTML comments and characters with no width.
- The flow puts the test of the triage box into each commit. A fix box cannot remove it or change it.
- A fix box cannot change CI files or test settings, for example `.github`, `conftest.py`, `pytest.ini` and `pyproject.toml`. To use another list, set `protected`.
- A change can have 2000 lines. To use another limit, set `max_lines`.
- The pull request lists each changed file. A warning at the start names each old test that changed.
- The code under test controls the test result. Bad code can thus make a test pass. Read the change before you merge it.
- `auto_accept` cannot have `METRIC` together with `[delivery]`, because that accepts a merge without a person.
- If you refuse the finding, the delivery ends with `REFUSED`.

## Limits

- The image must have Python 3.11 or later, a shell, and all packages of the project. The boxes cannot install packages.
- The copy of the repository must be smaller than 64 MB.
- All tests must pass before the start. If they fail, the state is `FAILED`. Repair `main`, then press `Again`.
- The repository cannot have a symbolic link or a submodule.
- One controller moves one ticket at a time.
- On Linux, the gateway listens on the address of the Docker bridge. A firewall must permit it. Set `bind` and `address` in `[model]` to use another address.
