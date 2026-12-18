# MCP connector (read-only, Phase 1)

## What it is

A read-only connector that lets Claude look up the academic catalogue on
UniPortal: courses, resources, exam papers and their questions, chapters, and the
file inbox. Claude can also ask for a short-lived download link for a resource.

For example, a staff member can ask Claude, "What exam papers exist for CS101,
and which questions in the 2022 final are on loops?" Claude calls the tools
below, reads the stored data, and answers. It cannot change anything.

Technically, this is a [Model Context Protocol](https://modelcontextprotocol.io)
server using the Streamable HTTP transport in stateless JSON mode. It is a plain
Django view in `apps/mcp/`, not a separate framework, so it runs on the existing
sync Gunicorn workers.

Phase 1 is strictly read-only. Nothing in this endpoint writes to the database,
runs OCR or Gemini, or streams file bytes through Django.

## Environment variables

| Variable | Default | Purpose |
|---|---|---|
| `MCP_TOKEN` | unset | Secret that authenticates the connector. Use 48+ random characters. If unset, or shorter than 48 characters, the endpoint returns 404 and the feature is off. |
| `MCP_RATE_LIMIT_PER_MINUTE` | `120` | Maximum JSON-RPC POST requests per token per minute. |

Generate a token with, for example, `python -c "import secrets; print(secrets.token_urlsafe(48))"`.
Set it only in the host's secret store (Railway variables). Never commit it.

## Endpoint

```
POST https://<host>/mcp/<MCP_TOKEN>/
```

Both `/mcp/<MCP_TOKEN>/` and `/mcp/<MCP_TOKEN>` accept POST directly, without
redirecting. This preserves the JSON-RPC request when a connector removes the
trailing slash.

The token can also be sent as `Authorization: Bearer <MCP_TOKEN>` with the URL
`https://<host>/mcp/bearer/` (or without the final slash).

- `POST` only. `GET` and `DELETE` return 405 for an authorised caller.
- The body is one JSON-RPC 2.0 message. Batches are rejected.
- Notifications (no `id`) return `202` with an empty body.
- A wrong or missing token returns `404` with an empty body, so the endpoint is
  not revealed to outsiders.
- Responses are `application/json`. There are no sessions and no SSE streams.

Supported methods: `initialize`, `ping`, `tools/list`, `tools/call`. Any other
method returns JSON-RPC error `-32601`.

Tool failures (bad input, record not found) return a normal result with
`isError: true` and a readable message. An unknown tool name is a JSON-RPC error
`-32602`.

## Tools

All tools are annotated `readOnlyHint: true`. List tools accept `page`
(default 1) and `per_page` (default 20, maximum 50).

| Tool | Arguments | Returns |
|---|---|---|
| `list_departments` | `page`, `per_page` | Active departments: id, name, level |
| `list_courses` | `department_id`, `year`, `period`, `query` | Active courses with their placements (department, program, year, period). `department_id`, `year` and `period` match the same placement. |
| `get_course` | `code` | Course details, placements, and counts: published resources, active chapters, active exam papers, active questions |
| `list_resources` | `course_code`, `status` (default `published`), `file_type` | Resource metadata with `has_text` and `text_length`. No text. |
| `get_resource_text` | `resource_id`, `offset` (0), `limit` (20000, max 20000) | A slice of the stored extracted text, with `total_length` and `next_offset` |
| `get_download_url` | `resource_id` | A signed Cloudflare R2 GET URL and its lifetime (`RESOURCE_LINK_TTL_SECONDS`, 15 minutes) |
| `search_resources` | `query`, `course_code`, `status` (default `published`) | Matches on title, original caption and extracted text, with a snippet of about 300 characters |
| `list_exam_papers` | `course_code` | Exam papers with `exam_type`, `year`, `duration_minutes`, active question count, `is_active` |
| `get_exam_paper` | `paper_id`, `include_answers` (default true) | Paper details and questions: options, chapter, difficulty, topic tags, and (if requested) `correct_option` and `explanation`. Inactive questions are included and flagged. |
| `list_chapters` | `course_code` | Chapters with number, title, active question count |
| `list_inbox` | `status` | File inbox rows: file name, status, `has_text`, `assigned_resource_id` |

Notes:

- Resource lookups by id (`get_resource_text`, `get_download_url`) do not filter by
  status, so staff can read pending items. `list_resources` and `search_resources`
  default to published items and accept `status` to change that.
- `get_download_url` works only when files are stored on Cloudflare R2
  (`USE_S3=True`). On local storage, the shared helper needs a student request,
  so the tool returns a clear error instead.
- Each call is logged to the `apps.mcp` logger with the tool name, a truncated
  argument summary, and duration. The token and the request path are never logged.

## Adding it to Claude

1. In Claude, open **Settings → Connectors → Add custom connector**.
2. Enter the URL `https://<host>/mcp/<MCP_TOKEN>/`, with your real host and token.
3. Save. Claude lists the eleven tools above.

Anyone with the URL can use the connector, so treat it like a password. If it
leaks, generate a new `MCP_TOKEN`, update the variable, and update the connector URL.

## Rate limit

Each token may send `MCP_RATE_LIMIT_PER_MINUTE` POST requests per minute
(fixed one-minute window). Over the limit, the endpoint returns `429` with JSON-RPC
error `-32001`. The counter uses the Django default cache, which is process-local
(the same approximation the general API throttles use). With two Gunicorn workers,
the effective limit can be up to twice the setting.

## Verifying

```bash
python manage.py test apps.mcp --settings=config.settings.test
```

The tests cover authentication (unset, short, wrong, correct, bearer), rate
limiting, the protocol methods, every tool's happy path and a not-found case, and
a check that no tool issues INSERT, UPDATE or DELETE statements.

## Phase 2 staff workflow

The opt-in staff resource workflow now has a separate OAuth endpoint and uses
existing Uniportal admin accounts. It remains disabled until reviewed and enabled.
See [Phase 2 setup and permissions](MCP_PHASE2.md). Legacy token endpoints remain
strictly read-only.

The remaining broader roadmap (not implemented by this staff-resource release):

- `publish_resource(inbox_id, course_codes, title, file_type, access_level)`:
  creates a `Resource` with status **pending**.
- `set_resource_status(id, published | rejected)`: the only way to publish.
- `assign_resource(resource_id, course_codes)`.
- `queue_question_extraction(inbox_id)`: queues Gemini extraction.
- `create_chapter`, `add_questions` (questions inactive by default).
- `create_exam_paper` (`is_active=False` by default) and `activate_exam_paper`.

No delete tools. Every write is logged with actor `mcp`.

### Practice-paper drafts

Staff OAuth also supports `queue_practice_paper` (new `mcp:generate` consent) and
`get_generation_job`. These use the existing worker and keep papers/questions
inactive for human review. See [the pilot specification](MCP_PRACTICE_PILOT.md)
for permissions, bounded source sections, retry behaviour and the 100-question pilot.
