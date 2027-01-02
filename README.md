# ai-review-workflow

Reusable GitHub Actions workflows that review pull requests with DeepSeek via the OpenCode API and reply to human comments on them. The review workflow posts inline review comments and a summary PR comment, catches up on unanswered replies, and exits 0 only when the review approves the changes, so it can be required as a status check. The reply workflow wakes on comment events and answers inline threads and mentions.

## Usage

In the caller repository, add `.github/workflows/ai-review.yml` on the default branch:

```yaml
name: ai-review

on:
  pull_request_target:
    branches: [main]
    types: [opened, synchronize, reopened]
  issue_comment:
    types: [created]
  pull_request_review_comment:
    types: [created]

permissions: {}

concurrency:
  group: ai-review-${{ github.event_name == 'pull_request_target' && 'review' || 'reply' }}-${{ github.event.pull_request.number || github.event.issue.number }}
  cancel-in-progress: ${{ github.event_name == 'pull_request_target' }}

jobs:
  ai-review:
    if: github.event_name == 'pull_request_target'
    # contents: write is required for GITHUB_TOKEN to call resolveReviewThread;
    # scoped to this job so ai-reply keeps read-only contents.
    permissions:
      contents: write
      pull-requests: write
      issues: write
    uses: abugnais-org/ai-review-workflow/.github/workflows/review.yml@<SHA>
    with:
      reviewer_ref: <SHA>
      reject_forks: true
    secrets:
      OPENCODE_API_KEY: ${{ secrets.OPENCODE_API_KEY }}

  ai-reply:
    if: >
      (github.event_name == 'pull_request_review_comment' ||
       (github.event_name == 'issue_comment' && github.event.issue.pull_request != null)) &&
      github.event.comment.user.type != 'Bot' &&
      contains(fromJSON('["OWNER","MEMBER","COLLABORATOR"]'), github.event.comment.author_association)
    permissions:
      contents: read
      pull-requests: write
      issues: write
    uses: abugnais-org/ai-review-workflow/.github/workflows/reply.yml@<SHA>
    with:
      reviewer_ref: <SHA>
      reject_forks: true
    secrets:
      OPENCODE_API_KEY: ${{ secrets.OPENCODE_API_KEY }}
```

Keep the workflow-level `concurrency` group in the caller template: it uses separate per-PR groups for review and reply events (`ai-review-review-<PR>` and `ai-review-reply-<PR>`). Only the review group uses `cancel-in-progress`, so a push cancels an older review run; reply events never share a group with the review job, so a comment can never replace or cancel a pending or running required `ai-review / ai-review` check (GitHub replaces pending runs in the same group even when `cancel-in-progress` is false). The reusable workflows' jobs intentionally declare no `concurrency` block, because a job-level group matching the caller's top-level group is detected as a deadlock and cancels the run; do not reintroduce one when rolling out callers. The caller passes `reject_forks: true` explicitly to both reusable workflows (default is true). The `ai-reply` caller-side `if` also restricts comment events to `author_association` in `OWNER`/`MEMBER`/`COLLABORATOR` (never fork-PR authors) before the secret-bearing reusable workflow is invoked; `reply_main` additionally enforces its trust check, fork skip (`reject_forks`), bot skip, and closed-PR skip in the script before any model call, and `reply.yml` checks out only this pinned workflow repository (never PR code).

Then:

1. Add an `OPENCODE_API_KEY` secret in the caller repo, or once at the organization level with access to your repositories (recommended when reusing across repos):
   ```bash
   gh secret set OPENCODE_API_KEY --org <org> --visibility all
   ```
2. On public repositories, add a repository Actions event policy for `.github/workflows/ai-review.yml` that allows `pull_request_target`, `issue_comment`, and `pull_request_review_comment` (GitHub blocks `pull_request_target` by default since December 2026, and any event the workflow enables but the policy does not allow fails as a `startup_failure` with no jobs — including comment-triggered reply runs).
3. Protect the default branch, require pull requests, and require the AI review status check (`ai-review / ai-review`). Do not add a separate caller-level fork guard job: fork PRs (with `reject_forks` default `true`) fail the `ai-review` job directly, whereas a skipped `needs:` job would report the required check as passing.
4. Pin every `@<SHA>` and `reviewer_ref` to the same reviewed commit SHA of this repository.

## Inputs

Both reusable workflows (`review.yml`, `reply.yml`) accept:

- `reviewer_ref` (required): commit SHA of this repository to run the script from. Set it to the same SHA used after `@` in `uses`.
- `model` (optional, default `deepseek-v4.1-flash`): OpenCode model name.
- `reject_forks` (optional, default `true`): skip fork PRs (fail the review check in `review.yml`; quietly skip in `reply.yml`).

`reply.yml` additionally accepts:

- `mention` (optional, default `@ai-review`): token that must appear in a top-level PR conversation comment to trigger a reply.

## Behavior

### Review runs (`review.yml`, `pull_request_target`)

- Runs on the caller's default-branch workflow via `pull_request_target`; it does not execute PR code.
- Fetches PR metadata and changed files via the GitHub API (paginated), and fails closed if the diff exceeds 60,000 characters.
- Treats unrecognized issue severities as high/blocking.
- Skips Dependabot PRs with a passing check because GitHub does not provide repository secrets to Dependabot-triggered workflows.
- Posts inline review comments as a single `COMMENT` review for issues that can be anchored to a diff line (each body marked with `<!-- ai-review:inline -->`). Bot-started inline threads stay open across review runs until resolved; new inline issues are not posted at positions that already have an open bot thread.
- Includes open bot-started inline threads (each labelled `THREAD <root comment id>`) in the review prompt and does not re-raise issues already discussed there. The reviewer reports, in `resolved_threads`, the ids of threads whose raised issue is already fixed in the current diff (no human reply required).
- Before finalizing the review, the model may inspect the repository through read-only tools (`read_file`, `search_code`, `list_files`) executed by the script against the PR head commit using the repo-scoped `GITHUB_TOKEN` (works for private and public repos; the token never leaves the script). `search_code` covers the repository default branch; `read_file`/`list_files` read the PR head commit. Tool calls are bounded (8 rounds, 5 calls/round, 20k chars per result, 60k total chars); tool errors are returned to the model as `Error:` text.
- On an approved review run, bot-started inline threads listed in `resolved_threads` are resolved automatically (GraphQL `resolveReviewThread`); threads whose issue is still outstanding (e.g. a skipped minor issue), human-started threads, and already-resolved threads are left open for the author to resolve manually. Resolution is best-effort and never changes the verdict or exit code. GitHub requires `contents: write` on `GITHUB_TOKEN` (in addition to `pull-requests: write`) for `resolveReviewThread`, which is why the caller template sets top-level `permissions: {}` and grants `contents: write` (`pull-requests: write`, `issues: write`) on the `ai-review` job only; the `ai-reply` job explicitly gets `contents: read`, `pull-requests: write`, `issues: write`. Without `contents: write` the resolve attempt logs a warning and threads stay open.
- Posts/updates the summary PR comment marked with `<!-- ai-review -->` for the approval status and any issues that are not inline, and fails the check on requested changes or reviewer/API errors.
- Catches up on unanswered human replies in bot-started inline threads (best effort, capped by count and a wall-clock budget); these replies do not change the review check result.
- OpenCode model calls retry up to 3 attempts with a short linear backoff on network/read timeouts and HTTP 408/429/5xx responses (e.g. an upstream 504); other client errors and empty/invalid responses are not retried.

### Reply runs (`reply.yml`, comment events)

- Wakes on `issue_comment` (created) and `pull_request_review_comment` (created); the script skips closed/merged PRs and (with `reject_forks`) fork PRs.
- Only trusted humans trigger replies: commenters with `author_association` in `OWNER`, `MEMBER`, `COLLABORATOR`, or the PR author. Bots are ignored.
- Inline review-comment threads: when a human replies under a bot-started inline thread (and is the latest comment in the thread), the bot replies in that thread.
- Top-level PR conversation comments: when the comment contains the `mention` token, the bot replies in the conversation (deduplicated per triggering comment) using the PR conversation and bot inline threads as context.
- `ai-reply` in the caller template only runs for comment events on PRs (`issue_comment` requires `github.event.issue.pull_request != null`) and ignores bot authors.
- Reply failures fail the reply run without posting an error comment.

## Rollout

After merging changes to `ai-review-workflow`, update `.github/workflows/ai-review.yml` (and the pinned SHA) in the five caller repositories: `spotify-taste-playlist`, `kafka-elasticsearch-prototype`, `clickhouse-kafka-prototype`, `category-classifier`, and `cronparser`.

## Tests

```bash
python3 -m unittest discover -s tests -v
```
