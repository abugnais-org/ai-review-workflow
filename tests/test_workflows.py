import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

class WorkflowFilesTest(unittest.TestCase):
    def test_review_workflow_runs_review_mode(self):
        text = (ROOT / ".github/workflows/review.yml").read_text()
        self.assertIn("ai_review.py review", text)
        self.assertIn("workflow_call", text)

    def test_reply_workflow_definition(self):
        text = (ROOT / ".github/workflows/reply.yml").read_text()
        for needle in ("workflow_call", "reviewer_ref", "mention", "@ai-review",
                       "OPENCODE_API_KEY", "EVENT_NAME", "COMMENT_ID", "MENTION",
                       "REJECT_FORKS", "ai_review.py reply", "pull-requests: write",
                       "issues: write"):
            self.assertIn(needle, text)

    def test_reusable_workflows_define_no_concurrency(self):
        for name in ("review.yml", "reply.yml"):
            text = (ROOT / ".github/workflows" / name).read_text()
            self.assertNotIn("concurrency:", text, name)

    def test_readme_caller_template_keeps_per_pr_concurrency(self):
        text = (ROOT / "README.md").read_text()
        self.assertIn(
            "group: ai-review-${{ github.event_name == 'pull_request_target' && 'review' || 'reply' }}-${{ github.event.pull_request.number || github.event.issue.number }}",
            text,
        )
        self.assertIn("cancel-in-progress: ${{ github.event_name == 'pull_request_target' }}", text)
        self.assertIn("reject_forks: true", text)

    def test_readme_documents_new_triggers(self):
        text = (ROOT / "README.md").read_text()
        for needle in ("issue_comment", "pull_request_review_comment", "reply.yml", "mention", "author_association", "read_file", "search_code", "list_files"):
            self.assertIn(needle, text)

    def test_readme_caller_template_has_no_caller_guard_job(self):
        text = (ROOT / "README.md").read_text()
        self.assertNotIn("needs: guard", text)
        self.assertNotIn("\n  guard:\n", text)
        review = (ROOT / ".github/workflows/review.yml").read_text()
        self.assertIn("Reject fork pull requests", review)

    def test_workflow_timeouts_cover_model_retries(self):
        review = (ROOT / ".github/workflows/review.yml").read_text()
        self.assertIn("timeout-minutes: 35", review)
        reply = (ROOT / ".github/workflows/reply.yml").read_text()
        self.assertIn("timeout-minutes: 20", reply)

    def test_review_workflow_grants_contents_write_for_thread_resolution(self):
        review = (ROOT / ".github/workflows/review.yml").read_text()
        self.assertIn("contents: write", review)
        readme = (ROOT / "README.md").read_text()
        self.assertIn("permissions: {}", readme)
        self.assertIn("permissions:\n      contents: write\n      pull-requests: write\n      issues: write", readme)
        self.assertIn("permissions:\n      contents: read\n      pull-requests: write\n      issues: write", readme)

    def test_workflows_use_node24_action_versions(self):
        for name in ("review.yml", "reply.yml"):
            text = (ROOT / ".github/workflows" / name).read_text()
            self.assertIn("actions/checkout@v7", text)
            self.assertIn("actions/setup-python@v7", text)
            self.assertNotIn("actions/checkout@v4", text)
            self.assertNotIn("actions/setup-python@v5", text)

    def test_self_review_caller_workflow_uses_local_reusable_workflows(self):
        text = (ROOT / ".github/workflows/ai-review.yml").read_text()
        for needle in ("pull_request_target", "issue_comment", "pull_request_review_comment",
                       "uses: ./.github/workflows/review.yml", "uses: ./.github/workflows/reply.yml",
                       "reviewer_ref: ${{ github.sha }}", "reject_forks: true",
                       "OPENCODE_API_KEY", "permissions: {}"):
            self.assertIn(needle, text)
