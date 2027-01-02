# Auto-resolve addressed threads + model retry — implementation plan

**Spec:** docs/superpowers/specs/2027-01-02-auto-resolve-and-model-retry-design.md

1. **Retry plumbing** — add `NetworkError`, raise it from `_http_json`; add retry loop + backoff with
   `sleep_fn` to `_call_model`; tests for timeout/504 retry, 401 no-retry, exhaustion; patch
   `time.sleep` in test setUp so main-level tests stay fast.
2. **GraphQL helpers + resolved_threads parsing** — add `GITHUB_GRAPHQL_URL`, `_github_graphql`,
   `fetch_review_threads`, `resolve_review_thread`, `resolve_addressed_threads`; extend
   `OUTPUT_FORMAT`/`parse_review` with `resolved_threads`.
3. **Review-mode wiring** — include open bot threads (with THREAD ids) in prompt; suppress at open
   thread positions; drop stale-delete; resolve addressed threads on approved runs after catch-up;
   update/add tests (open threads, prompt ids, approved resolve, skipped stays open, rejected no-op,
   GraphQL failure keeps exit code).
4. **Docs + workflows** — README behavior bullets; `review.yml` timeout-minutes 35, `reply.yml` 20;
   workflow tests updated; full suite green.
5. **Rollout** — PR + merge ai-review-workflow; bump the pin + `reviewer_ref` in the five caller
   repos' `ai-review.yml` via PRs; verify checks.
