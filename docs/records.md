# Records and shared table access

Agencution owns ten tables: `execution`, `execution_event`, `submission`, `artifact`, `finding`, `evidence`, `finding_link`, `continuation`, `review` and `outbox`. The field names are the same in PostgreSQL, SQLite and files.

## Select a store

| Store | Value | Use it for |
|---|---|---|
| SQLite | `sqlite:work/agencution.db` | One host. This is the default choice. |
| Files | `filesystem:work/store` | Demonstration, reading and export. |
| PostgreSQL | `postgresql://...` | Many controllers, bulk work and shared access. |

SQLite and files permit one controller at a time. A second one stops with a clear message. Other programs can open the store for reading at the same time. They cannot protect one tenant from a person who can read the files. Use PostgreSQL when tenants must be separate.

The file store does not write a file for a new lease time. After a restart, the lease time is the one of the last state change.

`agencution setup` creates the tables. PostgreSQL needs it one time, with the login that owns the tables.

## Rules in the database

- Submitted content cannot change. A correction is a new finding with a `SUPERSEDES` link.
- A new finding is always `PROPOSED`.
- A status change needs a review of the exact finding digest.
- A link cannot go from one tenant to another.

## Read the tables from another module

In PostgreSQL, give the login one of these roles:

| Role | Permission |
|---|---|
| `agencution_reader` | Read all record tables. |
| `agencution_writer` | Add records and change box states. It cannot accept a finding. |
| `agencution_reviewer` | Add a review and change a finding status. |

Then add a row for the login and its tenant to `agencution.tenant_access`. Row security uses the login name. A client setting cannot change it.

    SELECT id, title FROM agencution.finding
    WHERE search @@ websearch_to_tsquery('english', 'refund');

A controller that also accepts findings needs the writer and reviewer roles.

In SQLite, attach the file with `mode=ro` as `agencution`. Then `SELECT id, title FROM agencution.finding` also works there.

Search uses words. Vector search is not included yet. A search for "duplicate trades" does not find "posted the same order two times".
