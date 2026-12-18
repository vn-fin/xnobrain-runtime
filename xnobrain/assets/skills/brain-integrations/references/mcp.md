# MCP servers

`status.mcp` has two lists.

## Managed

`managed` rows are catalog-managed servers. Each row has `catalog_id`,
`server_name`, `enabled`, `connected`, `chat_status`, and `auth_configured`.

- Use `chat_status` to explain whether chat turns can use the server.
- A configured server with `connected: false` still needs the user to finish the
  card.

## Unmanaged

`unmanaged` rows are raw profile `mcp_servers` entries. They are flagged
`unmanaged: true`, except servers Brain installed through `xnobrain_capability`
(`unmanaged: false`, `brain_installed: true`): remove or update those with
`xnobrain_capability`, never with a card. The status tool removes headers, env, tokens, and URL query
strings before reporting them.

- Do not edit them with the terminal or config files.
- Offer to reconnect the server through a connect card.
- Disconnect the raw entry only after the user agrees.

## Catalog

`status.catalog.status` is one of:

- `available`: `count` is the catalog size. When you passed `catalog_query`,
  `matches` holds up to five entries with `id`, `name`, `auth_kind`, and
  `installable`.
- `unavailable`: this runtime has no MCP grant or Control returned an error.
  Report it and let the user retry later. Never bypass it with the terminal.
- `disabled`: agent extensions are off for this runtime.

## Connect order

1. App, "plugin", or service name: `kind="catalog_mcp"` with the lowercase name
   in `catalog_id`.
2. `catalog_unknown`: retry one candidate from the error.
3. No candidate fits: `kind="custom_mcp"`. It accepts an optional
   `server_name`.
4. MCP server declared by an installed plugin: `kind="plugin_mcp"` with the
   `plugin_id` and `server_name` from `status.plugins`.
5. `kind="manage_mcp"` lists servers or handles a disconnect, only when the user
   asks.

After the user finishes the card, call `xnobrain_integration_status` and report
the new `chat_status`.
