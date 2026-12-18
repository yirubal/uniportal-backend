# Unified student search

`GET /api/search/` uses the existing student Bearer token. Students can discover
courses, published resources and active practice papers without choosing a
department or course first. For example, `recursion` can find a worksheet title
and a paper with a matching question, while returning no question or answer text.

## Request and response

| Parameter | Default | Validation |
| --- | --- | --- |
| `q` | empty | Trimmed; at most 120 characters and 12 terms. At least two searchable characters unless `course_id` is supplied. |
| `type` | `all` | `all`, `courses`, `resources`, `practice` |
| `scope` | `all` | `all`, `department`; department comes only from the authenticated profile |
| `course_id` | absent | Positive integer; unknown, inactive or out-of-scope courses return 404 |
| `page` | 1 | 1–10000; overview (`all`) accepts only page 1 |

The response always contains `counts: {courses, resources, practice}`, all three
result arrays, `course`, `page` and `has_more`. Counts are distinct totals after
matching and visibility/scope filtering, before pagination, including categories
not requested. Overview returns four entries per category and `has_more: false`.
Category pages contain up to 20 entries and leave the other arrays empty. Pages
past the end return empty arrays. No matches is a successful 200 response.

`course` is null unless browsing a specific course. Its resource/paper counts
describe that course's entire discoverable catalog, independently of `q`.

Result shapes follow the frontend `docs/SEARCH_BACKEND.md` handoff:

- Courses: `id`, `name`, `code`, `department_name`, `resources_count`, `practice_count`.
- Resources: `id`, `title`, `course_names`, `file_extension`, `is_locked`.
- Practice: `id`, `title`, `course`, `exam_type`, `total_questions`, `is_locked`.

**Required frontend correction:** `SearchPractice.course` must be nullable. Real
department-level exit papers have no course. `SearchScreen.startPaper` must only
set course context when one exists; the result subtitle must also handle null.
The backend never fabricates a course or substitutes a mapping ID. The supported
paper types are `quiz`, `final`, `exit_real`, `exit_model`, and `practice_exam`.
The production branch includes generated practice exams, so the frontend union,
labels and navigation must also support `practice_exam`. These retain their real
type rather than being silently relabeled as final or exit exams.

Errors use existing DRF JSON responses: 400 invalid parameters/missing department,
401 missing or invalid student authentication, 404 unavailable course, 429 rate
limit with `Retry-After`. Search allows 60 requests per minute per student using
the existing shared `throttles` cache; result data is never cached across users.

## Matching and access

Courses match name, code and active department names. Resources match title,
original caption, and linked active course names/codes. The current Resource
model has no separate description or tags fields. PDF/Word bodies and filenames
are intentionally not indexed in this version.

Papers match title, course name/code, and active question text, topic tags and
active chapter titles. Each query term must match somewhere within the same
entity's document. No options, answer keys or explanations enter that document.
Only parent paper metadata is returned.

Case, NFKC Unicode, punctuation and whitespace are normalized. Course-code
spacing is tolerated (`CS301`, `CS 301`, `CS-301`); numeric tokens never receive
spelling correction. Alphabetic words of five or more characters allow one
insertion, deletion, substitution or adjacent transposition. Prefixes also match.
Ranking prefers exact title/code, title prefix, whole title terms, metadata,
question text, then weaker matches. The student's department breaks ties;
entity ID provides final stable ordering.

Only active courses, published resources with a file reference and active course
link, and active papers with at least one active question are discoverable.
Course-less papers require an active department. Empty/unpublished papers and
pending/rejected resources never contribute results or counts. File references
are checked in the database; search does not perform a storage HEAD request for
every file. Shared resources/courses appear once; course names and department
labels are batched, not fetched one at a time.

Published resources remain free under the existing adoption-period policy.
Search therefore returns `is_locked: false`, matching ResourceSerializer and
the download API, even if the stored access level says Premium. Practice paper
locking uses the actual subscription expiry, matching the existing exam API.
Search contains no signed URLs or student details, and does not grant access to
question/download APIs. Tests verify direct Premium simulation access separately.

## Database approach and verification

This initial implementation builds live SQL documents in a request-local
`MATERIALIZED` common table expression. It returns only the selected IDs, then
hydrates result metadata. Counts and the selected page share one statement and
document snapshot per category. This avoids repeated document construction in
ranking expressions and keeps bulk imports, reassignment, deletion and moderation
visible immediately without signals, rebuild jobs or index invalidation.

PostgreSQL is the production path; SQLite supports local tests. No migration,
extension or external search service is needed. Existing foreign-key indexes
support the correlated content lookups. This is **not a persisted full-text/GIN
index**: it scans and normalizes the scoped catalog per request. Before expanding
the catalog significantly or enabling substantial concurrent traffic, measure
staging latency and load; consider persisted weighted search vectors with
transactional invalidation if these scans become the bottleneck. Django's
[PostgreSQL search documentation](https://docs.djangoproject.com/en/6.0/ref/contrib/postgres/search/)
describes that indexed alternative.

Run functional tests with:

```sh
python manage.py test apps.api.test_search --settings=config.settings.test
python manage.py test --settings=config.settings.test
```

Repeat the search tests with `DATABASE_URL` set to a disposable local PostgreSQL
database to exercise the production SQL path. The reproducible
`scripts/benchmark_search.py` uses Django's isolated test database and destroys
it after testing. It seeds 117 courses, 585 resources, 585 papers and 11,700
synthetic questions; measures exact code, body, typo, multiword and missing-term
searches; and records a representative `EXPLAIN ANALYZE` plan. Do not run it
against a production database or alongside tests using the same database name.

The frontend compatibility correction and browser integration QA must be complete
before enabling live search. No deployment or production database change is part
of this implementation.
