# Tests for boxes, stores and cases

Run `python -m pytest`. The tests need Docker, `python:3.13.7-slim-bookworm` and `postgres:17-alpine`. The lake tests need `docker build -t agencution-lake:test docker/lake`. Set `AGENCUTION_REQUIRE_POSTGRES=1` to fail when PostgreSQL is absent.

Each test function has a sample walkthrough comment in its source.

| File | Classes | Goal |
|---|---|---|
| `tests/records/test_schema.py` | TestSchema, TestRules, TestSharedAccessPostgres, TestSharedAccessSqlite, TestDeletedForm, TestEraserPostgres | Equal schemas, fixed content, roles and tenants |
| `tests/stores/test_stores.py` | TestStoreContract, TestFilesystem, TestStopDuringCommit, TestSqlite, TestPostgres, TestStoreCopy, TestReadOnly | Equal results, whole commits and safe copies |
| `tests/boxes/test_boxes.py` | TestLifecycle, TestSubmit, TestIsolation, TestApproval, TestContinuation, TestExtend | One box from request to destruction |
| `tests/boxes/test_hostile.py` | TestHostileOutput, TestInputMode | Damaged output and private input files |
| `tests/boxes/test_recovery.py` | TestCleanup, TestRequestAtOnce, TestContainerRuntime, TestOldFolders, TestFailedStart, TestFreeSlot | Safe cleanup, kept output, and one box for one request key |
| `tests/boxes/test_delete.py` | TestDelete, TestSameFileAtOnce, TestRewrittenFiles | Deleted texts and files, kept digests, and a stop during the deletion |
| `tests/boxes/test_many.py` | TestMany | 200 requests at the same time and a limit of 8 boxes |
| `tests/boxes/test_values.py` | TestValues | Limits, secret forms and manifest numbers |
| `tests/boxes/test_egress.py` | TestEgress | Only listed hosts |
| `tests/boxes/test_soak.py` | TestSoak | Two runs of 50 boxes, each with 3 killed controllers |
| `tests/dashboard/test_dashboard.py` | TestDashboard | Roles, audit, restricted findings, sign-out and web attacks |
| `tests/cases/test_change.py` | TestProtectedPaths, TestBranch | Protected files, file modes and commits of a person |
| `tests/cases/test_names.py` | TestNames | Other names of protected files, wrong settings and hidden changes |
| `tests/cases/` | TestCareer, TestBulk, TestLake, TestDelivery, TestConnectors | The four user cases, and the Jira and GitHub connectors against a local server |
| `tests/gateway/test_gateway.py` | TestGateway, TestGatewayBox | Exact cost, three limits, lost replies, refused requests, and the key outside the box |
| `tests/cases/test_coder.py` | TestCoder, TestDeliveries, TestGitHubTickets, TestSettings | The agent with a model server that follows a script, automatic deliveries, and clear errors |
| `tests/app/test_app.py` | TestCommandLine, TestMcp | Commands and agent tools |
