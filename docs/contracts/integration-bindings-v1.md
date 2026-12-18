# Integration binding compatibility

The trusted agent plugin inventory advertises `integration_ops_version: 3`.
Native provider PUT and catalog install accept `connection_revision` for a
credential ID. A positive integer pins that ID. A stored version cannot be
omitted or lowered by a writer. Repeating the same target leaves the resource
revision unchanged. A changed catalog recipe can advance the resource revision
even if the credential did not change. A legacy binding without a revision is
unverified until Control supplies a trusted revision for the same identity.

Only send the extra direct-write CAS fields to a Runtime reporting
`binding_cas_version: 1`. Replacing an existing ID requires the current
`expected_revision` of the resource, `expected_connection_id` and the existing
`expected_connection_revision` if versioned. The new ID has its own counter.
A catalog replacement reinstalls the proxy configuration and metadata.
Reconnect can refresh the same enabled ID only. A stale binding returns
409 `runtime_binding_conflict`. Invalid revisions return 422.

## Custom MCP

An inventory with `custom_mcp_binding_version: 1` includes `connection_id`
and `connection_revision` on each trusted `custom_mcp_servers` row. Empty ID
means verified unbound. A null revision with a nonempty ID means legacy.
Only callers already authorized to manage the profile can use this inventory.

Control freezes the negotiated version in the operation body. With version 1,
create requires an absent server, `expected_revision: 0`, and either a plain
server URL or both `server.xnobrain_connection_id` and
`server.xnobrain_connection_revision`. Enable, detach and remove require the
current binding pin or an explicit empty ID for a proven unbound server.
Disable remains available without proof. Disable and detach keep the binding.
Remove drops it. Requests without this capability retain legacy admission and
any supplied comparisons still apply.

The applying journal retains the request digest, target configuration digest
and binding. The atomic metadata write stores the resource revision, credential
revision and last operation digest together. Missing proof after a configuration
write leaves the receipt pending with 503 `integration_operation_pending`.
Control must retain that operation and reconcile the original receipt.
Never infer success from a name or rerun a create with a fresh operation ID.
Stop managed creates and rebinds on compatibility loss. Preserve versioned
state and journal entries while rolling forward. Do not restore a writer that
can discard a stored revision.

## Disable confirmation

An explicit native or catalog disable operation pinned to a positive resource
revision consumes that revision even when the existing target is already off.
This prevents a delayed enable at the same revision from taking effect after
acknowledgment. Repeat the same operation ID and body to read its receipt.
