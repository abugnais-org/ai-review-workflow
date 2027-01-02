import importlib.util
import io
import json
import unittest
from pathlib import Path
from unittest.mock import patch


def _load_script():
    path = Path(__file__).resolve().parents[1] / "scripts" / "ai_review.py"
    spec = importlib.util.spec_from_file_location("ai_review_script", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _FakeResponse:
    def __init__(self, payload):
        self._data = json.dumps(payload).encode("utf-8")

    def read(self):
        return self._data

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


class AiReviewScriptTest(unittest.TestCase):
    def setUp(self):
        self.script = _load_script()

    def test_parse_review_accepts_valid_json_and_code_fences(self):
        raw = (
            "```json\n"
            '{"approved": true, "summary": "Looks good.", "issues": []}\n'
            "```"
        )
        review = self.script.parse_review(raw)
        self.assertTrue(review["approved"])
        self.assertEqual(review["summary"], "Looks good.")
        self.assertEqual(review["issues"], [])

    def test_parse_review_rejects_invalid_and_high_severity_issues(self):
        with self.assertRaises(ValueError):
            self.script.parse_review("not json")
        review = self.script.parse_review(
            json.dumps(
                {
                    "approved": True,
                    "summary": "Hmm",
                    "issues": [
                        {
                            "file": "cli.py",
                            "severity": "high",
                            "comment": "Breaks auth.",
                        }
                    ],
                }
            )
        )
        self.assertFalse(review["approved"])
        self.assertEqual(review["issues"][0]["file"], "cli.py")
        critical = self.script.parse_review(
            json.dumps(
                {
                    "approved": True,
                    "summary": "Hmm",
                    "issues": [
                        {
                            "file": "cli.py",
                            "severity": "critical",
                            "comment": "Must block.",
                        }
                    ],
                }
            )
        )
        self.assertFalse(critical["approved"])
        self.assertEqual(critical["issues"][0]["severity"], "high")

    def test_build_prompt_includes_metadata_and_fails_closed_on_large_diff(
        self,
    ):
        prompt = self.script.build_prompt(
            title="Fix login",
            body="Details",
            files=[{"filename": "a.py", "status": "modified", "patch": "@@\n+x\n"}],
            diff="@@\n+x\n",
        )
        self.assertIn("Fix login", prompt)
        self.assertIn("Details", prompt)
        self.assertIn("a.py", prompt)
        with self.assertRaises(ValueError):
            self.script.build_prompt(
                title="Fix login",
                body="Details",
                files=[],
                diff="x" * (self.script.MAX_DIFF_CHARS + 100),
            )

    def test_main_posts_comment_and_passes_when_approved(self):
        requests = []
        review_json = json.dumps(
            {"approved": True, "summary": "Looks good.", "issues": []}
        )

        def fake_opener(req, timeout=0):
            method = req.get_method()
            url = req.full_url
            data = req.data.decode("utf-8") if req.data else ""
            requests.append((method, url, data))
            path = url.split("?", 1)[0]
            if path.endswith("/pulls/7"):
                return _FakeResponse({"title": "Fix login", "body": "Details"})
            if path.endswith("/pulls/7/files"):
                return _FakeResponse(
                    [
                        {
                            "filename": "spotify_taste/cli.py",
                            "status": "modified",
                            "patch": "@@ -1 +1 @@\n-old\n+new",
                        }
                    ]
                )
            if path.endswith("/pulls/7/comments") and method == "GET":
                return _FakeResponse([])
            if path.endswith("/issues/7/comments") and method == "GET":
                return _FakeResponse([])
            if path.endswith("/issues/7/comments") and method == "POST":
                return _FakeResponse({"id": 1})
            if url == self.script.OPENCODE_CHAT_URL:
                return _FakeResponse(
                    {
                        "choices": [
                            {"message": {"content": review_json}}
                        ]
                    }
                )
            raise AssertionError(f"unexpected request: {method} {url}")

        env = {
            "GITHUB_TOKEN": "gh-token",
            "GITHUB_REPOSITORY": "owner/repo",
            "PR_NUMBER": "7",
            "OPENCODE_API_KEY": "oc-key",
        }
        with (
            patch("sys.stdout", new=io.StringIO()) as stdout,
            patch("sys.stderr", new=io.StringIO()) as stderr,
        ):
            code = self.script.main(env=env, opener=fake_opener)

        self.assertEqual(code, 0, stderr.getvalue())
        self.assertIn("AI Review: Approved", stdout.getvalue())
        comment_posts = [
            r
            for r in requests
            if r[0] == "POST" and r[1].endswith("/issues/7/comments")
        ]
        self.assertEqual(len(comment_posts), 1)
        self.assertIn("Looks good.", comment_posts[0][2])

    def test_main_fails_and_requests_changes_when_rejected(self):
        review_json = json.dumps(
            {
                "approved": False,
                "summary": "Needs work.",
                "issues": [
                    {
                        "file": "spotify_taste/cli.py",
                        "severity": "high",
                        "comment": "This breaks the parser.",
                    }
                ],
            }
        )
        posted = []

        def fake_opener(req, timeout=0):
            method = req.get_method()
            url = req.full_url
            data = req.data.decode("utf-8") if req.data else ""
            path = url.split("?", 1)[0]
            if path.endswith("/pulls/7"):
                return _FakeResponse({"title": "Fix login", "body": ""})
            if path.endswith("/pulls/7/files"):
                return _FakeResponse(
                    [{"filename": "spotify_taste/cli.py", "patch": "+new"}]
                )
            if path.endswith("/pulls/7/comments") and method == "GET":
                return _FakeResponse([])
            if path.endswith("/issues/7/comments") and method == "GET":
                return _FakeResponse([])
            if path.endswith("/issues/7/comments") and method == "POST":
                posted.append(data)
                return _FakeResponse({"id": 2})
            if url == self.script.OPENCODE_CHAT_URL:
                return _FakeResponse(
                    {"choices": [{"message": {"content": review_json}}]}
                )
            raise AssertionError(f"unexpected request: {method} {url}")

        env = {
            "GITHUB_TOKEN": "gh-token",
            "GITHUB_REPOSITORY": "owner/repo",
            "PR_NUMBER": "7",
            "OPENCODE_API_KEY": "oc-key",
        }
        with (
            patch("sys.stdout", new=io.StringIO()),
            patch("sys.stderr", new=io.StringIO()),
        ):
            code = self.script.main(env=env, opener=fake_opener)

        self.assertEqual(code, 1)
        self.assertEqual(len(posted), 1)
        self.assertIn("AI Review: Changes Requested", posted[0])

    def test_build_diff_notes_binary_or_missing_patch(self):
        diff = self.script.build_diff(
            [
                {"filename": "image.png", "status": "added", "patch": None},
                {"filename": "data.json", "status": "modified"},
            ]
        )
        self.assertIn("image.png (added)", diff)
        self.assertIn("data.json (modified)", diff)
        self.assertIn("omitted", diff)

    def test_main_updates_existing_comment_and_paginates_files(self):
        requests = []
        review_json = json.dumps(
            {"approved": True, "summary": "LGTM", "issues": []}
        )
        pages = {
            1: [
                {"filename": f"f{i}.py", "status": "modified", "patch": "+x"}
                for i in range(100)
            ],
            2: [
                {"filename": "last.py", "status": "modified", "patch": "+y"}
            ],
        }

        def fake_opener(req, timeout=0):
            method = req.get_method()
            url = req.full_url
            data = req.data.decode("utf-8") if req.data else ""
            requests.append((method, url, data))
            path = url.split("?", 1)[0]
            if path.endswith("/pulls/7"):
                return _FakeResponse({"title": "Big PR", "body": ""})
            if path.endswith("/pulls/7/files"):
                query = url.split("?", 1)[1] if "?" in url else ""
                params = dict(
                    part.split("=", 1)
                    for part in query.split("&")
                    if "=" in part
                )
                page = int(params.get("page", "1"))
                return _FakeResponse(pages.get(page, []))
            if path.endswith("/pulls/7/comments") and method == "GET":
                return _FakeResponse([])
            if path.endswith("/issues/7/comments") and method == "GET":
                return _FakeResponse(
                    [
                        {
                            "id": 99,
                            "user": {"login": "github-actions[bot]"},
                            "body": "<!-- ai-review -->\nold",
                        }
                    ]
                )
            if path.endswith("/issues/comments/99") and method == "PATCH":
                return _FakeResponse({"id": 99})
            if url == self.script.OPENCODE_CHAT_URL:
                return _FakeResponse(
                    {"choices": [{"message": {"content": review_json}}]}
                )
            raise AssertionError(f"unexpected request: {method} {url}")

        env = {
            "GITHUB_TOKEN": "gh-token",
            "GITHUB_REPOSITORY": "owner/repo",
            "PR_NUMBER": "7",
            "OPENCODE_API_KEY": "oc-key",
        }
        with (
            patch("sys.stdout", new=io.StringIO()),
            patch("sys.stderr", new=io.StringIO()) as stderr,
        ):
            code = self.script.main(env=env, opener=fake_opener)

        self.assertEqual(code, 0, stderr.getvalue())
        opencode_requests = [
            data
            for _, url, data in requests
            if url == self.script.OPENCODE_CHAT_URL
        ]
        self.assertEqual(len(opencode_requests), 1)
        self.assertIn("last.py", opencode_requests[0])
        patches = [
            r for r in requests if r[0] == "PATCH" and r[1].endswith(
                "/issues/comments/99"
            )
        ]
        self.assertEqual(len(patches), 1)
        self.assertIn("AI Review: Approved", patches[0][2])

    def test_main_posts_failure_comment_on_api_error(self):
        posted = []

        def fake_opener(req, timeout=0):
            method = req.get_method()
            url = req.full_url
            data = req.data.decode("utf-8") if req.data else ""
            path = url.split("?", 1)[0]
            if path.endswith("/pulls/7"):
                return _FakeResponse({"title": "Fix", "body": ""})
            if path.endswith("/pulls/7/files"):
                return _FakeResponse([{"filename": "a.py", "patch": "+x"}])
            if path.endswith("/pulls/7/comments") and method == "GET":
                return _FakeResponse([])
            if path.endswith("/issues/7/comments") and method == "GET":
                return _FakeResponse([])
            if path.endswith("/issues/7/comments") and method == "POST":
                posted.append(data)
                return _FakeResponse({"id": 3})
            if url == self.script.OPENCODE_CHAT_URL:
                raise self.script.URLError("boom")
            raise AssertionError(f"unexpected request: {method} {url}")

        env = {
            "GITHUB_TOKEN": "gh-token",
            "GITHUB_REPOSITORY": "owner/repo",
            "PR_NUMBER": "7",
            "OPENCODE_API_KEY": "oc-key",
        }
        with (
            patch("sys.stdout", new=io.StringIO()),
            patch("sys.stderr", new=io.StringIO()),
        ):
            code = self.script.main(env=env, opener=fake_opener)

        self.assertEqual(code, 1)
        self.assertEqual(len(posted), 1)
        self.assertIn("AI Review: Error", posted[0])

    def test_main_fails_without_opencode_key(self):
        env = {
            "GITHUB_TOKEN": "gh-token",
            "GITHUB_REPOSITORY": "owner/repo",
            "PR_NUMBER": "7",
        }
        with patch("sys.stderr", new=io.StringIO()) as stderr:
            code = self.script.main(
                env=env, opener=lambda *a, **k: (_ for _ in ()).throw(AssertionError())
            )
        self.assertEqual(code, 1)
        self.assertIn("OPENCODE_API_KEY", stderr.getvalue())

    def test_parse_review_accepts_and_coerces_line_and_side(self):
        raw = json.dumps({"approved": True, "summary": "ok", "issues": [
            {"file": "a.py", "severity": "low", "comment": "x", "line": "42", "side": "left"},
            {"file": "a.py", "severity": "low", "comment": "y", "line": 7},
            {"file": "a.py", "severity": "low", "comment": "z", "line": "nope"},
            {"file": "a.py", "severity": "low", "comment": "w", "line": 0},
            {"file": "a.py", "severity": "low", "comment": "b", "line": True},
        ]})
        issues = self.script.parse_review(raw)["issues"]
        self.assertEqual((issues[0]["line"], issues[0]["side"]), (42, "LEFT"))
        self.assertEqual((issues[1]["line"], issues[1]["side"]), (7, "RIGHT"))
        for issue in issues[2:]:
            self.assertIsNone(issue["line"])
            self.assertIsNone(issue["side"])

    def test_build_prompt_includes_prior_threads_section_only_when_given(self):
        base = dict(title="T", body="B", files=[{"filename": "a.py", "status": "modified"}], diff="x")
        p = self.script.build_prompt(**base, prior_threads="github-actions[bot]: old\nalice: fixed")
        self.assertIn("EXISTING REVIEW THREADS", p)
        self.assertIn("alice: fixed", p)
        bare = self.script.build_prompt(**base)
        self.assertNotIn("EXISTING REVIEW THREADS", bare)
        self.assertIn('"line"', bare)

    def test_http_json_returns_empty_dict_for_empty_body(self):
        class _Empty:
            def read(self):
                return b""

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        self.assertEqual(
            self.script._http_json(
                "https://x.test/a", opener=lambda req, timeout=0: _Empty()
            ),
            {},
        )

    def test_split_inline_issues_validates_and_suppresses(self):
        files = [
            {
                "filename": "a.py",
                "patch": "@@ -1,2 +1,3 @@\n ctx\n-old\n+new\n",
            }
        ]
        issues = [
            {"file": "a.py", "severity": "medium", "comment": "inline ok",
             "line": 2, "side": "RIGHT"},
            {"file": "a.py", "severity": "medium", "comment": "discussed",
             "line": 1, "side": "RIGHT"},
            {"file": "a.py", "severity": "medium", "comment": "out of range",
             "line": 99, "side": "RIGHT"},
            {"file": "a.py", "severity": "medium", "comment": "no line",
             "line": None, "side": None},
            {"file": "z.py", "severity": "medium", "comment": "unknown file",
             "line": 1, "side": "RIGHT"},
        ]
        inline, summary = self.script.split_inline_issues(
            files, issues, {("a.py", "RIGHT", 1)}
        )
        self.assertEqual([i["comment"] for i in inline], ["inline ok"])
        self.assertEqual(
            {i["comment"] for i in summary},
            {"out of range", "no line", "unknown file"},
        )

    def test_post_inline_review_deletes_stale_and_posts_review(self):
        requests = []

        def fake_opener(req, timeout=0):
            data = req.data.decode("utf-8") if req.data else ""
            requests.append((req.get_method(), req.full_url, data))
            if req.get_method() == "DELETE":
                return _FakeResponse({})
            if req.full_url.endswith("/pulls/7/reviews"):
                return _FakeResponse({"id": 1})
            raise AssertionError(req.full_url)

        existing = [
            {"id": 10, "body": "old\n\n<!-- ai-review:inline -->",
             "user": {"login": "github-actions[bot]", "type": "Bot"},
             "path": "a.py", "line": 2, "side": "RIGHT"},
            {"id": 20, "body": "kept\n\n<!-- ai-review:inline -->",
             "user": {"login": "github-actions[bot]", "type": "Bot"},
             "path": "a.py", "line": 3, "side": "RIGHT"},
            {"id": 21, "in_reply_to_id": 20, "body": "I'll fix",
             "user": {"login": "alice", "type": "User"}},
        ]
        issues = [
            {"file": "a.py", "severity": "medium", "comment": "new",
             "line": 3, "side": "RIGHT"}
        ]
        self.script.post_inline_review(
            base_url="https://api.github.com/repos/o/r",
            number="7",
            token="t",
            issues=issues,
            existing_comments=existing,
            opener=fake_opener,
        )
        self.assertEqual(
            [r for r in requests if r[0] == "DELETE"],
            [("DELETE", "https://api.github.com/repos/o/r/pulls/comments/10", "")],
        )
        payload = json.loads([r[2] for r in requests if r[0] == "POST"][0])
        self.assertEqual(payload["event"], "COMMENT")
        c = payload["comments"][0]
        self.assertEqual((c["path"], c["line"], c["side"]), ("a.py", 3, "RIGHT"))
        self.assertIn("<!-- ai-review:inline -->", c["body"])

    def test_main_posts_inline_review_and_summary_excludes_inline_issues(self):
        requests = []
        review_json = json.dumps(
            {
                "approved": True,
                "summary": "Looks good.",
                "issues": [
                    {"file": "a.py", "comment": "inline issue", "line": 2},
                    {"file": "a.py", "comment": "general issue"},
                ],
            }
        )

        def fake_opener(req, timeout=0):
            method = req.get_method()
            url = req.full_url
            data = req.data.decode("utf-8") if req.data else ""
            requests.append((method, url, data))
            path = url.split("?", 1)[0]
            if path.endswith("/pulls/7"):
                return _FakeResponse({"title": "Fix", "body": ""})
            if path.endswith("/pulls/7/files"):
                return _FakeResponse(
                    [
                        {
                            "filename": "a.py",
                            "status": "modified",
                            "patch": "@@ -1,1 +1,2 @@\n ctx\n+new",
                        }
                    ]
                )
            if path.endswith("/pulls/7/comments") and method == "GET":
                return _FakeResponse([])
            if path.endswith("/pulls/7/reviews") and method == "POST":
                return _FakeResponse({"id": 1})
            if path.endswith("/issues/7/comments") and method == "GET":
                return _FakeResponse([])
            if path.endswith("/issues/7/comments") and method == "POST":
                return _FakeResponse({"id": 2})
            if url == self.script.OPENCODE_CHAT_URL:
                return _FakeResponse(
                    {"choices": [{"message": {"content": review_json}}]}
                )
            raise AssertionError(f"unexpected request: {method} {url}")

        env = {
            "GITHUB_TOKEN": "gh-token",
            "GITHUB_REPOSITORY": "owner/repo",
            "PR_NUMBER": "7",
            "OPENCODE_API_KEY": "oc-key",
        }
        with (
            patch("sys.stdout", new=io.StringIO()),
            patch("sys.stderr", new=io.StringIO()) as stderr,
        ):
            code = self.script.main(env=env, opener=fake_opener)

        self.assertEqual(code, 0, stderr.getvalue())
        review_posts = [
            r
            for r in requests
            if r[0] == "POST" and r[1].endswith("/pulls/7/reviews")
        ]
        self.assertEqual(len(review_posts), 1)
        payload = json.loads(review_posts[0][2])
        self.assertTrue(
            payload["comments"][0]["body"].startswith("inline issue")
        )
        summary_posts = [
            r
            for r in requests
            if r[0] == "POST" and r[1].endswith("/issues/7/comments")
        ]
        self.assertEqual(len(summary_posts), 1)
        self.assertNotIn("inline issue", summary_posts[0][2])
        self.assertIn("general issue", summary_posts[0][2])

    def test_main_includes_kept_threads_in_prompt_and_suppresses_existing_position(
        self,
    ):
        requests = []
        review_json = json.dumps(
            {
                "approved": True,
                "summary": "Looks good.",
                "issues": [
                    {
                        "file": "a.py",
                        "severity": "medium",
                        "comment": "dup issue",
                        "line": 1,
                        "side": "RIGHT",
                    }
                ],
            }
        )
        existing_comments = [
            {
                "id": 1,
                "body": "Use helper.\n\n<!-- ai-review:inline -->",
                "user": {"login": "github-actions[bot]", "type": "Bot"},
                "path": "a.py",
                "line": 1,
                "side": "RIGHT",
                "created_at": "t1",
            },
            {
                "id": 5,
                "in_reply_to_id": 1,
                "body": "human says fixed",
                "user": {"login": "alice", "type": "User"},
                "created_at": "t2",
            },
        ]

        def fake_opener(req, timeout=0):
            method = req.get_method()
            url = req.full_url
            data = req.data.decode("utf-8") if req.data else ""
            requests.append((method, url, data))
            path = url.split("?", 1)[0]
            if path.endswith("/pulls/7"):
                return _FakeResponse({"title": "Fix", "body": ""})
            if path.endswith("/pulls/7/files"):
                return _FakeResponse(
                    [
                        {
                            "filename": "a.py",
                            "status": "modified",
                            "patch": "@@ -1,1 +1,2 @@\n ctx\n+new",
                        }
                    ]
                )
            if path.endswith("/pulls/7/comments") and method == "GET":
                return _FakeResponse(existing_comments)
            if path.endswith("/issues/7/comments") and method == "GET":
                return _FakeResponse([])
            if path.endswith("/issues/7/comments") and method == "POST":
                return _FakeResponse({"id": 2})
            if url == self.script.OPENCODE_CHAT_URL:
                return _FakeResponse(
                    {"choices": [{"message": {"content": review_json}}]}
                )
            raise AssertionError(f"unexpected request: {method} {url}")

        env = {
            "GITHUB_TOKEN": "gh-token",
            "GITHUB_REPOSITORY": "owner/repo",
            "PR_NUMBER": "7",
            "OPENCODE_API_KEY": "oc-key",
        }
        with (
            patch("sys.stdout", new=io.StringIO()),
            patch("sys.stderr", new=io.StringIO()) as stderr,
        ):
            code = self.script.main(env=env, opener=fake_opener)

        self.assertEqual(code, 0, stderr.getvalue())
        model_requests = [
            data
            for _, url, data in requests
            if url == self.script.OPENCODE_CHAT_URL
        ]
        self.assertEqual(len(model_requests), 1)
        self.assertIn("human says fixed", model_requests[0])
        self.assertIn("EXISTING REVIEW THREADS", model_requests[0])
        self.assertFalse(
            any(
                r[0] == "POST" and r[1].endswith("/pulls/7/reviews")
                for r in requests
            )
        )
        summary_posts = [
            r[2]
            for r in requests
            if r[0] == "POST" and r[1].endswith("/issues/7/comments")
        ]
        self.assertEqual(len(summary_posts), 1)
        self.assertNotIn("dup issue", summary_posts[0])

    def test_main_inline_post_failure_falls_back_to_summary(self):
        requests = []
        review_json = json.dumps(
            {
                "approved": True,
                "summary": "Looks good.",
                "issues": [
                    {"file": "a.py", "comment": "inline issue", "line": 2},
                    {"file": "a.py", "comment": "general issue"},
                ],
            }
        )

        def fake_opener(req, timeout=0):
            method = req.get_method()
            url = req.full_url
            data = req.data.decode("utf-8") if req.data else ""
            requests.append((method, url, data))
            path = url.split("?", 1)[0]
            if path.endswith("/pulls/7"):
                return _FakeResponse({"title": "Fix", "body": ""})
            if path.endswith("/pulls/7/files"):
                return _FakeResponse(
                    [
                        {
                            "filename": "a.py",
                            "status": "modified",
                            "patch": "@@ -1,1 +1,2 @@\n ctx\n+new",
                        }
                    ]
                )
            if path.endswith("/pulls/7/comments") and method == "GET":
                return _FakeResponse([])
            if path.endswith("/pulls/7/reviews") and method == "POST":
                raise self.script.URLError("boom")
            if path.endswith("/issues/7/comments") and method == "GET":
                return _FakeResponse([])
            if path.endswith("/issues/7/comments") and method == "POST":
                return _FakeResponse({"id": 2})
            if url == self.script.OPENCODE_CHAT_URL:
                return _FakeResponse(
                    {"choices": [{"message": {"content": review_json}}]}
                )
            raise AssertionError(f"unexpected request: {method} {url}")

        env = {
            "GITHUB_TOKEN": "gh-token",
            "GITHUB_REPOSITORY": "owner/repo",
            "PR_NUMBER": "7",
            "OPENCODE_API_KEY": "oc-key",
        }
        with (
            patch("sys.stdout", new=io.StringIO()),
            patch("sys.stderr", new=io.StringIO()) as stderr,
        ):
            code = self.script.main(env=env, opener=fake_opener)

        self.assertEqual(code, 0, stderr.getvalue())
        summary_posts = [
            r[2]
            for r in requests
            if r[0] == "POST" and r[1].endswith("/issues/7/comments")
        ]
        self.assertEqual(len(summary_posts), 1)
        self.assertIn("inline issue", summary_posts[0])
        self.assertIn("general issue", summary_posts[0])
        self.assertIn("Warning", stderr.getvalue())

    def test_call_model_plain_text_mode(self):
        captured = {}

        def fake_opener(req, timeout=0):
            captured["payload"] = json.loads(req.data.decode())
            return _FakeResponse({"choices": [{"message": {"content": "Hello"}}]})

        out = self.script._call_model(
            "p",
            api_key="k",
            model="m",
            system_prompt=self.script.REPLY_SYSTEM_PROMPT,
            json_mode=False,
            opener=fake_opener,
        )
        self.assertEqual(out, "Hello")
        self.assertNotIn("response_format", captured["payload"])
        self.assertEqual(
            captured["payload"]["messages"][0]["content"],
            self.script.REPLY_SYSTEM_PROMPT,
        )

    def test_build_reply_prompt_includes_context_and_comment(self):
        p = self.script.build_reply_prompt(
            title="T", body="B", context="ctx text", comment="my question"
        )
        for needle in ("T", "B", "ctx text", "my question"):
            self.assertIn(needle, p)

    def test_is_trusted_author(self):
        pr = {"user": {"login": "owner"}}
        self.assertTrue(
            self.script.is_trusted_author(
                {"author_association": "OWNER", "user": {"login": "a"}}, pr
            )
        )
        self.assertTrue(
            self.script.is_trusted_author({"user": {"login": "owner"}}, pr)
        )
        self.assertFalse(
            self.script.is_trusted_author(
                {"author_association": "NONE", "user": {"login": "x"}}, pr
            )
        )
        self.assertFalse(
            self.script.is_trusted_author({"user": {"login": ""}}, pr)
        )

    def test_reply_marker(self):
        self.assertEqual(
            self.script.reply_marker(555), "<!-- ai-review:reply:555 -->"
        )
        self.assertEqual(
            self.script.reply_marker("555"), "<!-- ai-review:reply:555 -->"
        )

    def test_main_catches_up_unanswered_threads_and_caps(self):
        requests = []
        model_requests = []
        review_json = json.dumps(
            {"approved": True, "summary": "Looks good.", "issues": []}
        )
        comments = []
        for i in range(12):
            comments.append(
                {
                    "id": 100 + i,
                    "body": "Please fix.\n\n<!-- ai-review:inline -->",
                    "user": {"login": "github-actions[bot]", "type": "Bot"},
                    "path": "a.py",
                    "line": 1,
                    "side": "RIGHT",
                    "created_at": f"2027-01-01T00:00:{i:02d}Z",
                }
            )
            comments.append(
                {
                    "id": 200 + i,
                    "in_reply_to_id": 100 + i,
                    "body": f"question {i}",
                    "user": {"login": "alice", "type": "User"},
                    "author_association": "OWNER",
                    "created_at": f"2027-01-01T01:00:{i:02d}Z",
                }
            )

        def fake_opener(req, timeout=0):
            method = req.get_method()
            url = req.full_url
            data = req.data.decode("utf-8") if req.data else ""
            requests.append((method, url, data))
            path = url.split("?", 1)[0]
            if path.endswith("/pulls/7"):
                return _FakeResponse(
                    {
                        "title": "Fix",
                        "body": "Details",
                        "user": {"login": "owner"},
                    }
                )
            if path.endswith("/pulls/7/files"):
                return _FakeResponse(
                    [
                        {
                            "filename": "a.py",
                            "status": "modified",
                            "patch": "@@ -1,1 +1,2 @@\n ctx\n+new",
                        }
                    ]
                )
            if path.endswith("/pulls/7/comments") and method == "GET":
                return _FakeResponse(comments)
            if path.endswith("/issues/7/comments") and method == "GET":
                return _FakeResponse([])
            if path.endswith("/issues/7/comments") and method == "POST":
                return _FakeResponse({"id": 2})
            if path.endswith("/replies") and method == "POST":
                return _FakeResponse({"id": 999})
            if url == self.script.OPENCODE_CHAT_URL:
                model_requests.append(data)
                content = (
                    review_json
                    if len(model_requests) == 1
                    else "replies to thread"
                )
                return _FakeResponse(
                    {"choices": [{"message": {"content": content}}]}
                )
            raise AssertionError(f"unexpected request: {method} {url}")

        env = {
            "GITHUB_TOKEN": "gh-token",
            "GITHUB_REPOSITORY": "owner/repo",
            "PR_NUMBER": "7",
            "OPENCODE_API_KEY": "oc-key",
        }
        with (
            patch("sys.stdout", new=io.StringIO()),
            patch("sys.stderr", new=io.StringIO()) as stderr,
        ):
            code = self.script.main(env=env, opener=fake_opener)

        self.assertEqual(code, 0, stderr.getvalue())
        reply_posts = [
            r
            for r in requests
            if r[0] == "POST" and r[1].endswith("/replies")
        ]
        self.assertEqual(len(reply_posts), 10)
        self.assertEqual(
            [r[1] for r in reply_posts],
            [
                "https://api.github.com/repos/owner/repo/pulls/7/comments/"
                f"{100 + i}/replies"
                for i in range(10)
            ],
        )
        for _, _, data in reply_posts:
            self.assertEqual(json.loads(data), {"body": "replies to thread"})
        self.assertEqual(len(model_requests), 1 + 10)
        for data in model_requests[1:]:
            payload = json.loads(data)
            self.assertNotIn("response_format", payload)
            self.assertEqual(
                payload["messages"][0]["content"],
                self.script.REPLY_SYSTEM_PROMPT,
            )

    def test_main_catch_up_skips_bot_last_untrusted_and_answered(self):
        requests = []
        model_requests = []
        review_json = json.dumps(
            {"approved": True, "summary": "Looks good.", "issues": []}
        )
        comments = [
            {
                "id": 10,
                "body": "Issue one.\n\n<!-- ai-review:inline -->",
                "user": {"login": "github-actions[bot]", "type": "Bot"},
                "path": "a.py",
                "line": 1,
                "side": "RIGHT",
                "created_at": "2027-01-01T00:00:01Z",
            },
            {
                "id": 11,
                "in_reply_to_id": 10,
                "body": "fixed",
                "user": {"login": "alice", "type": "User"},
                "author_association": "OWNER",
                "created_at": "2027-01-01T00:00:02Z",
            },
            {
                "id": 12,
                "in_reply_to_id": 10,
                "body": "Thanks!",
                "user": {"login": "github-actions[bot]", "type": "Bot"},
                "created_at": "2027-01-01T00:00:03Z",
            },
            {
                "id": 20,
                "body": "Issue two.\n\n<!-- ai-review:inline -->",
                "user": {"login": "github-actions[bot]", "type": "Bot"},
                "path": "a.py",
                "line": 2,
                "side": "RIGHT",
                "created_at": "2027-01-01T00:00:04Z",
            },
            {
                "id": 21,
                "in_reply_to_id": 20,
                "body": "why?",
                "user": {"login": "random", "type": "User"},
                "author_association": "NONE",
                "created_at": "2027-01-01T00:00:05Z",
            },
        ]

        def fake_opener(req, timeout=0):
            method = req.get_method()
            url = req.full_url
            data = req.data.decode("utf-8") if req.data else ""
            requests.append((method, url, data))
            path = url.split("?", 1)[0]
            if path.endswith("/pulls/7"):
                return _FakeResponse(
                    {
                        "title": "Fix",
                        "body": "Details",
                        "user": {"login": "owner"},
                    }
                )
            if path.endswith("/pulls/7/files"):
                return _FakeResponse(
                    [
                        {
                            "filename": "a.py",
                            "status": "modified",
                            "patch": "@@ -1,1 +1,2 @@\n ctx\n+new",
                        }
                    ]
                )
            if path.endswith("/pulls/7/comments") and method == "GET":
                return _FakeResponse(comments)
            if path.endswith("/issues/7/comments") and method == "GET":
                return _FakeResponse([])
            if path.endswith("/issues/7/comments") and method == "POST":
                return _FakeResponse({"id": 2})
            if path.endswith("/replies") and method == "POST":
                return _FakeResponse({"id": 999})
            if url == self.script.OPENCODE_CHAT_URL:
                model_requests.append(data)
                return _FakeResponse(
                    {"choices": [{"message": {"content": review_json}}]}
                )
            raise AssertionError(f"unexpected request: {method} {url}")

        env = {
            "GITHUB_TOKEN": "gh-token",
            "GITHUB_REPOSITORY": "owner/repo",
            "PR_NUMBER": "7",
            "OPENCODE_API_KEY": "oc-key",
        }
        with (
            patch("sys.stdout", new=io.StringIO()),
            patch("sys.stderr", new=io.StringIO()) as stderr,
        ):
            code = self.script.main(env=env, opener=fake_opener)

        self.assertEqual(code, 0, stderr.getvalue())
        self.assertEqual(len(model_requests), 1)
        reply_posts = [
            r
            for r in requests
            if r[0] == "POST" and r[1].endswith("/replies")
        ]
        self.assertEqual(reply_posts, [])

    def test_main_catch_up_failure_does_not_change_exit_or_stop_others(self):
        requests = []
        model_requests = []
        review_json = json.dumps(
            {"approved": True, "summary": "Looks good.", "issues": []}
        )
        comments = []
        for i in range(2):
            comments.append(
                {
                    "id": 100 + i,
                    "body": "Please fix.\n\n<!-- ai-review:inline -->",
                    "user": {"login": "github-actions[bot]", "type": "Bot"},
                    "path": "a.py",
                    "line": 1 + i,
                    "side": "RIGHT",
                    "created_at": f"2027-01-01T00:00:0{i + 1}Z",
                }
            )
            comments.append(
                {
                    "id": 200 + i,
                    "in_reply_to_id": 100 + i,
                    "body": f"question {i}",
                    "user": {"login": "alice", "type": "User"},
                    "author_association": "OWNER",
                    "created_at": f"2027-01-01T01:00:0{i + 1}Z",
                }
            )

        def fake_opener(req, timeout=0):
            method = req.get_method()
            url = req.full_url
            data = req.data.decode("utf-8") if req.data else ""
            requests.append((method, url, data))
            path = url.split("?", 1)[0]
            if path.endswith("/pulls/7"):
                return _FakeResponse(
                    {
                        "title": "Fix",
                        "body": "Details",
                        "user": {"login": "owner"},
                    }
                )
            if path.endswith("/pulls/7/files"):
                return _FakeResponse(
                    [
                        {
                            "filename": "a.py",
                            "status": "modified",
                            "patch": "@@ -1,1 +1,2 @@\n ctx\n+new",
                        }
                    ]
                )
            if path.endswith("/pulls/7/comments") and method == "GET":
                return _FakeResponse(comments)
            if path.endswith("/issues/7/comments") and method == "GET":
                return _FakeResponse([])
            if path.endswith("/issues/7/comments") and method == "POST":
                return _FakeResponse({"id": 2})
            if path.endswith("/replies") and method == "POST":
                return _FakeResponse({"id": 999})
            if url == self.script.OPENCODE_CHAT_URL:
                model_requests.append(data)
                if len(model_requests) == 1:
                    return _FakeResponse(
                        {"choices": [{"message": {"content": review_json}}]}
                    )
                if len(model_requests) == 2:
                    raise self.script.URLError("boom")
                return _FakeResponse(
                    {"choices": [{"message": {"content": "ok"}}]}
                )
            raise AssertionError(f"unexpected request: {method} {url}")

        env = {
            "GITHUB_TOKEN": "gh-token",
            "GITHUB_REPOSITORY": "owner/repo",
            "PR_NUMBER": "7",
            "OPENCODE_API_KEY": "oc-key",
        }
        with (
            patch("sys.stdout", new=io.StringIO()) as stdout,
            patch("sys.stderr", new=io.StringIO()) as stderr,
        ):
            code = self.script.main(env=env, opener=fake_opener)

        self.assertEqual(code, 0, stderr.getvalue())
        self.assertIn("Warning", stderr.getvalue())
        self.assertIn("AI Review: Approved", stdout.getvalue())
        reply_posts = [
            r
            for r in requests
            if r[0] == "POST" and r[1].endswith("/replies")
        ]
        self.assertEqual(len(reply_posts), 1)
        self.assertEqual(
            reply_posts[0][1],
            "https://api.github.com/repos/owner/repo/pulls/7/comments/101/replies",
        )
        self.assertEqual(json.loads(reply_posts[0][2]), {"body": "ok"})


class DiffAnnotationTest(unittest.TestCase):
    def setUp(self):
        self.script = _load_script()

    def test_build_diff_annotates_lines(self):
        files = [{"filename": "a.py", "status": "modified",
                  "patch": "@@ -1,3 +1,4 @@\n context\n-removed\n+added one\n+added two\n"}]
        diff = self.script.build_diff(files)
        self.assertIn("@@ -1,3 +1,4 @@", diff)
        self.assertIn("     1 context", diff)
        self.assertIn("-    2 removed", diff)
        self.assertIn("+    2 added one", diff)
        self.assertIn("+    3 added two", diff)

    def test_diff_line_positions_parses_hunks_and_edge_cases(self):
        files = [
            {"filename": "a.py", "patch": "@@ -1,3 +1,4 @@\n context\n-removed\n+added one\n+added two\n"},
            {"filename": "b.py", "patch": "@@ -5 +5 @@\n-old\n+new\n\\ No newline at end of file\n"},
            {"filename": "c.py", "patch": "@@ -1,2 +1,2 @@\r\n ctx\r\n-x\r\n+y\r\n"},
            {"filename": "img.png", "status": "added"},
            {"filename": "empty.py", "patch": ""},
        ]
        positions = self.script.diff_line_positions(files)
        self.assertEqual(positions["a.py"],
                         {("RIGHT", 1), ("LEFT", 1), ("LEFT", 2), ("RIGHT", 2), ("RIGHT", 3)})
        self.assertEqual(positions["b.py"], {("RIGHT", 5), ("LEFT", 5)})
        self.assertEqual(positions["c.py"],
                         {("RIGHT", 1), ("LEFT", 1), ("LEFT", 2), ("RIGHT", 2)})
        self.assertNotIn("img.png", positions)
        self.assertNotIn("empty.py", positions)


class ThreadHelpersTest(unittest.TestCase):
    def setUp(self):
        self.script = _load_script()
        self.IM = self.script.INLINE_MARKER

    def test_is_bot_user(self):
        self.assertTrue(self.script._is_bot_user({"login": "github-actions[bot]"}))
        self.assertTrue(self.script._is_bot_user({"login": "dependabot[bot]"}))
        self.assertTrue(self.script._is_bot_user({"login": "x", "type": "Bot"}))
        self.assertFalse(self.script._is_bot_user({"login": "alice", "type": "User"}))
        self.assertFalse(self.script._is_bot_user(None))

    def test_group_review_threads_and_bot_inline_threads(self):
        comments = [
            {"id": 1, "body": "Use helper.\n\n" + self.IM, "user": {"login": "github-actions[bot]", "type": "Bot"},
             "path": "a.py", "line": 3, "side": "RIGHT", "created_at": "2027-01-01T00:00:01Z"},
            {"id": 5, "in_reply_to_id": 1, "body": "fixed", "user": {"login": "alice"},
             "created_at": "2027-01-01T00:00:02Z"},
            {"id": 6, "in_reply_to_id": 1, "body": "thanks", "user": {"login": "github-actions[bot]"},
             "created_at": "2027-01-01T00:00:03Z"},
            {"id": 2, "body": "human root", "user": {"login": "alice"}},
            {"id": 3, "body": "old\n\n" + self.IM, "user": {"login": "github-actions[bot]"},
             "path": "b.py", "line": 4, "side": "LEFT"},
        ]
        threads = self.script.bot_inline_threads(comments)
        self.assertEqual([ [c["id"] for c in t] for t in threads ], [[1, 5, 6], [3]])
        self.assertTrue(self.script.thread_has_human_reply(threads[0]))
        self.assertFalse(self.script.thread_has_human_reply(threads[1]))

    def test_thread_positions_and_format_thread_text(self):
        threads = [
            [{"id": 1, "body": "b", "user": {"login": "github-actions[bot]"},
              "path": "a.py", "line": 3, "side": "right"},
             {"id": 2, "in_reply_to_id": 1, "body": "r", "user": {"login": "alice"}}],
            [{"id": 3, "body": "x", "user": {"login": "github-actions[bot]"}, "line": None}],
        ]
        self.assertEqual(self.script.thread_positions(threads), {("a.py", "RIGHT", 3)})
        text = self.script.format_thread_text(threads[0])
        self.assertIn("a.py:3 (RIGHT)", text)
        self.assertIn("alice: r", text)

    def test_thread_helpers_tolerate_missing_fields(self):
        comments = [{"id": 1}, {"body": "no id"}, {"id": 2, "in_reply_to_id": 1, "body": None}]
        threads = self.script.bot_inline_threads(comments)
        self.assertEqual(threads, [])
        text = self.script.format_thread_text([{"id": 2, "user": None, "body": None}])
        self.assertIn("unknown:", text)

    def test_cap_context(self):
        self.assertEqual(self.script.cap_context("short", 100), "short")
        self.assertEqual(self.script.cap_context("abcdefghij", 5),
                         "[earlier context truncated]\nfghij")


if __name__ == "__main__":
    unittest.main()
