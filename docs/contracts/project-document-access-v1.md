# Project Document Access Contract (`project-document-access-v1`)

Status: R3 v2 `authorize-read` client, fail-closed enforcement, and Control internal content transport (`internal/v2/projectcontent` + Runtime `ControlProjectDocumentContentTransport`) implemented; **do NOT advertise `project_document_read_policy_v1` capability** until D0 mounts the K4 + content transport routes on the Control app and R2 runner integration is proven end-to-end.
Owners: R3 (`xnobrain-runtime`), K4 (`xnobrain-control`), R2 (`xnobrain-runtime` workflow/task runner).

## 1. Purpose

Implements OpenSpec `coordinate-dashboard-delivery` Contract 03 (`03-projects-documents-k3-k4-r3.md`) and `complete-dashboard-projects` requirements **PA-04** and **PA-05**:

- Enforce live Control v2 `authorize-read` checks before every document search, metadata lookup, download, citation verification, cache/index hit, and retry.
- Support all three D0 execution kinds: `brain_task`, `workflow_run_manual`, and `workflow_run_schedule`.
- Keep the **authorization decision endpoint** strictly distinct from **content/search/download retrieval**:
  - Permission (`decision: "allow"`) is NEVER treated as document content or a download URL.
  - Content/metadata/download retrieval travels over a dedicated Control internal v2 content transport (`internal/v2/projectcontent`) that re-runs trusted execution verification and live K4 `authorize-read` on every request and opens exact pinned versions via `OrganizationService.OpenFileContent` under the verified effective user.
  - When no `ProjectDocumentContentTransport` is configured or wired, R3 still blocks `search`, `read`, and `authorize_download` fail-closed (`project_document_content_transport_unsupported`, `step_blocked: true`) after running live `authorize-read`.
- Verify exact `(file_id, version_id)` pairs, including multiple versions of the same `file_id` (partitioned into collision-free `authorize-read` requests), and deny on any `file_id` or `version_id` mismatch.
- Fail closed (`document_access_verification_failed`, `step_blocked: true`) on Control `5xx`, timeout, missing `organization_id`/`project_id`/`effective_user_id`, missing trusted credentials, or bearer token echo.
- Never leak forbidden file names, hidden counts, snippets, download links, or raw upstream errors.
- Read policy never grants write, external send, or approval rights.

## 2. R3-Owned Modules

- `xnobrain/models/project_documents.py` — Pydantic v2 models (`ProjectDocumentContext`, `ExecutionTrigger` / `ExecutionKind`, `DocumentReadAction`, `DocumentAccessSource`, `AuthorizedDocumentItem`, `AuthorizeReadDecision`, `DocumentDenyCode`, `DocumentAccessError`, tool request/response models).
- `xnobrain/integrations/project_document_access.py` — `ProjectDocumentPolicyClient` (decision-only), `ProjectDocumentContentTransport` (separate content retrieval protocol), `ControlProjectDocumentClient` (D0 v2 `authorize-read` HTTP client), `project_document_scope`, and `ReverifiedDocumentCache`.
- `xnobrain/integrations/project_document_policy.py` — `ProjectDocumentPolicyEnforcer` (live `authorize-read` gating, exact `(file_id, version_id)` verification, multi-version batching, mismatch denial, fail-closed unsupported-transport blocking, live cache/index re-verification, citation disambiguation, metadata-only audit logging, read-only guard).
- `xnobrain/services/project_documents.py` — `ProjectDocumentAccessService` service-layer facade over `ProjectDocumentPolicyEnforcer`.
- `xnobrain/integrations/project_document_tools.py` — Hermes read-only tools (`project_document_search`, `project_document_read`, `project_document_download`, `project_document_cite`) and stable R2 `bind_run(...)` hook.

## 3. Hook Specification for R2 (Stable Interface)

R2 MUST NOT read project documents or expose project document tools outside `bind_run(...)`.

1. **Build `ProjectDocumentContext` from Control-verified run metadata** (never from model arguments or browser-controlled fields):
   - Required fields: `organization_id`, `project_id`, `agent_id`, `trigger` (`brain_task` | `workflow_run_manual` | `workflow_run_schedule`), `run_id`, `session_id`.
   - For `brain_task` and `workflow_run_manual`: `actor_user_id` is required and must not be a scheduler/system account.
   - For `workflow_run_schedule`: `actor_user_id` may be `None`; `delegator_user_id` is required and must not be a scheduler/system account.
   - Trusted credentials: either per-run `read_grant` on `ProjectDocumentContext`, or Runtime's configured `RUNTIME_INTERNAL_SERVICE_TOKEN` + `RUNTIME_WORKSPACE_ID`.
2. **Wrap every step and retry with `project_document_tools.bind_run(...)`**:
   ```python
   from xnobrain.integrations.project_document_tools import bind_run, tool_schemas

   with bind_run(step_context, cache=run_cache) as doc_service:
       # Attach tool_schemas() to the Hermes run for this bound session.
       ...
   ```
   `bind_run` accepts optional `client=` and `content_transport=` keyword arguments. When `content_transport` is omitted and Control is configured (`RUNTIME_CONTROL_URL` or a configured `ControlProjectDocumentClient`), `bind_run` wires `ControlProjectDocumentContentTransport` by default; otherwise it remains `None` and blocks content operations fail-closed.
3. **Advance context on steps and retries**:
   - Next step: `step_ctx = base_ctx.for_step("step-2")`
   - Retry attempt: `retry_ctx = step_ctx.for_retry(attempt=2)`
4. **Verify citations before emitting or reusing step output**:
   ```python
   citations = await doc_service.verify_citations(step_ctx, references=cited_refs)
   ```
   - Multi-version citations for the same `file_id` are verified explicitly and preserve distinct `(file_id, version_id, source, pinned)` entries (`project_pin`, `selected_folder`, `team_library`).
5. **Handle `DocumentAccessError` with `step_blocked=True`**:
   - When `error.step_blocked` is `True` (e.g. `document_access_verification_failed`, `project_document_delegation_unverified`, `project_document_project_archived`, `project_document_content_transport_unsupported`), mark the dependent step as blocked rather than retrying with broader credentials or falling back to a scheduler account.

## 4. Contract Specification for K4 (Control Internal v2 `authorize-read`)

Endpoint: `POST ${RUNTIME_CONTROL_URL}/xnobrain/api/control/internal/v2/organizations/{org_id}/projects/{project_id}/authorize-read`

- Headers:
  - `Authorization: Bearer <read_grant | RUNTIME_INTERNAL_SERVICE_TOKEN>` (never in JSON body)
  - `X-XNOBrain-Workspace-ID: <workspace_id>` (when configured; required with internal service token)
  - `Accept: application/json`
  - `X-XNOBrain-Contract-Version: project-document-access-v1`
- Request payload:
  ```json
  {
    "execution_kind": "brain_task | workflow_run_manual | workflow_run_schedule",
    "organization_id": "org_acme",
    "project_id": "prj_q4",
    "actor_user_id": "u_an | null",
    "delegator_user_id": "u_an",
    "agent_id": "agt_personal_09",
    "run_id": "run_8",
    "action": "search | metadata | download | cite",
    "requested_file_ids": ["file_pinned_1", "file_secret_2"],
    "requested_version_ids": { "file_pinned_1": "ver_1" }
  }
  ```
- Response (`200 OK`, bare or wrapped in `{"data": ...}`):
  ```json
  {
    "decision": "allow | deny",
    "policy_revision": 4,
    "reason": null,
    "allowed_items": [
      { "file_id": "file_pinned_1", "version_id": "ver_1", "source": "project_pin", "pinned": true }
    ]
  }
  ```
- Error / denial mapping (fail-closed):
  - `decision == "deny"` with `reason` in `{"delegator_revoked", "delegation_unverified", "delegation_revoked", "delegation_expired"}` -> `project_document_delegation_unverified` (`step_blocked: true`)
  - `decision == "deny"` with `reason == "project_archived"` -> `project_document_project_archived` (`step_blocked: true`)
  - `decision == "deny"` (other reason) or `403`/`404`/`410` -> `project_document_access_denied` (`step_blocked: false`, indistinguishable to prevent ID probing)
  - `5xx`, timeout, network error, missing trusted credentials, malformed envelope, or bearer token echo -> `document_access_verification_failed` (`step_blocked: true`)

## 5. Contract Specification for Control Internal Content Transport (`internal/v2/projectcontent`)

All content transport endpoints live under the same private Control internal v2 namespace as K4 `authorize-read`:

Base prefix: `${RUNTIME_CONTROL_URL}/xnobrain/api/control/internal/v2/organizations/{org_id}/projects/{project_id}`

### 5.1 Authentication, Verification & Security Invariants

- **Required Headers**:
  - `Authorization: Bearer <read_grant | RUNTIME_INTERNAL_SERVICE_TOKEN>` (NEVER in JSON body, query string, or returned URLs)
  - `X-XNOBrain-Workspace-ID: <workspace_id>` (optional with signed `read_grant`, required with workspace runtime token)
  - `X-XNOBrain-Contract-Version: project-document-access-v1`
- **Server-Side Verification Per Request**:
  - Every endpoint validates strict JSON (`DisallowUnknownFields`), rejects route vs body `organization_id`/`project_id` mismatches, verifies the bearer credential through K4's `projectaccess.ExecutionVerifier`, and executes live K4 `AuthorizeInternalRead` before touching Kho files.
  - Control NEVER trusts supplied `actor_user_id`, `delegator_user_id`, or untrusted grant fields; all `OrganizationService` calls (`GetFile`, `ListFileVersions`, `OpenFileContent`) run as `identity.Subject{UserID: verified.EffectiveUserID}` with the exact K4-authorized `(file_id, version_id)`.
  - Revocation (removed member, archived project, narrowed ACL, revoked delegation, policy change) blocks immediately on the next request.
  - No unscoped object-storage presigned URLs, no secrets in URLs or logs, no hidden counts, and no forbidden file names in errors or responses.
  - Every response sets `Cache-Control: private, no-store`.

### 5.2 Endpoints

1. **Bounded Metadata Search**: `POST .../documents/search`
   - Request JSON:
     ```json
     {
       "execution_kind": "brain_task | workflow_run_manual | workflow_run_schedule",
       "organization_id": "org_acme",
       "project_id": "prj_q4",
       "actor_user_id": "u_an | null",
       "delegator_user_id": "u_an",
       "agent_id": "agt_personal_09",
       "run_id": "run_8",
       "query": "revenue",
       "limit": 20,
       "cursor": ""
     }
     ```
   - Runs K4 `AuthorizeInternalRead(action="search")`, resolves live metadata for each allowed `(file_id, version_id)` via `OrganizationService.GetFile` + `ListFileVersions` (never reads unrequested file bodies), filters by case-insensitive substring match against safe metadata, sorts deterministically by `(file_id, version_id)`, and paginates (`limit` clamped to `[1, 100]`, default `20`).
   - Response (`200 OK`, wrapped in Control `{success, data, message, status_code}`):
     ```json
     {
       "policy_revision": 4,
       "items": [
         {
           "file_id": "fil_1",
           "version_id": "fver_1",
           "title": "Q4 Plan.md",
           "source": "project_pin",
           "pinned": true,
           "folder_id": "fld_1",
           "library_scope": "team",
           "team_id": "team_sales",
           "media_type": "text/markdown",
           "size_bytes": 128,
           "snippet": "",
           "updated_at": "2026-12-14T00:00:00Z"
         }
       ],
       "next_cursor": ""
     }
     ```

2. **Bounded Metadata or Text Content Read**: `POST .../documents/read`
   - Request JSON: execution fields + `"file_id"`, `"version_id"` (exact pinned version required), `"include_content": true | false`.
   - Runs K4 `AuthorizeInternalRead(action="download" if include_content else "metadata")` for exact `(file_id, version_id)`.
   - When `include_content == false`: returns metadata only without calling `OpenFileContent`.
   - When `include_content == true`: calls `OrganizationService.OpenFileContent(ctx, verifiedSubject, orgID, fileID, versionID)`, enforces bounded read size (default `2 MiB`, `413 document_content_too_large` if exceeded), validates UTF-8 (`415 document_content_not_textual` for binary blobs), closes `Body`, and returns `file_id`, `version_id`, `title`, `source`, `pinned`, `folder_id`, `library_scope`, `team_id`, `mime_type`, `size_bytes`, `content`, `policy_revision`.

3. **Scoped Download Reference**: `POST .../documents/download-grant`
   - Request JSON: execution fields + `"file_id"`, `"version_id"`.
   - Runs K4 `AuthorizeInternalRead(action="download")` and confirms live file/version readability.
   - Returns `file_id`, `version_id`, `source`, `pinned`, `download_url`, `expires_at`, `policy_revision`, where `download_url` is a **strictly Control-scoped relative path**:
     `/xnobrain/api/control/internal/v2/organizations/{org_id}/projects/{project_id}/documents/{file_id}/versions/{version_id}/download`
     (never an unscoped presigned URL, never contains tokens/secrets).

4. **Bounded Binary Download**: `POST .../documents/download` and `POST .../documents/{file_id}/versions/{version_id}/download`
   - Request JSON: execution fields + `"file_id"`, `"version_id"` (must match path params when parameterized route is used).
   - Re-runs `ExecutionVerifier` + K4 `AuthorizeInternalRead(action="download")` live and streams bounded bytes (`<= 8 MiB` default, `413` if exceeded) via `OrganizationService.OpenFileContent` under `verifiedSubject` and exact `version_id`.
   - Response headers: `Content-Type`, `Content-Disposition: attachment; filename*=UTF-8''...`, `Cache-Control: private, no-store`, `X-Content-Type-Options: nosniff`, `Content-Security-Policy: sandbox`, `X-XNOBrain-File-ID`, `X-XNOBrain-Version-ID`, `X-XNOBrain-Policy-Revision`, `X-XNOBrain-Access-Source`.

### 5.3 Error Status Mapping (Fail-Closed)

- `400 validation_failed` — invalid JSON, unknown fields, missing/invalid IDs, path/body mismatch.
- `401 unauthorized` — missing/invalid bearer credential or expired signed grant.
- `403 delegator_revoked` / `403 delegation_unverified` — revoked/unverified delegation -> R3 `project_document_delegation_unverified` (`step_blocked: true`).
- `403 project_archived` — archived project -> R3 `project_document_project_archived` (`step_blocked: true`).
- `403 access_denied` — policy denial, Kho ACL denial, version mismatch, or missing file (indistinguishable to prevent ID probing).
- `413 document_content_too_large` — content exceeds bounded read/download limit -> R3 `project_document_response_too_large`.
- `415 document_content_not_textual` — non-UTF-8 binary requested through JSON `read` -> R3 `project_document_invalid_request`.
- `503 authorization_service_unavailable` — Control store/storage/verifier unavailable -> R3 `document_access_verification_failed` (`step_blocked: true`, `retryable: true`).

## 6. Remaining Integration Hooks (Before Advertising `project_document_read_policy_v1`)

1. **D0 Control route mounting (`xnobrain-control`)**: Mount K4 `projectaccess.Handler.RegisterInternalRoutes(app)` and `projectcontent.Handler.RegisterInternalRoutes(app)` using the shared `projectaccess.ExecutionVerifier`, `*projectaccess.Service`, and `*organizationservice.OrganizationService`.
2. **R2 runner wiring (`xnobrain-runtime`)**: Bind `project_document_tools.bind_run(...)` on project-scoped `brain_task`, `workflow_run_manual`, and `workflow_run_schedule` executions and pass Control-verified `ProjectDocumentContext`.
3. **End-to-end integrated proof**: Only after hooks 1-2 are wired and verified with cross-service integration tests should Runtime advertise `project_document_read_policy_v1` to unlock `selected_folders` and `team_library` in Control/UI.
