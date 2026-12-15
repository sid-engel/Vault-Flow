# Vault Agent Instructions - Vault-Flow example

This is a fictional, copyable section for an Obsidian vault's agent instructions. Adapt paths and local conventions before use.

## Ticketing

When the user asks to read, create, update, or document an ITFlow ticket, follow [[Ticket Command]]. The local CLI is `/path/to/Vault-Flow/vault-flow`; read its repository `AGENTS.md` and README before using it. Read the relevant client and project notes in this vault, then list or show existing tickets to avoid duplicates. Use only the ticket and internal-note commands. Preview every write without `--apply`, inspect it, apply the authorized action, and read it back. Add the resulting ticket link to a relevant project note when that is part of the vault workflow.

The ITFlow key belongs in the clone's Git-ignored `config.toml`, never in this vault or a public repository. Use a dedicated non-admin ITFlow service account with Support Modify, no billing or credential permissions, and limited client access. Never call billing, work-time, credential, client-document, asset, public-reply, or arbitrary API endpoints through this workflow. Do not claim that the CLI alone prevents a same-user process from using the key elsewhere.

When a trusted calendar reader is available and a work block clearly matches the ticket, record the date, time window, timezone, and total in an internal note. Label a calendar block as scheduled time unless actual work duration is otherwise verified. Do not create ITFlow work-time or billing entries.

## Commands

- **/ticket** -> [[Ticket Command]]: use Vault-Flow for an authorized ticket action and internal notes. This Markdown command must also be registered with your agent host if that host requires explicit slash-command registration.
