# Toolsets

`status.toolsets.items` lists the agent's toolsets with `name`, `enabled`,
`mutable`, and `available`.

- Toolsets are separate from channels, plugins, and the social-tools owner
  switch. Never treat one as the other.
- `mutable: false` means the runtime or a plugin manages the toolset; the user
  cannot change it here.
- `available: false` means it cannot be enabled right now.

## Changing a toolset today

Toolset changes happen on the agent Tools tab, not through chat tools. Tell the
user to open that tab and change the toolset there.
`status.actions.toolset_changes` carries the same instruction as data.

After the user changes it, call `xnobrain_integration_status` again and report
the new `enabled` state. Do not claim the change from the user's click alone.

Never edit toolset configuration with the terminal or config files.
