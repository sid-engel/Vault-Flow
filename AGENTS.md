# Vault-Flow agent instructions

Use Vault-Flow only for ITFlow ticket work requested or authorized by the user. The tool supports ticket reads and creates, simple ticket updates, and internal notes. Do not use ITFlow billing, time, credential, client-document, public-reply, task, or arbitrary API endpoints for this project.

1. Read the relevant vault note and identify the intended client and ticket. Do not pass an entire vault or unrelated private notes to the tool.
2. Use `./vault-flow clients find "Configured Client Alias"` or a known client ID. The alias lookup is local; it does not call ITFlow's client API. List or show tickets before creating one so you can choose an existing ticket when appropriate.
3. Run a write command without `--apply` and inspect its JSON preview. Check the client, subject, details, and any status change.
4. Run the same command with `--apply` only when the user has authorized that ticket action. Do not repeatedly apply a write after a timeout; inspect ITFlow first.
5. Report the returned ticket reference or record ID. Add a backlink to a vault note only when the user requested or the existing vault workflow calls for it.

For a copyable Obsidian vault instruction and `/ticket` command, see [examples/obsidian-vault/README.md](examples/obsidian-vault/README.md). A vault agent can consult a trusted calendar for ticket-related time blocks, but must distinguish scheduled time from measured work and record it only as an internal note. This tool does not create ITFlow work-time or billing entries.

The API key lives in ignored `config.toml` in the local working tree. Never print it, put it in an agent prompt, copy it into a vault note, or commit it. The separate ITFlow credential-decryption password is not used or stored. ITFlow accepts the API key in the JSON body when this instance's proxy does not pass through the `X-API-Key` header; the tool never puts the key in a URL.

The ITFlow key must belong to a dedicated, non-admin ITFlow API/service account with Support Modify, no Credentials/Sales/Financial access, and limited client access. This does not require a separate local OS account. The CLI allowlist is not a sandbox: a same-user agent with filesystem/network access can read the key and bypass this CLI. Sid chose the simpler same-account deployment and accepts that limitation; do not claim that the key itself is ticket-only.
