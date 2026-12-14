# Channels

`status.channels` is the source of truth for channel state. It comes from the
runtime platform registry.

- `items`: one row per supported platform this Runtime exposes. Fields are
  `platform`, `name`, `enabled`, `connected`, and `state`.
- `social_tools`: on or off. This is an owner switch, not a toolset. Never tell
  the user to change a toolset for it.

## Connect

1. Pick the `platform` id from `status.channels.items`. Never invent a platform
   id and never copy a hard-coded list.
2. Call `xnobrain_integration_connect` with `kind="channel"` and that platform.
3. Ask the user to finish the card. Never ask for a token, QR payload, or login
   value in chat.
4. Call `xnobrain_integration_status` again and report `enabled`, `connected`,
   and `state`.

## Read the state

- `enabled` means the user configured the channel; it does not prove it is live.
- `connected` means the runtime sees a live connection.
- `state` is the precise status. A configured but not connected channel usually
  needs a sign-in, a token, or a gateway restart, all of which happen through
  the card or the page, not through chat.

## Disabled

If the channels section reports `status: "disabled"`, channel management is off
for this runtime. Tell the user. Do not try another path.

For message sending, media, reactions, and per-chat rules, follow the
`social-channels` skill.
