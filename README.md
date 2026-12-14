# ITFlow Vault Bridge (working name)

A local, open-source bridge for turning Markdown vault work into ITFlow tickets, internal ticket notes, and client documentation. The final product and repository name are still being chosen.

## Intended workflow

1. Read an explicitly selected Markdown note or prepared agent output.
2. Resolve the intended ITFlow client and check for an existing ticket.
3. Preview the proposed ticket or internal note before writing.
4. Write through ITFlow's supported API and return the record ID or ticket reference.
5. Record a link in the local vault only when the user asks the agent to do so.

The first release should focus on tickets and internal ticket notes. Client documentation can follow after the mapping and review flow are proven. Client-facing replies and notifications are separate, explicit actions.

## Public-repository boundary

This repository contains only generic code, fictional fixtures, and documentation. Do not commit vault content, client details, credentials, API keys, logs, or local configuration. Secrets belong in the operating system's credential store or another local secret store, never in Markdown or Git.

## Status

Planning scaffold only. No ITFlow instance is connected and no tickets have been created by this tool.
