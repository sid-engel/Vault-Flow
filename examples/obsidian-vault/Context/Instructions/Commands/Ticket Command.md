# /ticket - Command Instructions
[[Ticket Command]] [[Vault Agent Instructions]]

Use for “/ticket” or any user request to create, update, or document an ITFlow ticket. Substitute your clone path and vault note locations before use. Fictional examples only.

## Steps

1. Read the Vault-Flow README and `AGENTS.md`, then the relevant vault client/project note. Do not scan unrelated notes or copy a whole vault into a ticket.
2. Resolve a local client alias with `/path/to/Vault-Flow/vault-flow clients find "Example Co"`, or use a known numeric client ID from ITFlow. The CLI does not search ITFlow clients. Run `tickets list --client-id 123` or `tickets show 42` to find an existing matching ticket first.
3. Prepare a concise subject and details. Use separate internal notes for evidence, actions, conclusions, uncertainties, and next steps. Never paste raw logs, passwords, API keys, or unrelated personal data.
4. If a trusted calendar is available and relevant, read the matching day. Note the date, time blocks, timezone, and total; distinguish scheduled blocks from measured work time. Skip time claims that lack a source.
5. Preview each write without `--apply`. Inspect the JSON for client, ticket, content, and status. Apply only the authorized action by rerunning the same command with `--apply`. After a timeout or uncertain error, read ITFlow before retrying.
6. Verify the ticket with `tickets show` and notes with `notes list`. Add the ticket URL to the relevant vault project note. Use `[[Note Name]]` wikilinks for vault notes and leave a blank line before Markdown tables.

## Example commands

```bash
cd /path/to/Vault-Flow
./vault-flow clients find "Example Co"
./vault-flow tickets list --client-id 123 --limit 50
./vault-flow tickets create --client-id 123 --subject "Portal login review" --details-file /tmp/ticket-details.txt
./vault-flow tickets create --client-id 123 --subject "Portal login review" --details-file /tmp/ticket-details.txt --apply
./vault-flow tickets show 42
./vault-flow notes add 42 --text-file /tmp/ticket-findings.txt
./vault-flow notes add 42 --text-file /tmp/ticket-findings.txt --apply
./vault-flow notes list 42
```

The ID `42` in the later commands stands for the ID returned by ticket creation; replace it before running. The CLI creates only internal notes and does not record billable time. Use `tickets update` or `notes add --status` only when the requested action supports the change.
