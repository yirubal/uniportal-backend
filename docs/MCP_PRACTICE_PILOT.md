# Staff practice-paper generation and one-course pilot

A staff member can ask Uniportal to prepare a quiz from a course module, inspect the
answers and supporting excerpts, then open the existing admin review page. Students
cannot see the new paper or its questions until staff review and activate them.

## Approved pilot

Use Introduction to Computer Technology (`Comp2013`), published module resource
`264`, as the initial candidate. Its stored text is 230,639 characters and includes
OCR spacing problems. Read the selected sections before queuing; the synthetic MCP
acceptance-test resource `398` is not learning material and must never be used.

| Paper | Questions | Suggested format | Purpose |
| --- | ---: | --- | --- |
| Practice quiz A | 20 | MCQ | Selected foundational topics |
| Practice quiz B | 20 | MCQ | A different set of topics |
| Practice exam A | 30 | MCQ | Broader coverage of reviewed module sections |
| Practice exam B | 30 | MCQ | Different questions and applications |

Queue these sequentially, examining each completed paper before creating the next.
Total: 100 draft questions in four inactive papers. This is not authorization to
launch the remaining 107-course rollout. Actual source ranges and focus must be
selected after reading the module; these suggested titles are not evidence of full
syllabus coverage. No live pilot jobs were queued during implementation. The first
two live attempts (jobs 1 and 2, papers 24 and 25) subsequently failed excerpt
validation with zero saved questions; both papers remain inactive.

## MCP contract

`queue_practice_paper` requires active staff, OAuth `mcp:read` and `mcp:generate`,
and these Django permissions: `content.view_resource`, `content.view_course`,
`quiz.add_exampaper`, `quiz.change_exampaper`, `quiz.add_question`, and
`bot.add_questionextraction`. Existing OAuth grants do not acquire the new scope:
reconnect and explicitly consent to generation after deployment. The shared-token
endpoint remains read-only.

All arguments are required: `request_id` UUID, `course_code`, `resource_id`,
`revision` (from `review_resource`), `source_ranges`, `title`, `exam_type`
(`quiz` or `practice_exam`), `year`, `duration_minutes`, `access_level`, `count`,
`question_type`, `difficulty`, and `focus` (may be empty).

`source_ranges` is 1–8 objects with zero-based `start` (inclusive) and `end`
(exclusive) character offsets from `get_resource_text`. They must be ordered,
non-overlapping and within the stored text. Combined excerpts, including separators,
must fit the existing 40,000-character input limit. The source must be published
and linked to the selected active course. Its revision must still match. The job
stores the source snapshot, hash and chosen ranges; later source edits do not
change a queued job.

Counts are 1–30 per paper. Only one pending/processing generation per course can
be queued through MCP. Reuse the same request UUID and arguments after a timeout:
the actor's audit receipt returns the existing job, without another paper or AI
call. Changed arguments with the same UUID are rejected. Enqueueing and its audit
receipt are atomic. There is no automatic activation, retry, cancellation, or bulk
course generation tool.

`get_generation_job(job_id)` requires `mcp:read`, `bot.view_questionextraction`,
`quiz.view_question`, and `quiz.view_exampaper`. Staff can inspect their own jobs;
superusers can inspect all. It returns state, counts, provider attempts, next attempt
time, up to 30 draft questions with answers/explanations/excerpts, and the existing
admin review URL. Raw provider errors and credentials are not returned. Failed jobs
need inspection in admin before retrying; repeating a queue request is not a retry.

## Worker and review behaviour

The existing worker creates at most ten questions per provider call and persists
completed batches for retries. The four-paper pilot normally uses ten calls;
failures or quota retries can use additional attempts within the existing
`AI_MAX_CALLS_PER_JOB` bound. No provider request is made in the MCP HTTP request.

Practice exams use a new `practice_exam` type; they are not labelled official
finals or exit exams. Multiple practice exams per course/year are permitted.
Migration `quiz.0016` updates choices and the existing partial uniqueness
constraint; official-paper uniqueness semantics are unchanged. The backend exam
list/filter accepts the new type. A separate frontend with a fixed list of types
may need an update before student publication.

Existing course questions (active and inactive) are included in the generation
prompt. Duplicate text is rejected after normalizing case, punctuation and spaces,
including a final check under a course-row lock before saving. This also catches
concurrent generation finishing after the prompt was built. It does not detect all
semantically equivalent questions. Courses with more than `AI_MAX_QUESTIONS`
existing questions require manual review rather than an unbounded prompt.

Output must match the requested count/type and include answer suggestions,
explanations and excerpts found in the source snapshot. Citation matching ignores
whitespace only, allowing OCR-joined words to match spaced output. The saved quote
is restored to the exact contiguous original source span, bounded to 1,000
characters. Changes to letters, numbers or punctuation are rejected. An excerpt match is not a
factual accuracy check. Staff must check correctness, ambiguity, OCR mistakes,
topic coverage, near-duplicates and difficulty before activation. The agent must
never submit the human approval/activation form.

## Validation and release

Automated tests cover the complete 20/20/30/30 flow with a mocked provider, inactive
visibility, permissions/scopes, ownership, idempotency, source bounds and revisions,
quota-preserving retries, cross-paper duplicates and PostgreSQL concurrent enqueue.
Mocked output proves workflow behaviour, not generated educational quality.

Deploy web and worker from the same reviewed release and run migrations before
queuing. Verify discovery advertises `mcp:generate`, reconnect staff OAuth, inspect
source sections, then run the four real jobs and review their results. Existing
staff resource tools remain available without the new scope.
