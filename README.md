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

permissions:
  contents: read
  pull-requests: write
  issues: write

concurrency:
  group: ai-review-${{ github.event.pull_request.number || github.event.issue.number }}
  cancel-in-progress: true

jobs:
  guard:
    if: github.event_name == 'pull_request_target'
    runs-on: ubuntu-latest
    steps:
      - name: Reject fork pull requests
        if: github.event.pull_request.head.repo.full_name != github.repository
        run: |
          echo "::error::AI review is limited to branches in this repository."
          exit 1

  ai-review:
    needs: guard
    if: github.event_name == 'pull_request_target'
    uses: abugnais-org/ai-review-workflow/.github/workflows/review.yml@<SHA>
    with:
      reviewer_ref: <SHA>
    secrets:
      OPENCODE_API_KEY: ${{ secrets.OPENCODE_API_KEY }}

  ai-reply:
    if: >
      (github.event_name == 'pull_request_review_comment' ||
       (github.event_name == 'issue_comment' && github.event.issue.pull_request != null)) &&
      github.event.comment.user.login != 'github-actions[bot]' &&
      github.event.comment.user.type != 'Bot'
    uses: abugnais-org/ai-review-workflow/.github/workflows/reply.yml@<SHA>
    with:
      reviewer_ref: <SHA>
    secrets:
      OPENCODE_API_KEY: ${{ secrets.OPENCODE_API_KEY }}
```

Keep the workflow-level `concurrency` group in the caller template: per-PR serialization lives there. The reusable workflows' jobs intentionally declare no `concurrency` block, because a job-level group matching the caller's top-level group is detected as a deadlock and cancels the run; do not reintroduce one when rolling out callers.

Then:

1. Add an `OPENCODE_API_KEY` secret in the caller repo, or once at the organization level with access to your repositories (recommended when reusing across repos):
   ```bash
   gh secret set OPENCODE_API_KEY --org <org> --visibility all
   ```
2. On public repositories, add a repository Actions policy allowing `pull_request_target` for `.github/workflows/ai-review.yml` (GitHub blocks it by default since December 2026).
3. Protect the default branch, require pull requests, and require the AI review status check.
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
- Posts inline review comments as a single `COMMENT` review for issues that can be anchored to a diff line (each body marked with `<!-- ai-review:inline -->`). On every review run, stale bot inline comments without a human reply are removed (even when the review has no new inline issues); threads with human replies are kept.
- Includes existing bot-started inline threads in the review prompt and does not re-raise issues already discussed there.
- Posts/updates the summary PR comment marked with `<!-- ai-review -->` for the approval status and any issues that are not inline, and fails the check on requested changes or reviewer/API errors.
- Catches up on unanswered human replies in bot-started inline threads (best effort, capped by count and a wall-clock budget); these replies do not change the review check result.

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
