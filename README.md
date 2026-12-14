# Vault-Flow

Vault-Flow is a public, reusable tool for vault-operated agents to handle straightforward ITFlow ticket work using context from a local Markdown vault. Its scope is tickets and internal notes on tickets.

## Intended workflow

1. An agent reads an explicitly selected vault note or prepared work summary.
2. Vault-Flow resolves the intended ITFlow client and ticket, checking for an existing match before creating a new ticket.
3. The agent previews the proposed ticket action and calls Vault-Flow to perform it through ITFlow's supported ticket API.
4. Vault-Flow returns the ticket reference or note ID so the agent can report the result and, if requested, link it in the vault.

Initial actions will center on reading and creating tickets, updating ticket fields such as status or priority, and adding internal ticket notes. Ticket tasks may follow. Client-facing replies and notifications are outside the initial scope.

## Hard boundary

Vault-Flow must not access ITFlow billing or credential records. It must not create or change invoices, payments, billable flags, work-time entries, passwords, or other credential records. It must not expose a generic API endpoint passthrough that could reach those modules. The ITFlow API key required to authorize ticket-only operations is a setup secret, not a credential record to manage; it stays outside the vault and Git.

## Public-repository boundary

This repository contains only generic code, fictional fixtures, and documentation. Do not commit vault content, client details, API keys, logs, or local configuration.

## Status

Planning scaffold only. No ITFlow instance is connected and no tickets have been created by this tool. The local project folder is named `Vault-Flow`; no public remote exists yet.
