# Vault-Flow

Vault-Flow gives vault-operated agents a narrow way to do routine ITFlow ticket work. It reads tickets, creates and updates them, and adds internal ticket notes. The agent can use a selected Markdown note for context, while ITFlow remains the ticket system of record.

The tool is ticketing-only. It does not call billing, client, or ITFlow credential endpoints, log work time, send client-facing replies, or offer a generic API passthrough. Its API client allows only the ticket and internal-note endpoints it needs.

## Requirements

- Python 3.11 or newer; no third-party runtime packages.
- An ITFlow instance with the [v1 ticket API](https://docs.itflow.org/api/tickets) and an API key whose agent has the required Support permissions and client access.

## Setup

1. Clone this repository.
2. In ITFlow, create a dedicated non-admin agent and role for this key. Set **Support = Modify**; set **Credentials, Sales, Financial, Purchasing, Reports, and AI = None**. Set **Clients = None** because Vault-Flow uses local client IDs. Restrict the agent's **Client access** to only the clients it should service. Then create a short-lived key for that agent in **Admin > Users > API Keys**. See ITFlow's [roles](https://docs.itflow.org/admin/roles), [key permissions](https://docs.itflow.org/api/permissions), and [API key instructions](https://docs.itflow.org/admin/api-keys). You do **not** need the separate credential-decryption password.
3. Run `cp config.example.toml config.toml` in the repo. Set `base_url` to your ITFlow instance and paste the key into `api_key`.
4. Optionally add client-name-to-ID aliases under `[clients]` in `config.toml`; otherwise use `--client-id`. Find the IDs in ITFlow's client pages. Run `chmod 600 config.toml`. The filled-in `config.toml` is ignored by Git and stays in your local working folder.

### What the boundary guarantees

ITFlow enforces the key's agent role and client access on the server. With the role above, a bypassed CLI still cannot call the Credentials, Sales, or Financial APIs with this key. Vault-Flow itself also rejects every endpoint outside tickets and internal ticket notes and omits unrelated fields from its JSON output. The key should have an expiry date and be revoked when retired.

**The direct CLI is not a strict ticket-only security boundary.** ITFlow's Support permission also covers assets, documents, licenses, and other support records. ITFlow does not offer a separate ticket-only API-key scope. An agent or other process that can read `config.toml` can reuse the key to call those other Support endpoints directly; `chmod 600` keeps out other OS users, not processes running as the same user. For stronger isolation, run the included ticket broker under a separate OS account that alone can read the key, and grant the vault agent access only to its Unix socket. The broker enforces endpoint, field, and output allowlists and accepts no URL, path, or config input from the agent. It must be installed under a protected account as described below; simply running it as the agent's user adds no security.

Ticket text and internal notes can themselves contain secrets typed by humans. Neither ITFlow roles nor an endpoint allowlist can guarantee that those ticket fields are free of sensitive information. Review ticket content before sending it to any agent.

You can run `./vault-flow` from any directory or install the command with `python3 -m pip install -e .`. Use `./vault-flow --config /path/to/config.toml ...` if your local config is elsewhere. Never add the real config to Git with `git add -f`; only `config.example.toml` belongs in the public repository.

## Agent workflow

Every command returns JSON. Read commands run immediately. Write commands **preview by default** and perform the write only with `--apply`. An agent should inspect the preview, then run the same command with `--apply` when that write is authorized. Vault-Flow returns a ticket reference or record ID; it does not edit vault notes itself.

```bash
./vault-flow clients find "Example Co"
./vault-flow tickets list --client "Example Co"
./vault-flow tickets show 42

# Exact-subject active ticket matches are blocked to avoid duplicate creation.
./vault-flow tickets create --client "Example Co" --subject "Printer offline" --details-file issue.txt
./vault-flow tickets create --client "Example Co" --subject "Printer offline" --details-file issue.txt --apply

./vault-flow tickets update 42 --priority High
./vault-flow tickets update 42 --priority High --apply

./vault-flow notes list 42
./vault-flow notes add 42 --text-file findings.txt
./vault-flow notes add 42 --text-file findings.txt --status resolved --apply

```

`--client` matches a local `[clients]` alias ignoring case; `clients find` only reads local config. `--client-id` accepts a numeric ITFlow ID, with `0` for an internal ticket. `--details-file -` and `--text-file -` read standard input, which is useful when an agent prepares a short summary from a vault note. Text is HTML-escaped before ITFlow receives it. `--status` on an internal note can set `open`, `on-hold`, or `resolved`; it never changes the note to a public reply. The tool does not set ticket billable flags or reply time worked. ITFlow's own ticket defaults still apply to a newly created ticket.

The duplicate check looks for the same subject, ignoring case, on any ticket that is not closed for that client. If the match is intentional, add `--allow-duplicate`. Exit status is `0` for success or preview, `2` for an error, and `3` when creation is blocked by a possible duplicate. A write request is not automatically retried after a network error, because the server may have completed it; check ITFlow before trying again.

## Isolated broker deployment

The broker is the stronger mode for agents with shell access. Install it as a **system service** under a dedicated `vaultflow` OS user, with the key outside the agent's home and repository. The direct-CLI setup steps that put a real key in the Git working folder do not apply to broker mode. The supplied [systemd unit](deploy/vault-flow-broker.service) is a template for a Linux installation. Have an administrator perform these steps after reviewing the unit and paths:

1. Create the `vaultflow` system user/group with no interactive login, and add only the agent's OS user to the `vaultflow` group. The group grants access to the socket, not the key.
2. Install the reviewed repository code to `/opt/vault-flow`, owned by root and not writable by the agent or `vaultflow`. Do not run the broker from a Git working tree the agent can edit; otherwise it could change the broker code and wait for a restart.
3. Place the real config at `/etc/vault-flow/config.toml`, owned by `vaultflow:vaultflow`, mode `0600`; make `/etc/vault-flow` root-owned with mode `0750` and group `vaultflow`. Remove the real key from any agent-readable repo config and revoke any earlier key the agent could read. Do not store the credential-decryption password.
4. Install and start `deploy/vault-flow-broker.service` as a system unit. It creates `/run/vault-flow/broker.sock` with mode `0660` in a `0750` directory. The agent's group membership may require a new login session before socket access works.
5. Confirm the agent cannot read `/etc/vault-flow/config.toml` or edit `/opt/vault-flow`, but can connect to the socket. Keep the agent from using `sudo`, `su`, service management, or another route to become `vaultflow`. Review OS audit logs and ITFlow's key activity; rotate the key on suspected exposure.

Send one JSON line to `/opt/vault-flow/vault-flow-request` on standard input. For example:

```bash
printf '%s\n' '{"op":"tickets.show","ticket_id":42}' | /opt/vault-flow/vault-flow-request
printf '%s\n' '{"op":"tickets.create","client_id":7,"subject":"Printer offline","details":"Queue is stuck"}' | /opt/vault-flow/vault-flow-request
```

The second call is a preview; add `"apply":true` to perform a write. Allowed operations are `tickets.show`, `tickets.list`, `tickets.create`, `tickets.update`, `notes.list`, and `notes.add`. The broker accepts only documented fields for each operation. Client IDs are numeric; the caller supplies no file paths. Its output is the same sanitized ticket/note data as the direct CLI. The agent can still see whatever text humans placed in an authorized ticket or note.

The broker's protection depends on OS account separation and ownership, as well as the restricted ITFlow role. It is not yet deployed or authenticated against an ITFlow instance by this repository. Run the offline tests before installing and validate with a deliberately scoped key and safe test ticket after installation.

Ticket tasks are not part of this release. Some ITFlow installs do not expose the documented `tasks/read.php` endpoint. The ticket and internal-note routes were checked for presence on the development instance, but authenticated calls still require a configured key.

## Agent integration

An agent with shell access can call the local `./vault-flow` command in direct mode or `vault-flow-request` when the isolated broker is deployed. [AGENTS.md](AGENTS.md) gives agents the tool boundary and the read, preview, apply sequence. The public tool reads only files explicitly passed to it. It does not scan a vault, sync all notes, or publish vault data.

## Development

Run the offline tests with `python3 -m unittest discover -s tests -v`. Tests use fictional clients and an in-memory API double; they make no ITFlow writes. The implementation follows ITFlow's [API request format](https://docs.itflow.org/api/requests). There is no real API key or instance configuration in this repository.

Vault-Flow is licensed under [MIT](LICENSE). The source is public at [sid-engel/Vault-Flow](https://github.com/sid-engel/Vault-Flow); no package release has been cut yet.
