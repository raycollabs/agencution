# Security

## Report a fault

Do not write a security fault in a public issue. Open the **Security** tab of this repository and select **Report a vulnerability**. Only the maintainers can read that report.

Give the version, the steps, and the result that you see. Do not send real private data or real passwords.

## Supported versions

Agencution is alpha software. Only the newest commit on `main` gets corrections.

## What is a security fault

- Code in a box writes to the host, reads another box, or gets a connection that is not listed.
- A person or an agent approves, accepts or deletes without the correct role.
- A user reads the data of another tenant, or a restricted finding without the role `restricted`.
- Submitted content changes in a way that the rules do not permit.
- A deleted text or file is still in the present store or artifact folder.

## Known limits

Docker shares the host kernel. Read [Box safety and its limits](docs/sandbox.md) before you run code that you do not trust.
