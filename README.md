# Vault-Flow

Vault-Flow gives vault-operated agents a narrow way to do routine ITFlow ticket work. It reads tickets, creates and updates them, and adds internal ticket notes. The agent can use a selected Markdown note for context, while ITFlow remains the ticket system of record.

The tool is ticketing-only. It does not call billing or ITFlow credential endpoints, edit existing client records, set billable flags, send client-facing replies, or offer a generic API passthrough. Its API client allows only the ticket and internal-note endpoints it needs, plus a client-list read to turn a client name into its ID, a narrow client create, and a per-client contact read and narrow contact create so tickets can link the people they're about.

## Requirements

- Python 3.11 or newer; no third-party runtime packages.
- An ITFlow instance with the [v1 ticket API](https://docs.itflow.org/api/tickets) and an API key whose agent has the required Support permissions and client access.

## Setup

1. Clone this repository.
2. In ITFlow, create a dedicated non-admin agent and role for this key. Set **Support = Modify**; set **Credentials, Sales, Financial, Purchasing, Reports, and AI = None**. Set **Clients = Modify** so Vault-Flow can look up clients by name and create new ones (**Read** for lookup only, **None** if you will only use local aliases and `--client-id`). ITFlow refuses client creation for an agent with any **Only** client-access entries, so client creation needs an agent without an Only list. Restrict the agent's **Client access** to only the clients it should service. On the agent's **Sign in** tab, turn on **API / service account** so it cannot sign in through a browser. Then create an expiring key for that agent in **Admin > Users > API Keys**. See ITFlow's [service-account instructions](https://docs.itflow.org/admin/users), [roles](https://docs.itflow.org/admin/roles), [key permissions](https://docs.itflow.org/api/permissions), and [API key instructions](https://docs.itflow.org/admin/api-keys). You do **not** need the separate credential-decryption password.
3. Run `cp config.example.toml config.toml` in the repo. Set `base_url` to your ITFlow instance and paste the key into `api_key`.
4. Optionally add client-name-to-ID aliases under `[clients]` in `config.toml`. They are checked before ITFlow and work without Clients = Read. Run `chmod 600 config.toml`. The filled-in `config.toml` is ignored by Git and stays in your local working folder.

### What the boundary guarantees

ITFlow enforces the key's agent role and client access on the server. With the role above, a bypassed CLI still cannot call the Credentials, Sales, or Financial APIs with this key. Vault-Flow itself also rejects every endpoint outside tickets, internal ticket notes, the client list read, client create, the per-client contact read, and contact create, and omits unrelated fields from its JSON output.

**Client read scope.** Clients = Read lets the key read full client records for clients in its access list, including tax ID numbers, tax-exempt details, and client notes. Vault-Flow keeps only `client_id`, `client_name`, and an archived flag from that response and never prints or stores the rest, but a process that reuses the key outside the CLI could read those fields. Set Clients = None if that matters more than name lookup. Clients = Modify also lets a reused key edit or archive client records; Vault-Flow itself only creates. Contacts fall under the same Clients permission: contact rows also carry phones, notes, and portal fields, and Vault-Flow keeps only ID, name, title, email, client, and an archived flag. The key should have an expiry date and be revoked when retired.

ITFlow gives a new key a separate **credential-decryption password**. Vault-Flow never uses or stores that password. It sends only the API key, in the `X-API-Key` header and ITFlow's documented JSON-body fallback. The body fallback is needed on installations whose proxy does not pass the custom header through; the key is never placed in the URL.

After setup, **Admin > Users > API Keys** shows the key's recent calls by endpoint. Review that list for non-ticket routes and revoke the key if its activity is unexpected. This is detection and response, not an endpoint restriction.

**Accepted boundary for this release:** the same-account setup is not a strict ticket-only security boundary. ITFlow's Support permission also covers assets, documents, licenses, and other support records. ITFlow does not offer a separate ticket-only API-key scope. An agent or other process running as the same OS user can read `config.toml` and reuse the key outside Vault-Flow; `chmod 600` only keeps out other OS users. Vault-Flow intentionally uses this simpler deployment, with ITFlow role restrictions and the CLI allowlist as layered controls. The ITFlow role denies billing and credential APIs, while the CLI itself calls only ticket, internal-note, client-list, and client-create endpoints. Do not describe the key itself as ticket-only or claim that the CLI makes out-of-scope Support access impossible.

Ticket text and internal notes can themselves contain secrets typed by humans. Neither ITFlow roles nor an endpoint allowlist can guarantee that those ticket fields are free of sensitive information. Review ticket content before sending it to any agent.

You can run `./vault-flow` from any directory or install the command with `python3 -m pip install -e .`. Use `./vault-flow --config /path/to/config.toml ...` if your local config is elsewhere. Never add the real config to Git with `git add -f`; only `config.example.toml` belongs in the public repository.

## Agent workflow

Every command returns JSON. Read commands run immediately. Write commands **preview by default** and perform the write only with `--apply`. An agent should inspect the preview, then run the same command with `--apply` when that write is authorized. Vault-Flow returns a ticket reference or record ID; it does not edit vault notes itself.

Update and note previews include the ticket's current reference and subject in `preview.target`. Update previews also show the previous value of each changed field in `preview.current`, with `null` for fields missing from the ticket response. These values are a snapshot. Applying the update does not detect edits made after that preview.

Ticket lists include the effective `limit` (default 50) and a `has_more` flag that reports whether an additional ticket was found. Tickets can shift between paged requests.

ITFlow returns a client's tickets oldest first, with no status filter. `--open` leaves out Resolved and Closed tickets (custom statuses count as open), and `--newest` sorts newest first. Either flag makes the CLI read all of the client's tickets (up to 10,000) and filter locally, and the output adds `open_only` and `newest_first`. `--brief` on `tickets list`, `tickets show`, and `notes list` turns ticket details and note HTML into plain text cut to 500 characters, which keeps agent context small. Writes always send the full text.

```bash
./vault-flow clients find "example co"
./vault-flow clients list
./vault-flow clients create --name "New Co" --type "Dental" --lead
./vault-flow clients create --name "New Co" --type "Dental" --lead --apply
./vault-flow contacts find --client "Example Co" "pat@example.com"
./vault-flow contacts create --client "Example Co" --name "Pat Rivera" --email "pat@example.com" --title "Office Manager"
./vault-flow contacts create --client "Example Co" --name "Pat Rivera" --email "pat@example.com" --title "Office Manager" --apply
./vault-flow tickets list --client "Example Co" --open --newest --brief
./vault-flow tickets show 42

# Exact-subject active ticket matches are blocked to avoid duplicate creation.
./vault-flow tickets create --client "Example Co" --subject "Printer offline" --details-file issue.txt
./vault-flow tickets create --client "Example Co" --subject "Printer offline" --details-file issue.txt --apply

./vault-flow tickets update 42 --priority High
./vault-flow tickets update 42 --priority High --apply

./vault-flow notes list 42
./vault-flow notes add 42 --text-file findings.txt --status resolved
./vault-flow notes add 42 --text-file findings.txt --status resolved --apply
./vault-flow notes add 42 --text-file findings.txt --time 1:30
./vault-flow notes add 42 --text-file findings.txt --time 1:30 --apply

```

`--client` and `clients find` resolve a name in this order: a local `[clients]` alias (ignoring case, no API call), then an exact ITFlow client name, then every client whose name contains all the given words as word starts (`"northwind"` finds Northwind Lending). Archived clients are skipped. More than one match, or only archived matches, is an error that lists the candidates with their IDs; the tool never guesses. `clients list` shows active clients visible to the key (`--archived` includes the rest), as ID, name, and archived flag only. If the key lacks Clients = Read, name lookup fails with a 403 explanation, while `--client-id` keeps working without a name label.

`clients create` previews by default and needs `--apply`. Agents should create a client only when a person explicitly asks for it (see [AGENTS.md](AGENTS.md)). It sends only name, type, website, referral, abbreviation (up to 6 characters), and the lead flag (`--lead` for a prospect). Rate, net terms, tax, currency, and notes are not allowed: in ITFlow, rate or terms on create also make a billing contract. An exact name match on any client, archived included, blocks the create with exit status 3 unless `--allow-duplicate` is given; the preview also lists similarly named clients. ITFlow adds no locations or contacts. After creating, Vault-Flow checks that the new client is visible to the key and warns if it is not (a restricted agent must be given access before it can ticket the client). `--client-id` accepts a numeric ITFlow ID, with `0` for an internal ticket. `--details-file -` and `--text-file -` read standard input, which is useful when an agent prepares a short summary from a vault note. Text is HTML-escaped before ITFlow receives it. `--status` on an internal note can set `open`, `on-hold`, or `resolved`; it never changes the note to a public reply. `--time H:MM` records time worked on the internal note (ITFlow's `ticket_reply_time_worked`), from `0:01` to `24:00` per note; the preview shows it as `time_worked`, and `notes list` reads it back. Vault-Flow checks the format itself because ITFlow silently stores a malformed value as zero. The tool never sets ticket billable flags or creates invoices; whether logged time is billed stays an ITFlow-side decision. ITFlow's own ticket defaults still apply to a newly created ticket.

`contacts list`, `contacts find`, and `contacts create` work on one client at a time (`--client` or `--client-id`; never client 0). `contacts find` takes a contact ID, an email (exact, ignoring case), or a name: an exact name first, then every contact whose name contains all the given words as word starts. More than one active match, or only archived matches, is an error listing the candidates; the tool never guesses. Output is contact ID, name, title, email, client ID, and archived flag only. `contacts create` previews by default and needs `--apply`. ITFlow requires an email, so `--email` is required; `--title`, `--phone`, and `--mobile` are optional. Notes, primary/billing/technical/important flags, locations, and portal access are not allowed. A contact with the same email at that client, archived included, always blocks the create (ITFlow refuses it anyway); an exact name match blocks unless `--allow-duplicate`. The preview lists similarly named contacts. After creating, Vault-Flow checks the new contact is in the client's list and warns if not.

`--person CONTACT` on `tickets create` (repeatable; ID, email, or name) links the client's contacts the ticket is about, ITFlow's `ticket_people` (ITFlow 26.12.13, database 4.8.6, or later). They are never emailed, unlike a ticket's contact and CCs. `tickets update` takes `--add-person` (keeps those already linked), `--remove-person`, or `--clear-people`; ITFlow treats the list it receives as the whole list, so Vault-Flow reads the current people and sends the merged result. The preview shows the current and new lists with names; a change that leaves the list as it was is an error, since ITFlow rejects an update that changes nothing. `tickets show` and `tickets list` include `ticket_people` as contact IDs. Since 26.12.13, ITFlow no longer gives an API-created ticket the client's primary contact, so a Vault-Flow ticket has no contact unless one is set in ITFlow.

The duplicate check looks for the same subject, ignoring case, on any ticket that is not closed for that client. If the match is intentional, add `--allow-duplicate`. Exit status is `0` for success or preview, `2` for an error, and `3` when creation is blocked by a possible duplicate. ITFlow 26.12 and later acknowledge a ticket update with a row count instead of a data list. Vault-Flow accepts a positive count as success for updates only. A transport failure, HTTP 5xx, or invalid write acknowledgement produces the warning `The write may have succeeded. Check ITFlow before retrying.` The CLI never retries a write automatically.

Ticket tasks are not part of this release. Some ITFlow installs do not expose the documented `tasks/read.php` endpoint. The ticket and internal-note routes were checked for presence on the development instance, but authenticated calls still require a configured key.

## Agent integration

An agent with shell access can call the local `./vault-flow` command and parse its JSON result. [AGENTS.md](AGENTS.md) gives agents the tool boundary and the read, preview, apply sequence. The public tool reads only files explicitly passed to it. It does not scan a vault, sync all notes, or publish vault data.

For a working vault pattern, see the [fictional Obsidian example](examples/obsidian-vault/README.md). It includes copyable vault agent instructions, a `/ticket` command document, and sample client/project notes. Adapt the clone path and your vault conventions, then register `/ticket` with your agent host if it requires explicit command registration. The example's calendar step is optional; a scheduled block should not be presented as measured work time.

## Development

Run the offline tests with `python3 -m unittest discover -s tests -v`. Tests use fictional clients and an in-memory API double; they make no ITFlow writes. The implementation follows ITFlow's [API request format](https://docs.itflow.org/api/requests). There is no real API key or instance configuration in this repository.

Vault-Flow is licensed under [MIT](LICENSE). The source is public at [sid-engel/Vault-Flow](https://github.com/sid-engel/Vault-Flow); no package release has been cut yet.
