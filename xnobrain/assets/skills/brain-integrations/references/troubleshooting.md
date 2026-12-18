# Troubleshooting

Start by calling `xnobrain_integration_status` for the target agent. Read the
real state before you explain anything.

## A section has an error

Each section fails independently. One section with an `error` code does not mean
the others are broken. Report the failing section and still use the rest.

## A section is disabled

The matching feature is off for this runtime. Tell the user that this kind of
integration is unavailable here. Never bypass it with the terminal, config
files, or another tool.

## Catalog is unavailable

`status.catalog.status: "unavailable"` means this runtime has no MCP catalog
grant or Control returned an error. Report it and let the user retry later.
Never guess a catalog id from memory.

## The user finished a card but it is not connected

Read `status` again. Check `enabled`, `connected`, and `state` for a channel, or
`chat_status` for an MCP server. A configured item with no connection usually
needs another step in the card. Do not ask for credentials in chat.

## A plugin will not enable

Read `status.plugins`: the plugin likely needs scan and approval, or the
artifact changed after approval. Offer the `kind="library_plugin"` card so the
user can run install, scan, review, approve, enable; each step needs their click.

## A raw MCP server conflicts with a managed one

Raw `mcp_servers` entries appear under `status.mcp.unmanaged` with
`unmanaged: true`. A row with `brain_installed: true` is not raw: use
`xnobrain_capability` to remove or update it. Offer to reconnect other rows through a card. Only when the user agrees,
disconnect the raw entry. Never edit it with the terminal or config files.

## Never

- Never ask for an API key, token, QR payload, or password in chat.
- Never use the terminal, `agent mcp add`, `hermes plugins install`, or `.env`
  to work around a failed card or page.
- Never act on an agent outside the organization grant.
