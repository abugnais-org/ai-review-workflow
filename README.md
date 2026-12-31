# ai-review-workflow

Reusable GitHub Actions workflow that reviews pull requests with DeepSeek via the OpenCode API. It posts/updates one PR comment and exits 0 only when the review approves the changes, so it can be required as a status check.

## Usage

In the caller repository, add `.github/workflows/ai-review.yml` on the default branch:

```yaml
name: ai-review

on:
  pull_request_target:
    branches: [main]
    types: [opened, synchronize, reopened]

permissions:
  contents: read
  pull-requests: write
  issues: write

concurrency:
  group: ai-review-${{ github.event.pull_request.number }}
  cancel-in-progress: true

jobs:
  ai-review:
    uses: abugnais-org/ai-review-workflow/.github/workflows/review.yml@<COMMIT_SHA>
    with:
      reviewer_ref: <COMMIT_SHA>
    secrets:
      OPENCODE_API_KEY: ${{ secrets.OPENCODE_API_KEY }}
```

Then:

1. Add an `OPENCODE_API_KEY` secret in the caller repo, or once at the organization level with access to your repositories (recommended when reusing across repos):
   ```bash
   gh secret set OPENCODE_API_KEY --org <org> --visibility all
   ```
2. On public repositories, add a repository Actions policy allowing `pull_request_target` for `.github/workflows/ai-review.yml` (GitHub blocks it by default since December 2026).
3. Protect the default branch, require pull requests, and require the AI review status check.
4. Pin both `@<COMMIT_SHA>` and `reviewer_ref` to the same reviewed commit SHA of this repository.

## Inputs

- `reviewer_ref` (required): commit SHA of this repository to run the script from. Set it to the same SHA used after `@` in `uses`.
- `model` (optional, default `deepseek-v4.1-flash`): OpenCode model name.
- `reject_forks` (optional, default `true`): fail immediately for fork PRs instead of reviewing them.

## Behavior

- Runs on the caller's default-branch workflow via `pull_request_target`; it does not execute PR code.
- Fetches PR metadata and changed files via the GitHub API (paginated), and fails closed if the diff exceeds 60,000 characters.
- Treats unrecognized issue severities as high/blocking.
- Skips Dependabot PRs with a passing check because GitHub does not provide repository secrets to Dependabot-triggered workflows.
- Posts/updates a single PR comment marked with `<!-- ai-review -->`, and fails the check on requested changes or reviewer/API errors.

## Tests

```bash
python3 -m unittest discover -s tests -v
```

