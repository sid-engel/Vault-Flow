# Obsidian vault example

This fictional example shows how to make Vault-Flow available to an agent working in an Obsidian vault. It is instruction text, not an Obsidian plugin or automatic sync. The agent needs local shell access to the cloned Vault-Flow repository and an ITFlow key configured there.

## Install in your vault

1. Complete the root [setup guide](../../README.md#setup), including a dedicated ITFlow service account and a Git-ignored `config.toml`. Give the key's role Clients = Read so `clients find "Name"` works, or add local `[clients]` aliases. Test `./vault-flow tickets list --client-id YOUR_CLIENT_ID` from the clone. The extra credential-decryption password is not used.
2. Copy `Context/Instructions/Vault Agent Instructions.md` and `Context/Instructions/Commands/Ticket Command.md` from this example into the corresponding folders in your vault. If your vault already has an agent-instructions file, merge the ticketing section instead of replacing your existing rules.
3. Replace `/path/to/Vault-Flow` in both files with the absolute path to your clone. Update the client/project note paths, calendar command, timezone, and command invocation style for your vault. Remove the optional calendar step if you have no trusted calendar reader.
4. Give your agent access to the vault and shell. Ask it to follow the vault instructions, then try a read-only request such as “list Example Co tickets” before authorizing a create or note action. The `/ticket` label is a convention in these Markdown instructions; your agent host may require its own slash-command registration.

The sample `Context/Clients/Example Co.md` and `Context/Projects/Example Co - Portal Review.md` show a fictional client, project note, and ticket backlink. Keep real client notes, ticket text, API keys, and `config.toml` out of the public repo.

## What the agent does

For “`/ticket Example Co - portal review`,” the agent reads only the relevant vault notes, resolves the client name to an ID with `clients find`, lists existing tickets, prepares a concise ticket and internal note, previews each write, applies the authorized write, reads it back, and adds the ticket reference to the project note. If a calendar provides a matching work block, the agent may record the date and duration in an internal note, identifying scheduled time separately from verified actual time.

Vault-Flow never writes into the vault by itself. These Markdown instructions tell the agent when to make a vault backlink. Vault-Flow also does not create billing or work-time entries, read ITFlow credentials, or send public ticket replies. Its CLI allowlist is a useful boundary, but a process that can read the key can bypass the CLI; use a restricted ITFlow service-account role and client access as described in the root README.
