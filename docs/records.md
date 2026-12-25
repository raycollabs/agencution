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

`agencution setup` creates the tables. PostgreSQL needs it one time, with the login that owns the tables. Use it again after an update of Agencution.

## Rules in the database

- Submitted content cannot change. A correction is a new finding with a `SUPERSEDES` link.
- A new finding is always `PROPOSED`.
- A status change needs a review of the exact finding digest.
- A link cannot go from one tenant to another.
- The only permitted change of submitted content is a deletion.

## Delete the data of a box

A person with the role `operator` can delete an ended box in the dashboard. If the box has a restricted finding, the person also needs the role `restricted`. You cannot undo a deletion.

| Deleted | Kept |
|---|---|
| The goal, and the titles, statements, data, tags and confidence of the findings | IDs, kinds, times, states and digests |
| Sources, links to external items, file names, and the stored plan | File sizes and media types |
| The log end of a failed box and the reason of a HOLD | Events, with the person and the reason of each action |
| Each file that no other box uses | Reviews, with their reasons |

- The outbox gets one `finding.deleted` item for each finding. Other modules must then delete their copies.
- If a file is in use, the dashboard shows this. The controller tries again.
- A delivery ticket with a deleted box returns `DELETED` and does not continue.
- SQLite clears the old bytes. The file store writes its files again. PostgreSQL removes old row versions at the next `VACUUM`.
- Agencution does not delete backups, copies made with `agencution copy`, Git commits, or texts that another box repeats.
- A digest stays. A person who can guess a short text can compare its digest.
- Do not write private data in the reason of an action, because reasons stay.

## Read the tables from another module

In PostgreSQL, give the login one of these roles:

| Role | Permission |
|---|---|
| `agencution_reader` | Read all record tables. |
| `agencution_writer` | Add records and change box states. It cannot accept a finding. |
| `agencution_reviewer` | Add a review and change a finding status. |
| `agencution_eraser` | Delete the texts of an ended box. |

Then add a row for the login and its tenant to `agencution.tenant_access`. Row security uses the login name. A client setting cannot change it.

    SELECT id, title FROM agencution.finding
    WHERE search @@ websearch_to_tsquery('english', 'refund');

A controller that also accepts findings needs the writer and reviewer roles. To delete, it also needs the eraser role.

In SQLite, attach the file with `mode=ro` as `agencution`. Then `SELECT id, title FROM agencution.finding` also works there.

Search uses words. Vector search is not included yet. A search for "duplicate trades" does not find "posted the same order two times".
