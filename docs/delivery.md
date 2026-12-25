# Automatic delivery with a model

`agencution serve` reads the open GitHub issues with one label. For each issue it runs these steps:

1. A triage box writes one new test that fails because of the defect.
2. A fix box corrects the code. It can use up to 3 boxes.
3. A test box runs all tests on the exact commit. It has no model and no network.
4. Agencution opens a pull request and waits.
5. A person accepts the finding of the test box in the dashboard.
6. A test box runs all tests on the merged commit. Agencution then merges it and closes the issue.

Merge in the dashboard, not on GitHub. The dashboard tests the merged commit before it goes to `main`.

If a person merges the pull request on GitHub, Agencution finds that commit and tests it after the merge. This works for a merge commit, a squash and a rebase. If the tests pass, it closes the issue and the state is `MERGED_ON_GITHUB`. If they fail, the state is `MERGE_TEST_FAILED`, the issue stays open, and `main` already has the fault. If a person adds a commit to the branch, the state is `BRANCH_CHANGED`.

## Set up

Log in to Git for the repository first. Then set two variables in the terminal that runs Agencution:

- `MODEL_KEY`: the key of the model server.
- `GITHUB_TOKEN`: a token for issues and pull requests of this one repository.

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
- The flow puts the test of the triage box into each commit. A fix box cannot remove it or change it.
- The pull request lists each changed file. Look for changes to old tests before you accept.
- `auto_accept` cannot have `METRIC` together with `[delivery]`, because that accepts a merge without a person.
- If you refuse the finding, the delivery ends with `REFUSED`.

## Limits

- The image must have Python 3.11 or later, a shell, and all packages of the project. The boxes cannot install packages.
- The copy of the repository must be smaller than 64 MB.
- All tests must pass before the start. If they fail, the triage box ends with an error.
- One controller moves one ticket at a time.
- On Linux, the gateway listens on the address of the Docker bridge. A firewall must permit it. Set `bind` and `address` in `[model]` to use another address.
- The states `FAILED`, `FIX_LIMIT`, `NOT_REPRODUCED` and `REFUSED` are final until the next start of `agencution serve`. The next start does not repeat boxes that ended.
