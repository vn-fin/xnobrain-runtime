# Toolsets

`status.toolsets.items` lists the agent's toolsets with `name`, `enabled`,
`mutable`, and `available`.

- Toolsets are separate from channels, plugins, and the social-tools owner
  switch. Never treat one as the other.
- `mutable: false` means the runtime or a plugin manages the toolset; the user
  cannot change it here.
- `available: false` means it cannot be enabled right now.

## Changing a toolset

Call `xnobrain_integration_connect` with:

- `kind="toolset"`
- `toolset` set to the id from `status.toolsets`
- `enabled` set to `true` or `false`

Runtime validates the toolset with a read-only inventory and returns the
current and desired state plus the revision. It never changes the toolset. The
chat card shows current → desired and the user confirms the change there.

Errors:

- `toolset_unknown`: the id is not one of this agent's toolsets.
- `toolset_not_mutable`: the runtime or a plugin owns it.
- `toolset_unavailable`: it cannot be enabled right now.
- `social_tools_use_channel`: messaging channel tools are the agent's
  social-tools owner switch; use `kind="channel"` settings instead.

If the card reports a revision conflict, read the status again and ask the user
to confirm the new state. After the user confirms, call
`xnobrain_integration_status` again and report the new `enabled` state. Do not
claim the change from the request alone.

Never edit toolset configuration with the terminal or config files.
