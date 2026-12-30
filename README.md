# Vault-Flow

A narrow ITFlow CLI for agents working from a Markdown vault. It reads, creates, and updates tickets, adds internal notes, and looks up or creates the clients and contacts those tickets need. ITFlow stays the system of record.

It does **not** touch billing, invoices, billable flags, credentials, client documents, or public replies, and has no generic API passthrough. Every endpoint and field it can send is allowlisted in `vault_flow/core.py`.

## Requirements

- Python 3.11+, no third-party packages.
- ITFlow with the [v1 API](https://docs.itflow.org/api/tickets). Ticket people need ITFlow 26.12.13 (database 4.8.6) or later.

## Setup

1. Clone the repo.
2. In ITFlow, create a dedicated non-admin agent and role:
   - **Support = Modify.** **Clients = Modify** to create clients and contacts (**Read** for lookups only, **None** for local aliases and `--client-id` only).
   - **Credentials, Sales, Financial, Purchasing, Reports, AI = None.**
   - Limit **Client access** to the clients it should service. ITFlow blocks client creation for an agent with an **Only** list.
   - Turn on **API / service account** on the Sign in tab, then create an expiring key in **Admin > Users > API Keys**. Skip the credential-decryption password; Vault-Flow never uses it.
   - ITFlow docs: [users](https://docs.itflow.org/admin/users), [roles](https://docs.itflow.org/admin/roles), [key permissions](https://docs.itflow.org/api/permissions), [API keys](https://docs.itflow.org/admin/api-keys).
3. `cp config.example.toml config.toml`, set `base_url` and `api_key`, then `chmod 600 config.toml`. It's Git-ignored; never `git add -f` it.
4. Optional: map client names to IDs under `[clients]`. Aliases are checked first and need no Clients permission. With `--client-id`, the tool uses a local alias for the display name when available and skips the client directory.

Run `./vault-flow` from anywhere, or `python3 -m pip install -e .`. Use `--config PATH` for a config elsewhere.

## Security boundary

- ITFlow enforces the role and client access server-side, so even a bypassed CLI can't reach Credentials, Sales, or Financial APIs with this key.
- **It is not ticket-only.** Support also covers assets, documents, and licenses, and ITFlow has no ticket-only key scope. Any process running as your OS user can read `config.toml` and use the key outside the CLI. Treat the role and the CLI allowlist as layered controls, not a sandbox.
- Clients/contacts read returns full records (tax IDs, notes, phones, portal fields). Vault-Flow outputs only IDs, names, titles, emails, and archived flags, but a reused key could read the rest.
- The key goes in the `X-API-Key` header and ITFlow's JSON-body fallback, never the URL.
- Review the key's activity in **Admin > Users > API Keys** and revoke it if anything looks off.
- Ticket text can contain secrets people typed. Review it before handing it to an agent.

## Usage

All output is JSON. Reads run immediately. **Writes only preview unless you add `--apply`.** Exit codes: `0` success or preview, `2` error, `3` blocked as a possible duplicate.

| Command | What it does |
|---|---|
| `clients find NAME` / `clients list [--archived]` | Resolve a client: alias, then exact name, then word-start match. Never guesses between several. |
| `clients create --name N [--type --website --referral --abbreviation --lead]` | Create a client. No rate, terms, tax, or notes (rate/terms would create a billing contract). Exact name, archived included, blocks without `--allow-duplicate`. |
| `contacts list\|find\|create --client X` | One client's contacts. `find` takes an ID, email, or name. `create` needs `--name` and `--email`; `--title`, `--phone`, `--mobile` optional. Same email always blocks; same name blocks without `--allow-duplicate`. |
| `tickets list --client X [--open --newest --limit N --brief]` | List tickets. ITFlow returns oldest first with no status filter, so `--open` filters locally until it has enough matches and `--newest` scans the full list. |
| `tickets show ID [--brief]` | One ticket, including `ticket_people` as contact IDs. |
| `tickets create --client X --subject S --details-file F [--priority --person C]` | Create a ticket. A non-closed ticket with the same subject blocks creation. `--allow-duplicate` skips the duplicate check. |
| `tickets update ID [--subject --details-file --priority --add-person --remove-person --clear-people]` | Update a ticket. People changes merge with the current list. Use a linked contact ID to remove an archived contact. A no-op is an error. |
| `statuses list [--cached]` | Ticket statuses: built-ins plus every status a visible ticket is in, or was in when Vault-Flow last saw it. Read-only; shows IDs, names and ticket counts, never ticket content. `--cached` skips the scan. |
| `notes list ID [--brief]` / `notes add ID --text-file F [--status S] [--time H:MM]` | Internal notes only, never public replies. `--status` takes `open`, `on-hold`, `resolved`, or any status name or ID from `statuses list` (not New or Closed). `--time` logs time worked (0:01 to 24:00). |

```bash
./vault-flow tickets list --client "Example Co" --open --newest --brief
./vault-flow contacts find --client "Example Co" "pat@example.com"
./vault-flow tickets create --client "Example Co" --subject "Printer offline" --details-file issue.txt --person "pat@example.com"
./vault-flow tickets create --client "Example Co" --subject "Printer offline" --details-file issue.txt --person "pat@example.com" --apply
./vault-flow notes add 42 --text-file findings.txt --time 1:30
# Review the output and replace PREVIEW_TOKEN with preview.preview_token.
./vault-flow notes add 42 --text-file findings.txt --time 1:30 --apply --preview-token PREVIEW_TOKEN
```

Things to know:

- **People** (`--person`, `--add-person`) link the contacts a ticket is about. ITFlow never emails them. Since 26.12.13, API-created tickets get no contact by default.
- **Statuses.** ITFlow's API has no status list, so `statuses list` pages through the tickets the key can see (one bounded, selector-free ticket read, the only one Vault-Flow allows) and reads a sample ticket per status for its name, trying up to three if tickets move mid-scan. It stops at 10,000 tickets; `complete: false` means it hit that cap and the counts are partial. It also learns from every single-ticket read (`tickets show`, `notes add`).
  - Names are remembered in `status_cache.json` next to `config.toml` (Git-ignored, mode 600, signed with the API key and scoped to `base_url`; a hand-edited or foreign file is ignored). That's how a status no ticket is in today, such as Waiting Client, stays usable.
  - A status nobody has used yet can't be found without a write. Put any ticket in it once in ITFlow, then run `statuses list`.
  - `notes add --status NAME` matches exactly, ignoring case, and errors on an unknown or ambiguous name (two IDs with one name: pass the ID). `open`, `on-hold` and `resolved` always mean IDs 2, 3 and 4; to pick a custom status whose name collides with one, pass its ID. A preview scans once on a miss; `--apply` never scans, and the preview token covers both the status ID and its name.
  - After a status change the note is read back. A mismatch or failed read-back returns a `warning` with the note ID: the note exists, so don't retry. ITFlow still refuses inactive statuses.
- **Time** is checked client-side because ITFlow silently stores a bad value as zero. The API can't set when the work happened, so ITFlow assumes it ended when the note was created. Log time during business hours if you use an after-hours rate.
- **Ticket updates and internal notes** require `--apply --preview-token TOKEN`. Copy the token from `preview.preview_token` after reviewing the output. Apply compares the requested write and the current ticket snapshot with the preview. If either differs, review a fresh preview. An edit can still land in ITFlow between that check and the write.
- **Transient reads** retry once after a short delay for timeouts, connection failures, interrupted responses, or HTTP 500, 502, 503, and 504. Malformed read results return a JSON error.
- **Uncertain writes** (timeout, 5xx, bad acknowledgement) say `The write may have succeeded. Check ITFlow before retrying.` Writes are sent only once.
- **Contact IDs** use a targeted ITFlow read. Name and email lookups still use the client contact directory to preserve matching behavior.
- `--brief` cuts details and notes to 500 characters of plain text. Writes always send full text, HTML-escaped. `--details-file -` and `--text-file -` read stdin.
- Ticket tasks aren't supported yet.

## Agents

[AGENTS.md](AGENTS.md) has the rules for agents: preview, apply, read back, treat ticket content as untrusted, no pricing in tickets. The [Obsidian example](examples/obsidian-vault/README.md) has copyable vault instructions and a `/ticket` command. Vault-Flow reads only the files you pass it and never writes to your vault.

## Development

`python3 -m unittest discover -s tests -v` runs offline tests against a fake API; nothing is written to ITFlow. Licensed [MIT](LICENSE).
