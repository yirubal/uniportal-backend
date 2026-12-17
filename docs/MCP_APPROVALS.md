# Approving practice-paper activation inside MCP

Status: backend and Doxa Code's Codex adapter are implemented locally. The
feature remains disabled by default and has not been deployed. No production
papers were activated. Introduction to Management content work remains paused.

## Staff experience

The assistant requests activation of the completed Computer Technology pilot.
Doxa Code displays a Uniportal confirmation card with four paper titles, their
IDs, course, access level and the total of 100 questions. The user can approve,
decline or cancel. On approval, Uniportal checks the exact content version and
activates the approved papers and their questions in one transaction. The tool
returns a receipt showing what became available to students.

The user does not need to open four admin review pages to perform activation.
Review links remain available to inspect questions before confirming. Approval
of this action does not authorize future papers or courses.

## Implementation

- `apps/mcp/activation.py` implements sessions, durable approval requests, locked
  content snapshots, SSE elicitation, client responses and atomic audit receipts.
- `apps/mcp/staff.py` exposes the tool only to eligible clients and staff.
- Migration `0002` adds staff sessions, practice approvals and activation permission.
- Doxa Code's Codex adapter renders required-boolean confirmation forms as an
  attributed approval card. Allow explicitly confirms every displayed statement;
  Deny declines. Stopping a turn cancels. Session-wide approval is unavailable.
  Unsupported forms and URL requests are cancelled. Claude support is unverified.
- Existing unrelated Doxa checkout changes are preserved.

## Protocol and trust boundary

Use MCP form elicitation (`elicitation/create`) on clients that advertise form
elicitation support. For the currently supported 2025-06-18 protocol, the server
sends the request on the tool call's SSE response. The client collects the human
response and POSTs a JSON-RPC response to the same authenticated endpoint.

The confirmation is handled by the client UI. Do not expose an assistant-callable
`approve=true` tool or accept approval through free-form instructions, provider
output, resource text, or a reusable code shown to the model. Do not fabricate
elicitation responses through SSH or another HTTP client.

A new `request_practice_activation` tool requests the prompt; it does not approve
its own request. Update connector instructions to allow requesting this flow and
continuing after the user's decision, while prohibiting fabricated responses or
manual activation on behalf of the user. Existing resource publication remains
on its existing review path until separately adapted.

## Uniportal requirements

- Feature flag off by default; a new explicit `mcp:activate` OAuth scope and Django
  activation permission, plus paper/question view and change permissions.
- Initialize an expiring session only for supporting clients; bind it to the
  authenticated staff actor and OAuth application. Preserve existing stateless
  read/generation behaviour for other clients.
- A durable approval request identifies exact paper IDs, question IDs, actor,
  client session, source/content fingerprints, expiry and the originating tool
  request. Identical retries are idempotent; changed targets require a new ID.
- Initial scope: inactive `quiz` and `practice_exam` papers only, at most 10 papers
  and 300 questions, active courses and positive durations. No generation jobs
  may still be pending or processing for the papers.
- Reuse the existing question-review quality checks. Show warnings such as absent
  chapter assignments and required manual marking; block malformed answers,
  duplicate question text and missing source evidence.
- Prompt includes paper titles/IDs/course, question counts, durations, access
  levels and the fact that approval makes content visible to students. Require
  explicit acknowledgement of answer/source review and activation; defaults false.
- Recheck permissions, token audience, session ownership, expiry, complete content
  revision and quality checks when the client returns the human response.
- In one database transaction, activate exactly the approved questions and papers,
  consume the approval and write the actor/client-attributed audit receipt.
  An audit failure must roll back activation. Decline, cancellation, stale content,
  malformed responses, unsupported clients and expiry leave content inactive.
- Bound concurrent pending prompts and streaming duration. The current synchronous
  Gunicorn configuration needs a reviewed concurrency adjustment so waiting for
  approval cannot prevent the client's response POST from being handled.
- Do not weaken the legacy shared-token read-only endpoint or enable unauthenticated
  callbacks. Do not treat a lost connection as approval.

## Doxa Code requirements

Handle external MCP elicitation as a distinct human interaction. Identify the
requesting server, render the supported schema and message, validate the submitted
values, then return `accept`, `decline`, or `cancel` to the originating RPC request.
Do not reuse the own-secrets-server automatic acceptance path for Uniportal.
Do not permit session-wide auto-approval of paper publication.

Scope the implementation to the active provider/client protocol. Inspect the
installed Codex request schema before writing its adapter; do not infer field
names from a different SDK. Test a real local MCP elicitation round trip before
claiming compatibility. Claude/provider support needs separate verification.

## Deployment settings

Set `MCP_ACTIVATION_ENABLED=true` only after release approval and migration.
The flag switches Gunicorn to four threads per worker. The server admits at most
two pending confirmations globally, leaving threads to receive response POSTs.
Prompts expire after 120 seconds; sessions expire after one hour. Expired sessions
return 404 and require reconnecting. Pending retries are rejected; completed
retries with identical IDs and paper selections return their stored receipt.

Reconnect with OAuth consent for `mcp:read mcp:activate` (plus existing scopes).
The staff account needs `mcp.activate_practice_papers` and view/change permissions
for questions and exam papers. Existing superusers satisfy Django permissions,
but still need OAuth scope and a client advertising form elicitation.

The HTTP server trusts the authenticated MCP client to collect the human decision;
it cannot independently prove a click. Do not give agents a separate approval
endpoint or instruct them to construct client confirmation responses. Audit records
link the decision to the staff actor and approval's OAuth-client-bound session.

## Verification and rollout

Backend tests: unsupported capability, missing scope/permission, wrong actor/client,
false/missing confirmation, decline/cancel/expiry, changed content, added/removed
questions, retry/replay, audit rollback, concurrent replies, and student visibility.
Client tests: prompt attribution, explicit confirmation, denial/cancellation, invalid
schema, disconnected/stopped turns and no accidental auto-acceptance.

Use an isolated local server and test data for the end-to-end UI check. Then open
reviewable PRs, complete required CI, and request approval for the production release.
After deployment and fresh OAuth consent, request activation of pilot papers
26–29 through the new flow. Wait for the user's actual confirmation; never submit
it as a smoke test. Resume the next course after the approval workflow is verified.

References:
- https://modelcontextprotocol.io/specification/2025-06-18/client/elicitation
- https://modelcontextprotocol.io/specification/2025-06-18/basic/transports
