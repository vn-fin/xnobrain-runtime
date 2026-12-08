# Portable bundle format v1

Media type: `application/zip`. Extension: `.zip`. The bundle remains versioned
by `manifest.json`; it does not use a custom filename extension or media type.

## Layout

```text
manifest.json
checksums.json
profiles/<agent-id>/...
```

`manifest.json` contains format `xnobrain-bundle`, version `1`, source version, UTC creation time, export ID, selected agent records, included optional sections, required capabilities, and encryption metadata when applicable. `checksums.json` maps normalized relative paths to SHA-256 and size. Paths are UTF-8 forward-slash relative paths with no empty, dot, parent, absolute, drive-prefix, control, or duplicate case-folded components.

Optional `required_environment` lists environment-variable names needed by the
profile. `credentials_included` is always `false` for Community exports.

Every regular file beneath each selected named profile directory is included,
including conversations, logs, caches, databases, and temporary files. Secret
values are redacted in transit, and imported credential files are discarded in
favor of destination-installation credentials. Symlinks are not archive
members. The default/root profile excludes nested managed data roots so an
export cannot recursively capture sibling profiles or transfer staging data.

## Import rules

Inspect before extraction. Enforce compressed bytes, expanded bytes, file count,
per-file bytes, and path depth. Absolute expansion limits are used instead of a
per-file compression-ratio limit because valid profile logs, sparse databases,
and caches may be extremely compressible. Verify every checksum and reject
unlisted payloads. Unsupported major versions fail; compatible minor additions
are ignored unless declared required.

Full profile bundles allow at most **100,000 files**, including `manifest.json`,
`checksums.json`, and team files. Community snapshots retain their **20,000-file**
limit. Directory entries do not count. Exports enforce the same archive-directory
checks as imports, so an export cannot succeed with a file count, path collision,
or size that the receiving importer rejects. Count errors report the actual count
and limit; duplicate and case-colliding paths have a separate error message.

Other bounds remain: 2 GiB compressed, 8 GiB expanded, 512 MiB per file,
32 path components, 4 MiB manifest, and 16 MiB checksum inventory. Every payload
checksum is still verified. Large bundles require a Runtime with the 100,000-file
limit at the destination; older Runtimes still reject bundles over 20,000 files.

Apply uses staging and atomic publish. Ownership and conflicting IDs are remapped consistently, crons are paused, persistent approvals reset, providers disconnected, and custom executable content quarantined. An import report lists every transformation and warning.

An imported profile keeps the recipe record of each managed catalog MCP install
(catalog ID, server name, endpoint mode, recipe revision), but never its
endpoint, headers or Control connection: an archive must not choose where the
agent connects. Each install comes back installed but disabled
(`auth_configured: false`) and is listed as `disabled`; enabling it from the
Library or the Brain connect card re-resolves the endpoint from Control's
catalog recipe, exactly like a fresh install. The channel owner binding is not
portable either; an imported profile drops a binding that names another agent
so the normal connect flow binds it to the importing owner.

Imported profiles discard archive credentials and authentication files. The
server copies authentication and provider connection material from its default
profile, then accepts values only for environment names reported missing by
the dry run. Existing default-profile secret values cannot be read or
overwritten through the import API.

## Chunk transfer API

Large and small archives use the same fixed-size part protocol:

1. `POST /xnobrain/api/runtime/v1/bundles/exports` prepares a file-backed export and returns an
   export ID, filename, SHA-256, byte size, chunk size, and part count.
2. `GET /xnobrain/api/runtime/v1/bundles/exports/{id}/parts/{part}` downloads one part.
3. `DELETE /xnobrain/api/runtime/v1/bundles/exports/{id}` removes the transfer.
4. `POST /xnobrain/api/runtime/v1/bundles/uploads` starts an upload with filename and byte size.
5. `PUT /xnobrain/api/runtime/v1/bundles/uploads/{id}/parts/{part}` uploads one exact-size
   binary part. Parts are idempotently replaceable and may arrive out of order.
6. `POST /xnobrain/api/runtime/v1/bundles/uploads/{id}/complete` verifies and merges all parts,
   validates that every declared profile has a parseable Hermes `config.yaml`,
   and returns its dry-run report. Invalid profile directories are rejected
   before profile creation.
7. `POST /xnobrain/api/runtime/v1/bundles/uploads/{id}/apply` atomically publishes the import;
   its optional `environment` object may fill only names reported missing.

The older whole-body endpoints remain v1 compatibility surfaces. Interactive
clients use the part protocol so neither HTTP uploads nor downloads require a
single multi-gigabyte request.

Golden valid and malicious fixtures live with contract tests and are consumed by both repositories.

## Reviewed example profiles

Control may retain an immutable ZIP as a platform-wide example. The ZIP keeps
the ordinary bundle-v1 format, including `export_id`, manifest and checksums.
No separate exporter or dynamic generation format is introduced.

Publication requires exactly one dedicated named profile, no teams, no default/
root/Big Brother identity, and no credentials marker. Examples have no fixed
compressed, expanded or per-file byte ceiling, and retain the 10,000-file bound.
Upload purpose `profile-example` is persisted through completion and durable
import tasks, including recovery. Admission reserves twice the ZIP size; archive
validation and extraction require free disk for twice the actual expanded size,
with a 256 MiB margin. Ordinary bundles retain their existing byte limits.
Existing metadata bounds, traversal, symlink, integrity,
configuration and capability checks apply; encrypted entries are rejected.

Allowed root files are `config.yaml`, `agent.json`, `AGENTS.md`, `SOUL.md` and
`SYSTEM.md`; content directories are `prompts`, `skills`, and `workspace`. Skills
must contain their own `SKILL.md`, including skills nested in category folders
(for example `skills/research/forecast/SKILL.md`). Validation reports their paths
relative to `skills/`. Every skill asset must be inside a discovered skill;
category metadata and unrelated sibling files are not included. Private paths,
databases other than the profile-root `state.db`, logs, caches, credential files,
USER/MEMORY files and ownership receipts are rejected. A profile-root `state.db`
may carry conversation sessions and messages. Validation checks its integrity,
rejects nonempty auxiliary runtime tables, orphaned messages, and recognizable
credential patterns in the history. Validation reports the conversation and
message counts. On import, publisher routing and owner fields are cleared while
the conversation content remains visible under the participant's new profile ID.
`agent.json` allows only portable name/title/description fields. Known credential
settings must be empty, redacted or environment references such as `${API_KEY}`.
Free-form content still requires the publisher's explicit review.

Validation never creates a profile. A participant import uses the existing
completed-upload task API, fresh profile IDs, quarantine, approval resets, job
pausing and setup notices. Replacing or withdrawing the source changes no copy.
