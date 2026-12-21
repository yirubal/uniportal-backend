# Practice-question generation fallback

When `GROQ_API_KEY` is configured, practice generation tries Gemini first and
uses Groq after quota (HTTP 429), server errors (HTTP 5xx, including high-demand
503 responses), or network connection/timeouts. Existing exam-text extraction remains
Gemini-only. Without a Groq key, the existing generation behavior is preserved.

`GROQ_MODEL` defaults to `openai/gpt-oss-120b`. Configure the key through the
runtime secret store, never Git. Apply the bot migration before running workers.
Doxa secrets are not automatically Railway environment variables.

Cooldowns are stored per provider/model in the database and shared by workers.
Quota uses `AI_QUOTA_RETRY_SECONDS`; temporary service failures use
`AI_SERVICE_RETRY_SECONDS` (default 60 seconds). When both providers are unavailable,
the earliest provider cooldown schedules a retry
for the affected job without delaying unrelated extraction jobs. Existing worker
retry and per-job request limits still apply. A fallback HTTP attempt counts
separately. Exhausted jobs need review rather than an unlimited retry loop.

Successful batches retain the existing cache format. A paper may contain batches
from both providers. `last_provider` records the most recently attempted provider
and model, not a complete per-question provenance history. Existing source/version
checks remain; changing Gemini model still requires review of old jobs.

Groq JSON output must be complete and pass the existing question count, source
passage, answer shape and duplicate checks. Drafts remain inactive. Authentication,
invalid output and other errors do not trigger automatic provider switching.
The fallback does not guarantee factual correctness; human review remains required.

Before production: run tests, apply migration, configure the worker's secret,
and approve deployment. Validate a small draft paper before bulk generation.
