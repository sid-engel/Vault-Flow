# Vault-Flow agent instructions

Use Vault-Flow only for ITFlow ticket work requested or authorized by the user. The tool supports ticket reads and creates, simple ticket updates, and internal notes. Do not use ITFlow billing, time, credential, client-document, public-reply, task, or arbitrary API endpoints for this project.

1. Read the relevant vault note and identify the intended client and ticket. Do not pass an entire vault or unrelated private notes to the tool.
2. Use `./vault-flow clients find "Configured Client Alias"` or a known client ID. The alias lookup is local; it does not call ITFlow's client API. List or show tickets before creating one so you can choose an existing ticket when appropriate.
3. Run a write command without `--apply` and inspect its JSON preview. Check the client, subject, details, and any status change.
4. Run the same command with `--apply` only when the user has authorized that ticket action. Do not repeatedly apply a write after a timeout; inspect ITFlow first.
5. Report the returned ticket reference or record ID. Add a backlink to a vault note only when the user requested or the existing vault workflow calls for it.

The API key lives in ignored `config.toml` in the local working tree. Never print it, put it in an agent prompt, copy it into a vault note, or commit it. The separate ITFlow credential-decryption password is not used.

The ITFlow key must belong to a dedicated, non-admin agent with Support Modify, no Credentials/Sales/Financial access, and limited client access. The CLI allowlist is not a sandbox: a same-user agent with filesystem/network access can read the key and bypass this CLI. Use a separate-account ticket broker if strict isolation from other Support records is required.

When the broker is deployed, use `/opt/vault-flow/vault-flow-request` with the JSON operations in the README. Never fall back to the direct CLI or read the broker's config. The broker's key belongs in `/etc/vault-flow/config.toml`, readable only by its separate OS user; no real key belongs in this agent-readable Git folder.
