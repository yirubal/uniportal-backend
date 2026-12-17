# MCP Phase 2: staff resource workflow

Status: implemented behind MCP_STAFF_ENABLED=False; pending hosted verification and production approval.

## Staff experience

A staff member connects Uniportal to their assistant and signs in as themselves.
They can prepare an inbox PDF as a pending resource, select its courses, inspect
its details, then explicitly approve publication. Preparing or assigning a
resource never publishes it. The existing student API remains unchanged.

Identity decision: use existing Uniportal Django admin accounts. Staff authorize
MCP access through the existing admin sign-in; no external identity provider.

## Scope

- OAuth-authenticated staff access to catalogue tools and resource preparation.
- Create a pending resource from an existing inbox file.
- Assign an explicit set of course codes to a pending resource.
- Request publication or rejection, with a separate human approval step.
- Record the authenticated staff actor and every successful mutation.
- No deletion tools, AI extraction, exam generation or activation in this release.

## Authorization

Use maintained OAuth infrastructure rather than implementing token issuance by
hand. Django OAuth Toolkit 3.4.2 implements OAuth for the existing Django staff identities.
Implement authorization-code flow with S256 PKCE, exact redirect validation,
resource-bound access tokens, expiry, revocation, and discovery metadata required
by MCP. Consent must describe the requested access. No password grant.

Require an active staff account, OAuth scopes, and corresponding Django model
permissions on every call. Separate read, prepare, and publish privileges.
Introduce an explicit publication permission instead of treating is_staff alone
as permission to publish. Tools/list must reflect effective permissions, and
handlers must enforce them independently. Revoked staff access must take effect
without waiting for access-token expiry.

Legacy shared-token requests remain read-only during migration; they must never
advertise or execute write tools. OAuth uses a stable token-free endpoint with
both slash formats accepted directly. Retiring the legacy endpoint is a separate
rollout decision after client sign-in is verified.

## Resource mutations

Prepare from inbox: validate title, file type, access level and all course codes;
lock the inbox row; reject missing files; reuse the existing file reference and
stored extracted text; create Resource(status=pending); bind assigned_resource.
Never trigger OCR or AI. Do not delete or clear storage objects.

Assignment: replace the course set explicitly on a pending resource. Reject
unknown course codes and stale versions atomically. Do not silently modify
published content through a draft-preparation tool.

Publication: return an expiring staff review link showing the exact resource and
requested action. A logged-in authorized human approves with a CSRF-protected
POST. The assistant cannot approve its own request by passing confirm=true.
Bind approval to the actor, resource, action and current content revision; reject
expired, replayed or stale approvals. Rejection follows the same review path.

## Transactions, retries and audit

Require a client request ID for each mutation. Store a unique actor/operation/key
record and normalized argument hash transactionally with the result. Identical
retries return that result; changed arguments with the same key are rejected.
Use database row locks and constraints to handle concurrent preparation,
assignment and approval. A failed operation must leave no partial resource,
course assignment or audit success record.

Audit records include channel=mcp, authenticated actor, operation, target,
request ID, timestamp and relevant before/after values. Keep tokens, signed URLs
and full extracted document text out of audit records and application logs.

## Verification and rollout

Test OAuth discovery and PKCE, expiry/revocation, resource audience, staff and
permission boundaries, shared-token write denial, malformed inputs, duplicate
and concurrent requests, transactional rollback, stale approval, CSRF, audit
attribution, and existing read-only client compatibility. Run full SQLite,
PostgreSQL and production-container checks.

Ship as a separate PR with reviewed migrations. Live write QA requires an agreed
test inbox document and staff account; never publish existing material as a smoke
test. Verify sign-in from Doxa Code and Claude, pending creation, course assignment,
human approval and student visibility. Production rollout needs explicit approval.

References:
- https://modelcontextprotocol.io/specification/2025-11-25/basic/authorization
- https://django-oauth-toolkit.readthedocs.io/en/latest/

## Configuration and connection

`MCP_STAFF_ENABLED` defaults to false. After migrations and staff permissions are
reviewed, configure `MCP_PUBLIC_ORIGIN` to the public HTTPS origin (no path) and
set `MCP_STAFF_ENABLED=True`. This is a separate production approval step.
`MCP_ALLOWED_ORIGINS` optionally lists trusted browser Origin headers; requests
with an Origin not in this list are rejected. Server-to-server clients do not
need an Origin header. Do not replace the student API authentication settings.

OAuth endpoint: `https://<host>/mcp-staff` (final slash also accepted). Select
OAuth sign-in in the client. Authorization uses `/admin/login/` and a consent
page. Redirects require HTTPS, except HTTP callbacks to the loopback IP literals
127.0.0.1 and ::1 for native clients such as Doxa Code. Public clients use S256 PKCE. Dynamic client
registration is rate limited; registration alone grants no staff or data access.
Test each intended client's callback before activation.

Staff need `mcp:read` on their token. Reading the complete existing tool catalogue
also requires view permissions on resources, inbox, courses, departments, exam
papers, questions and chapters. `review_resource(resource_id)` is available with
resource view permission and returns a revision needed for mutations.

- `prepare_resource(request_id, inbox_id, title, file_type, access_level,
  course_codes)` needs `mcp:prepare`, add_resource and change_fileinbox permissions.
- `assign_resource(request_id, resource_id, revision, course_codes)` needs
  `mcp:prepare` and change_resource.
- `request_resource_status(request_id, resource_id, revision, status)` needs
  `mcp:publish`, change_resource and the new `mcp.publish_resource` permission.
  Status is published or rejected. The result is a 15-minute browser review URL,
  not publication. The same staff actor must approve in their authenticated
  browser. A CSRF token and unchanged revision are required. GET never changes
  status; successful POST consumes the approval.

Request IDs are UUIDs. Reuse an ID only to retry an identical operation. A changed
resource requires a fresh revision and new request ID. Legacy shared-token URLs
cannot access these mutations, even when used with a staff browser session.
Audit receipts and approval records are visible read-only in admin.

Existing read-only production remains unchanged until this feature is explicitly
activated. Acceptance requires a staff member to sign in from both intended
clients and approve a synthetic pending document through the browser; automated
unit tests do not establish that human/client acceptance.
