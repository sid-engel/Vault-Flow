# Vault-Flow

Vault-Flow is a public, reusable tool for vault-operated agents to complete straightforward work in ITFlow. The goal is to let an agent handle routine ticket management, internal notes, and related documentation from the context it already has in a local Markdown vault, while keeping the human in control of client-facing actions.

## Intended workflow

1. An agent reads an explicitly selected vault note or prepared work summary.
2. Vault-Flow resolves the intended ITFlow client and record, checking for an existing ticket before creating one.
3. The agent previews the proposed action and calls Vault-Flow to perform it through ITFlow's supported API.
4. Vault-Flow returns the ticket reference or record ID so the agent can report the result and, if requested, link it in the vault.

Initial actions will center on reading and creating tickets, updating simple ticket fields, and adding internal ticket notes. Client documentation and other routine ITFlow actions can follow as the workflow is proven. Client-facing replies and notifications remain separate, explicit actions.

## Public-repository boundary

This repository contains only generic code, fictional fixtures, and documentation. Do not commit vault content, client details, credentials, API keys, logs, or local configuration. Secrets belong in the operating system's credential store or another local secret store, never in Markdown or Git.

## Status

Planning scaffold only. No ITFlow instance is connected and no tickets have been created by this tool. The local project folder is named `Vault-Flow`; no public remote exists yet.
