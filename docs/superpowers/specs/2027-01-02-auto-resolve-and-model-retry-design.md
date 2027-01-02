# Auto-resolve addressed bot threads + retry OpenCode timeouts — design

## Why

When the author fixes an AI review issue and the next review approves the PR, the bot's inline
thread stays unresolved, so branch protection's "require conversation resolution" blocks the merge
until someone resolves it manually. Threads for issues the author decided to skip must stay open
(the author resolves those manually). Also, transient OpenCode API timeouts/5xx currently fail the
whole review run; they should be retried a bounded number of times.

## Behavior

### Auto-resolve addressed threads (review mode, approved runs only)

- Bot-started inline threads (`<!-- ai-review:inline -->` root) persist across review runs — remove
  the old "delete unanswered bot inline threads every run" behavior. Skipped issues keep their thread.
- The review prompt includes every open bot-started inline thread (root + replies, capped), each
  labelled `THREAD <root comment id>:` and asks the model to return
  `"resolved_threads": [<root comment id>, ...]` — the open threads whose raised issue is already
  fixed in the current diff (no human comment required). `parse_review` coerces positive int ids;
  missing/invalid → `[]`.
- New inline issues are suppressed at positions where an open bot thread already exists.
- On an approved review run, after the summary and catch-up replies, resolve (GraphQL
  `resolveReviewThread`) the open bot-started threads listed in `resolved_threads`. Threads not
  listed (e.g. skipped minor issues), human-started threads, and already-resolved threads stay
  untouched. Rejected runs resolve nothing.
- Thread state comes from one GraphQL query (`reviewThreads`: `id`, `isResolved`, first comment
  `databaseId`). If the query fails, warn and fall back to REST-only open threads (all bot threads)
  and skip resolution. Per-thread resolve failures warn and continue. Resolution never changes the
  verdict, exit code, or summary.
- Reply-mode message (`issue_comment` dedupe) unchanged.

### Retry OpenCode timeouts (all modes)

- `_http_json` raises `NetworkError(RuntimeError)` for URL/timeout/OS errors (same message text).
- `_call_model` retries up to `MAX_MODEL_ATTEMPTS = 3` attempts with a short linear backoff
  (`MODEL_RETRY_BACKOFF_SECONDS = 2.0`: 2s, 4s) when the failure is a `NetworkError` (read
  timeout/network error) or a `GitHubHttpError` with status 408/429 or >= 500 (e.g. OpenCode 504).
  Other 4xx, invalid JSON, and empty/no-choice responses are not retried. `sleep_fn` is injectable
  for tests (default `time.sleep`).
- Keep the 300s per-attempt model timeout. Raise workflow job timeouts so worst-case retries fit:
  `review.yml` 10 → 35 minutes, `reply.yml` 10 → 20 minutes.

## Testing

- `parse_review` resolves `resolved_threads` coercion; `fetch_review_threads` maps
  `databaseId → {thread_id, is_resolved}` (incl. pagination); `resolve_addressed_threads` resolves
  only listed open bot threads, skips already-resolved/human/unknown ids; main tests: approved →
  resolves fixed thread, leaves skipped open; rejected → no resolution; GraphQL failure keeps exit
  code; open bot thread persists (no DELETE) when no new inline issues; prompt includes `THREAD <id>`.
- `_call_model`: retries on timeout/network/504 then succeeds; no retry on 401; stops after 3
  attempts and raises; sleeps between attempts recorded via fake `sleep_fn`; main retry test with
  patched `time.sleep`.
- Workflow tests updated for the new timeout-minutes values.
