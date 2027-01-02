import base64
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
    PR = {
        "title": "T",
        "body": "B",
        "state": "open",
        "user": {"login": "owner"},
        "head": {"repo": {"full_name": "owner/repo"}},
    }

    def setUp(self):
        self.script = _load_script()
        sleep_patch = patch.object(self.script.time, "sleep", lambda seconds: None)
        sleep_patch.start()
        self.addCleanup(sleep_patch.stop)

    def _reply_env(self, **overrides):
        env = {
            "GITHUB_TOKEN": "gh-token",
            "GITHUB_REPOSITORY": "owner/repo",
            "PR_NUMBER": "7",
            "OPENCODE_API_KEY": "oc-key",
            "EVENT_NAME": "issue_comment",
            "COMMENT_ID": "555",
        }
        env.update(overrides)
        return env

    def _reply_opener(self, routes, model=None, requests=None):
        def fake_opener(req, timeout=0):
            method = req.get_method()
            url = req.full_url
            data = req.data.decode("utf-8") if req.data else ""
            if requests is not None:
                requests.append((method, url, data))
            if url == self.script.OPENCODE_CHAT_URL:
                if model is None:
                    raise AssertionError(f"unexpected model call: {data}")
                if callable(model):
                    content = model(req, data)
                    return _FakeResponse(
                        {"choices": [{"message": {"content": content}}]}
                    )
                if isinstance(model, BaseException):
                    raise model
                return _FakeResponse(
                    {"choices": [{"message": {"content": model}}]}
                )
            path = url.split("?", 1)[0]
            for (route_method, suffix), response in routes.items():
                if route_method != method or not path.endswith(suffix):
                    continue
                if callable(response):
                    return _FakeResponse(response(req, data))
                if isinstance(response, BaseException):
                    raise response
                return _FakeResponse(response)
            if url == self.script.GITHUB_GRAPHQL_URL:
                return _FakeResponse({"data": {"repository": {"pullRequest": {"reviewThreads": {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": []}}}}})
            raise AssertionError(f"unexpected request: {method} {url}")

        return fake_opener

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
            if url == self.script.GITHUB_GRAPHQL_URL:
                return _FakeResponse({"data": {"repository": {"pullRequest": {"reviewThreads": {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": []}}}}})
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
            if url == self.script.GITHUB_GRAPHQL_URL:
                return _FakeResponse({"data": {"repository": {"pullRequest": {"reviewThreads": {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": []}}}}})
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
            if url == self.script.GITHUB_GRAPHQL_URL:
                return _FakeResponse({"data": {"repository": {"pullRequest": {"reviewThreads": {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": []}}}}})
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
            if url == self.script.GITHUB_GRAPHQL_URL:
                return _FakeResponse({"data": {"repository": {"pullRequest": {"reviewThreads": {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": []}}}}})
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

    def test_fetch_review_threads_maps_roots_and_paginates(self):
        requests = []

        def fake_opener(req, timeout=0):
            payload = json.loads(req.data.decode("utf-8")) if req.data else {}
            requests.append(payload)
            if len(requests) == 1:
                return _FakeResponse({"data": {"repository": {"pullRequest": {"reviewThreads": {
                    "pageInfo": {"hasNextPage": True, "endCursor": "c1"},
                    "nodes": [
                        {"id": "PRRT_1", "isResolved": False, "comments": {"nodes": [{"databaseId": 101}]}},
                        {"id": "PRRT_2", "isResolved": True, "comments": {"nodes": [{"databaseId": 102}]}},
                    ],
                }}}}})
            return _FakeResponse({"data": {"repository": {"pullRequest": {"reviewThreads": {
                "pageInfo": {"hasNextPage": False, "endCursor": None},
                "nodes": [{"id": "PRRT_3", "isResolved": False, "comments": {"nodes": [{"databaseId": 103}]}}],
            }}}}})

        threads = self.script.fetch_review_threads(
            repo="owner/repo", number="7", token="t", opener=fake_opener
        )
        self.assertEqual(
            threads,
            {
                101: {"thread_id": "PRRT_1", "is_resolved": False},
                102: {"thread_id": "PRRT_2", "is_resolved": True},
                103: {"thread_id": "PRRT_3", "is_resolved": False},
            },
        )
        self.assertEqual(requests[0]["variables"], {"owner": "owner", "name": "repo", "number": 7})
        self.assertEqual(requests[1]["variables"]["after"], "c1")

    def test_resolve_addressed_threads_resolves_only_listed_open_bot_threads(self):
        resolved = []

        def fake_opener(req, timeout=0):
            payload = json.loads(req.data.decode("utf-8"))
            if "resolveReviewThread" in payload["query"]:
                resolved.append(payload["variables"]["threadId"])
                return _FakeResponse({"data": {"resolveReviewThread": {"thread": {"isResolved": True}}}})
            return _FakeResponse({"data": {"repository": {"pullRequest": {"reviewThreads": {
                "pageInfo": {"hasNextPage": False},
                "nodes": [
                    {"id": "PRRT_1", "isResolved": False, "comments": {"nodes": [{"databaseId": 101}]}},
                    {"id": "PRRT_2", "isResolved": False, "comments": {"nodes": [{"databaseId": 102}]}},
                    {"id": "PRRT_3", "isResolved": True, "comments": {"nodes": [{"databaseId": 103}]}},
                    {"id": "PRRT_H", "isResolved": False, "comments": {"nodes": [{"databaseId": 201}]}},
                ],
            }}}}})

        review_comments = [
            {"id": 101, "body": "x\n\n<!-- ai-review:inline -->", "user": {"login": "github-actions[bot]"}},
            {"id": 102, "body": "y\n\n<!-- ai-review:inline -->", "user": {"login": "github-actions[bot]"}},
            {"id": 103, "body": "z\n\n<!-- ai-review:inline -->", "user": {"login": "github-actions[bot]"}},
            {"id": 201, "body": "human", "user": {"login": "alice"}},
        ]
        self.script.resolve_addressed_threads(
            repo="owner/repo", number="7", token="t", review_comments=review_comments,
            resolved_thread_ids=[101, 102, 103, 201, 999], opener=fake_opener,
        )
        self.assertEqual(resolved, ["PRRT_1", "PRRT_2"])

    def test_resolve_addressed_threads_warns_on_mutation_failure(self):
        def fake_opener(req, timeout=0):
            payload = json.loads(req.data.decode("utf-8"))
            if "resolveReviewThread" in payload["query"]:
                raise self.script.URLError("boom")
            return _FakeResponse({"data": {"repository": {"pullRequest": {"reviewThreads": {
                "pageInfo": {"hasNextPage": False},
                "nodes": [{"id": "PRRT_1", "isResolved": False, "comments": {"nodes": [{"databaseId": 101}]}}],
            }}}}})

        review_comments = [
            {"id": 101, "body": "x\n\n<!-- ai-review:inline -->", "user": {"login": "github-actions[bot]"}},
        ]
        with patch("sys.stderr", new=io.StringIO()) as stderr:
            self.script.resolve_addressed_threads(
                repo="owner/repo", number="7", token="t", review_comments=review_comments,
                resolved_thread_ids=[101], opener=fake_opener,
            )
        self.assertIn("Warning", stderr.getvalue())

    def test_post_inline_review_posts_review_only(self):
        requests = []

        def fake_opener(req, timeout=0):
            data = req.data.decode("utf-8") if req.data else ""
            requests.append((req.get_method(), req.full_url, data))
            if req.full_url.endswith("/pulls/7/reviews"):
                return _FakeResponse({"id": 1})
            raise AssertionError(req.full_url)

        issues = [
            {"file": "a.py", "severity": "medium", "comment": "new",
             "line": 3, "side": "RIGHT"}
        ]
        self.script.post_inline_review(
            base_url="https://api.github.com/repos/o/r",
            number="7",
            token="t",
            issues=issues,
            opener=fake_opener,
        )
        self.assertEqual(
            [r for r in requests if r[0] == "DELETE"],
            [],
        )
        payload = json.loads([r[2] for r in requests if r[0] == "POST"][0])
        self.assertEqual(payload["event"], "COMMENT")
        c = payload["comments"][0]
        self.assertEqual((c["path"], c["line"], c["side"]), ("a.py", 3, "RIGHT"))
        self.assertIn("<!-- ai-review:inline -->", c["body"])

    def test_main_keeps_open_bot_thread_when_no_new_inline_issues(self):
        requests = []
        review_json = json.dumps(
            {"approved": True, "summary": "Fixed now.", "issues": []}
        )
        existing_comments = [
            {
                "id": 10,
                "body": "old\n\n<!-- ai-review:inline -->",
                "user": {"login": "github-actions[bot]", "type": "Bot"},
                "path": "a.py",
                "line": 1,
                "side": "RIGHT",
                "created_at": "2027-01-01T00:00:01Z",
            }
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
                    [{"filename": "a.py", "status": "modified", "patch": "@@ -1,1 +1,2 @@\n ctx\n+new"}]
                )
            if path.endswith("/pulls/7/comments") and method == "GET":
                return _FakeResponse(existing_comments)
            if path.endswith("/pulls/7/reviews") and method == "POST":
                raise AssertionError("no new review should be posted")
            if path.endswith("/issues/7/comments") and method == "GET":
                return _FakeResponse([])
            if path.endswith("/issues/7/comments") and method == "POST":
                return _FakeResponse({"id": 2})
            if url == self.script.OPENCODE_CHAT_URL:
                return _FakeResponse(
                    {"choices": [{"message": {"content": review_json}}]}
                )
            if url == self.script.GITHUB_GRAPHQL_URL:
                return _FakeResponse({"data": {"repository": {"pullRequest": {"reviewThreads": {
                    "pageInfo": {"hasNextPage": False, "endCursor": None},
                    "nodes": [{"id": "PRRT_10", "isResolved": False, "comments": {"nodes": [{"databaseId": 10}]}}],
                }}}}})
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
        self.assertEqual([r for r in requests if r[0] == "DELETE"], [])
        model_requests = [
            data for method, url, data in requests if url == self.script.OPENCODE_CHAT_URL
        ]
        self.assertIn("THREAD 10:", model_requests[0])
        summary_posts = [
            data
            for method, url, data in requests
            if method == "POST" and url.endswith("/issues/7/comments")
        ]
        self.assertEqual(len(summary_posts), 1)
        self.assertIn("Fixed now.", summary_posts[0])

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
            if url == self.script.GITHUB_GRAPHQL_URL:
                return _FakeResponse({"data": {"repository": {"pullRequest": {"reviewThreads": {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": []}}}}})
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
            if url == self.script.GITHUB_GRAPHQL_URL:
                return _FakeResponse({"data": {"repository": {"pullRequest": {"reviewThreads": {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": []}}}}})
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
            if url == self.script.GITHUB_GRAPHQL_URL:
                return _FakeResponse({"data": {"repository": {"pullRequest": {"reviewThreads": {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": []}}}}})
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
            if url == self.script.GITHUB_GRAPHQL_URL:
                return _FakeResponse({"data": {"repository": {"pullRequest": {"reviewThreads": {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": []}}}}})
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
            if url == self.script.GITHUB_GRAPHQL_URL:
                return _FakeResponse({"data": {"repository": {"pullRequest": {"reviewThreads": {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": []}}}}})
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

    def test_catch_up_replies_stops_when_wall_clock_budget_exceeded(self):
        requests = []

        def fake_opener(req, timeout=0):
            requests.append((req.get_method(), req.full_url))
            raise AssertionError(
                f"unexpected network request: {req.get_method()} {req.full_url}"
            )

        comments = [
            {
                "id": 10,
                "body": "Please fix.\n\n<!-- ai-review:inline -->",
                "user": {"login": "github-actions[bot]", "type": "Bot"},
                "path": "a.py",
                "line": 1,
                "side": "RIGHT",
                "created_at": "2027-01-01T00:00:01Z",
            },
            {
                "id": 11,
                "in_reply_to_id": 10,
                "body": "why?",
                "user": {"login": "alice", "type": "User"},
                "author_association": "OWNER",
                "created_at": "2027-01-01T00:00:02Z",
            },
        ]
        # First call sets the start timestamp; the next check is past budget.
        times = iter([0.0, self.script.MAX_CATCHUP_SECONDS + 1.0])
        with patch("sys.stderr", new=io.StringIO()) as stderr:
            self.script.catch_up_replies(
                base_url="https://api.github.com/repos/owner/repo",
                number="7",
                token="t",
                pr={"title": "Fix", "body": "", "user": {"login": "owner"}},
                comments=comments,
                api_key="oc-key",
                model="m",
                opener=fake_opener,
                clock=lambda: next(times),
            )
        self.assertEqual(requests, [])
        self.assertIn("Warning", stderr.getvalue())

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
                if len(model_requests) <= 4:
                    raise self.script.URLError("boom")
                return _FakeResponse(
                    {"choices": [{"message": {"content": "ok"}}]}
                )
            if url == self.script.GITHUB_GRAPHQL_URL:
                return _FakeResponse({"data": {"repository": {"pullRequest": {"reviewThreads": {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": []}}}}})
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

    def test_reply_main_issue_comment_mention_posts_marker_reply(self):
        requests = []
        comment = {
            "id": 555,
            "body": "@ai-review explain",
            "user": {"login": "alice", "type": "User"},
            "author_association": "OWNER",
        }
        opener = self._reply_opener(
            {
                ("GET", "/pulls/7"): self.PR,
                ("GET", "/issues/comments/555"): comment,
                ("GET", "/issues/7/comments"): [],
                ("GET", "/pulls/7/comments"): [],
                ("POST", "/issues/7/comments"): {"id": 1},
            },
            model="Because X.",
            requests=requests,
        )
        with patch("sys.stderr", new=io.StringIO()) as stderr:
            code = self.script.reply_main(env=self._reply_env(), opener=opener)
        self.assertEqual(code, 0, stderr.getvalue())
        posts = [
            json.loads(data)
            for method, url, data in requests
            if method == "POST" and url.endswith("/issues/7/comments")
        ]
        self.assertEqual(
            posts, [{"body": "<!-- ai-review:reply:555 -->\nBecause X."}]
        )

    def test_reply_main_issue_comment_skips_without_mention(self):
        requests = []
        opener = self._reply_opener(
            {
                ("GET", "/pulls/7"): self.PR,
                ("GET", "/issues/comments/555"): {
                    "id": 555,
                    "body": "just chatting",
                    "user": {"login": "alice", "type": "User"},
                    "author_association": "OWNER",
                },
            },
            requests=requests,
        )
        with patch("sys.stderr", new=io.StringIO()) as stderr:
            code = self.script.reply_main(env=self._reply_env(), opener=opener)
        self.assertEqual(code, 0, stderr.getvalue())
        self.assertFalse(
            any(url == self.script.OPENCODE_CHAT_URL for _, url, _ in requests)
        )
        self.assertFalse(any(method == "POST" for method, _, _ in requests))

    def test_reply_main_skips_bot_and_untrusted_authors(self):
        cases = [
            (
                "bot",
                {
                    "id": 555,
                    "body": "@ai-review explain",
                    "user": {"login": "github-actions[bot]", "type": "Bot"},
                    "author_association": "OWNER",
                },
            ),
            (
                "untrusted",
                {
                    "id": 555,
                    "body": "@ai-review explain",
                    "user": {"login": "stranger"},
                    "author_association": "NONE",
                },
            ),
        ]
        for name, comment in cases:
            with self.subTest(name=name):
                requests = []
                opener = self._reply_opener(
                    {
                        ("GET", "/pulls/7"): self.PR,
                        ("GET", "/issues/comments/555"): comment,
                    },
                    requests=requests,
                )
                with patch("sys.stderr", new=io.StringIO()) as stderr:
                    code = self.script.reply_main(
                        env=self._reply_env(), opener=opener
                    )
                self.assertEqual(code, 0, stderr.getvalue())
                self.assertFalse(
                    any(
                        url == self.script.OPENCODE_CHAT_URL
                        for _, url, _ in requests
                    )
                )
                self.assertFalse(any(m == "POST" for m, _, _ in requests))

    def test_reply_main_issue_comment_skips_already_replied(self):
        requests = []
        opener = self._reply_opener(
            {
                ("GET", "/pulls/7"): self.PR,
                ("GET", "/issues/comments/555"): {
                    "id": 555,
                    "body": "@ai-review explain",
                    "user": {"login": "alice", "type": "User"},
                    "author_association": "OWNER",
                },
                ("GET", "/issues/7/comments"): [
                    {
                        "id": 9,
                        "body": "<!-- ai-review:reply:555 -->\nold",
                        "user": {"login": "github-actions[bot]"},
                    }
                ],
            },
            requests=requests,
        )
        with patch("sys.stderr", new=io.StringIO()) as stderr:
            code = self.script.reply_main(env=self._reply_env(), opener=opener)
        self.assertEqual(code, 0, stderr.getvalue())
        self.assertFalse(
            any(url == self.script.OPENCODE_CHAT_URL for _, url, _ in requests)
        )
        self.assertFalse(any(m == "POST" for m, _, _ in requests))

    def test_reply_main_issue_comment_prompt_has_conversation_and_inline_threads(
        self,
    ):
        requests = []
        model_payloads = []

        def model_fn(req, data):
            model_payloads.append(json.loads(data))
            return "Reply."

        opener = self._reply_opener(
            {
                ("GET", "/pulls/7"): self.PR,
                ("GET", "/issues/comments/555"): {
                    "id": 555,
                    "body": "@ai-review what changed?",
                    "user": {"login": "alice", "type": "User"},
                    "author_association": "OWNER",
                },
                ("GET", "/issues/7/comments"): [
                    {
                        "id": 1,
                        "body": "earlier note",
                        "user": {"login": "bob"},
                        "created_at": "t1",
                    }
                ],
                ("GET", "/pulls/7/comments"): [
                    {
                        "id": 10,
                        "body": "Use helper.\n\n<!-- ai-review:inline -->",
                        "user": {
                            "login": "github-actions[bot]",
                            "type": "Bot",
                        },
                        "path": "a.py",
                        "line": 3,
                        "side": "RIGHT",
                        "created_at": "t2",
                    },
                    {
                        "id": 11,
                        "in_reply_to_id": 10,
                        "body": "I updated it",
                        "user": {"login": "bob", "type": "User"},
                        "created_at": "t3",
                    },
                ],
                ("POST", "/issues/7/comments"): {"id": 2},
            },
            model=model_fn,
            requests=requests,
        )
        with patch("sys.stderr", new=io.StringIO()) as stderr:
            code = self.script.reply_main(env=self._reply_env(), opener=opener)
        self.assertEqual(code, 0, stderr.getvalue())
        self.assertEqual(len(model_payloads), 1)
        user_content = model_payloads[0]["messages"][1]["content"]
        self.assertIn("earlier note", user_content)
        self.assertIn("Use helper.", user_content)
        self.assertIn("bob: I updated it", user_content)
        self.assertLess(
            user_content.index("earlier note"),
            user_content.index("Use helper."),
        )

    def test_reply_main_review_comment_replies_in_thread_at_root(self):
        requests = []
        model_payloads = []

        def model_fn(req, data):
            model_payloads.append(json.loads(data))
            return "Done."

        comment = {
            "id": 601,
            "in_reply_to_id": 600,
            "body": "why?",
            "user": {"login": "alice", "type": "User"},
            "author_association": "OWNER",
            "created_at": "t2",
        }
        root = {
            "id": 600,
            "body": "Use helper.\n\n<!-- ai-review:inline -->",
            "user": {"login": "github-actions[bot]", "type": "Bot"},
            "path": "a.py",
            "line": 3,
            "side": "RIGHT",
            "created_at": "t1",
        }
        opener = self._reply_opener(
            {
                ("GET", "/pulls/7"): self.PR,
                ("GET", "/pulls/comments/601"): comment,
                ("GET", "/pulls/comments/600"): root,
                ("GET", "/pulls/7/comments"): [root, comment],
                ("POST", "/pulls/7/comments/600/replies"): {"id": 602},
            },
            model=model_fn,
            requests=requests,
        )
        with patch("sys.stderr", new=io.StringIO()) as stderr:
            code = self.script.reply_main(
                env=self._reply_env(
                    EVENT_NAME="pull_request_review_comment",
                    COMMENT_ID="601",
                ),
                opener=opener,
            )
        self.assertEqual(code, 0, stderr.getvalue())
        posts = [
            (url, json.loads(data))
            for method, url, data in requests
            if method == "POST" and url != self.script.OPENCODE_CHAT_URL
        ]
        self.assertEqual(
            posts,
            [
                (
                    "https://api.github.com/repos/owner/repo/pulls/7/"
                    "comments/600/replies",
                    {"body": "Done."},
                )
            ],
        )
        self.assertEqual(len(model_payloads), 1)
        user_content = model_payloads[0]["messages"][1]["content"]
        self.assertIn("Use helper.", user_content)
        self.assertIn("why?", user_content)

    def test_reply_main_review_comment_skips_non_reply_or_not_last_or_human_root(
        self,
    ):
        bot_root = {
            "id": 600,
            "body": "Use helper.\n\n<!-- ai-review:inline -->",
            "user": {"login": "github-actions[bot]", "type": "Bot"},
            "path": "a.py",
            "line": 3,
            "side": "RIGHT",
            "created_at": "t1",
        }
        later = {
            "id": 602,
            "in_reply_to_id": 600,
            "body": "follow-up",
            "user": {"login": "alice", "type": "User"},
            "author_association": "OWNER",
            "created_at": "t3",
        }
        comment = {
            "id": 601,
            "in_reply_to_id": 600,
            "body": "why?",
            "user": {"login": "alice", "type": "User"},
            "author_association": "OWNER",
            "created_at": "t2",
        }

        def run_case(name, case_comment, root, thread_comments):
            with self.subTest(name=name):
                requests = []
                routes = {
                    ("GET", "/pulls/7"): self.PR,
                    ("GET", "/pulls/comments/601"): case_comment,
                }
                if root is not None:
                    routes[("GET", "/pulls/comments/600")] = root
                if thread_comments is not None:
                    routes[("GET", "/pulls/7/comments")] = thread_comments
                opener = self._reply_opener(routes, requests=requests)
                with patch("sys.stderr", new=io.StringIO()) as stderr:
                    code = self.script.reply_main(
                        env=self._reply_env(
                            EVENT_NAME="pull_request_review_comment",
                            COMMENT_ID="601",
                        ),
                        opener=opener,
                    )
                self.assertEqual(code, 0, stderr.getvalue())
                self.assertFalse(
                    any(
                        url == self.script.OPENCODE_CHAT_URL
                        for _, url, _ in requests
                    )
                )
                self.assertFalse(any(m == "POST" for m, _, _ in requests))

        non_reply = {
            k: v for k, v in comment.items() if k != "in_reply_to_id"
        }
        run_case("non-reply", non_reply, None, None)
        run_case("not-last", comment, bot_root, [bot_root, comment, later])
        human_root = {
            **bot_root,
            "user": {"login": "owner", "type": "User"},
        }
        run_case("human-root", comment, human_root, None)

    def test_reply_main_skips_closed_pr_and_fork(self):
        closed_pr = {**self.PR, "state": "closed"}
        fork_pr = {
            **self.PR,
            "head": {"repo": {"full_name": "other/repo"}},
        }
        for name, pr in (("closed", closed_pr), ("fork", fork_pr)):
            with self.subTest(name=name):
                requests = []
                opener = self._reply_opener(
                    {("GET", "/pulls/7"): pr}, requests=requests
                )
                with patch("sys.stderr", new=io.StringIO()) as stderr:
                    code = self.script.reply_main(
                        env=self._reply_env(), opener=opener
                    )
                self.assertEqual(code, 0, stderr.getvalue())
                self.assertFalse(
                    any(
                        "/issues/comments/555" in url
                        for _, url, _ in requests
                    )
                )
                self.assertFalse(
                    any(
                        url == self.script.OPENCODE_CHAT_URL
                        for _, url, _ in requests
                    )
                )
                self.assertFalse(any(m == "POST" for m, _, _ in requests))

        requests = []
        opener = self._reply_opener(
            {
                ("GET", "/pulls/7"): fork_pr,
                ("GET", "/issues/comments/555"): {
                    "id": 555,
                    "body": "@ai-review explain",
                    "user": {"login": "alice", "type": "User"},
                    "author_association": "OWNER",
                },
                ("GET", "/issues/7/comments"): [],
                ("GET", "/pulls/7/comments"): [],
                ("POST", "/issues/7/comments"): {"id": 1},
            },
            model="Because X.",
            requests=requests,
        )
        with patch("sys.stderr", new=io.StringIO()) as stderr:
            code = self.script.reply_main(
                env=self._reply_env(REJECT_FORKS="false"), opener=opener
            )
        self.assertEqual(code, 0, stderr.getvalue())
        posts = [
            json.loads(data)
            for method, url, data in requests
            if method == "POST" and url.endswith("/issues/7/comments")
        ]
        self.assertEqual(
            posts, [{"body": "<!-- ai-review:reply:555 -->\nBecause X."}]
        )

    def test_reply_main_not_found_pr_skips_and_deleted_root_comment_skips(
        self,
    ):
        not_found_pr = self.script.HTTPError(
            "https://api.github.com/repos/owner/repo/pulls/7",
            404,
            "Not Found",
            None,
            None,
        )
        requests = []
        opener = self._reply_opener(
            {("GET", "/pulls/7"): not_found_pr}, requests=requests
        )
        with patch("sys.stderr", new=io.StringIO()) as stderr:
            code = self.script.reply_main(env=self._reply_env(), opener=opener)
        self.assertEqual(code, 0, stderr.getvalue())
        self.assertEqual(
            [r for r in requests if r[0] == "POST"], []
        )

        comment = {
            "id": 601,
            "in_reply_to_id": 600,
            "body": "why?",
            "user": {"login": "alice", "type": "User"},
            "author_association": "OWNER",
        }
        missing_root = self.script.HTTPError(
            "https://api.github.com/repos/owner/repo/pulls/comments/600",
            404,
            "Not Found",
            None,
            None,
        )
        requests = []
        opener = self._reply_opener(
            {
                ("GET", "/pulls/7"): self.PR,
                ("GET", "/pulls/comments/601"): comment,
                ("GET", "/pulls/comments/600"): missing_root,
            },
            requests=requests,
        )
        with patch("sys.stderr", new=io.StringIO()) as stderr:
            code = self.script.reply_main(
                env=self._reply_env(
                    EVENT_NAME="pull_request_review_comment",
                    COMMENT_ID="601",
                ),
                opener=opener,
            )
        self.assertEqual(code, 0, stderr.getvalue())
        self.assertFalse(
            any(url == self.script.OPENCODE_CHAT_URL for _, url, _ in requests)
        )
        self.assertFalse(any(m == "POST" for m, _, _ in requests))

    def test_http_json_raises_github_http_error_with_status(self):
        self.assertTrue(
            issubclass(self.script.GitHubHttpError, RuntimeError)
        )
        not_found = self.script.HTTPError(
            "https://api.github.com/x",
            404,
            "Not Found",
            None,
            None,
        )
        with self.assertRaises(self.script.GitHubHttpError) as ctx:
            self.script._http_json(
                "https://api.github.com/x",
                opener=self._reply_opener({("GET", "/x"): not_found}),
            )
        self.assertEqual(ctx.exception.status, 404)
        self.assertIn("HTTP 404 from https://api.github.com/x:", str(ctx.exception))

    def test_reply_main_model_failure_exits_without_comment(self):
        cases = [
            ("network", self.script.URLError("boom")),
            ("empty", "   "),
        ]
        for name, model in cases:
            with self.subTest(name=name):
                requests = []
                opener = self._reply_opener(
                    {
                        ("GET", "/pulls/7"): self.PR,
                        ("GET", "/issues/comments/555"): {
                            "id": 555,
                            "body": "@ai-review explain",
                            "user": {"login": "alice", "type": "User"},
                            "author_association": "OWNER",
                        },
                        ("GET", "/issues/7/comments"): [],
                        ("GET", "/pulls/7/comments"): [],
                        ("POST", "/issues/7/comments"): {"id": 1},
                    },
                    model=model,
                    requests=requests,
                )
                with patch("sys.stderr", new=io.StringIO()) as stderr:
                    code = self.script.reply_main(
                        env=self._reply_env(), opener=opener
                    )
                self.assertEqual(code, 1)
                self.assertIn("Error: AI reply failed", stderr.getvalue())
                self.assertFalse(
                    any(
                        m == "POST" and "api.github.com" in url
                        for m, url, _ in requests
                    )
                )

    def test_reply_main_validates_env_and_event_name(self):
        for key in (
            "GITHUB_TOKEN",
            "GITHUB_REPOSITORY",
            "PR_NUMBER",
            "OPENCODE_API_KEY",
            "EVENT_NAME",
            "COMMENT_ID",
        ):
            with self.subTest(missing=key):
                env = self._reply_env()
                env.pop(key)
                with patch("sys.stderr", new=io.StringIO()) as stderr:
                    code = self.script.reply_main(
                        env=env,
                        opener=lambda *a, **k: (_ for _ in ()).throw(
                            AssertionError()
                        ),
                    )
                self.assertEqual(code, 1)
                self.assertIn(key, stderr.getvalue())
        for key, value in (("PR_NUMBER", "abc"), ("COMMENT_ID", "x1")):
            with self.subTest(invalid=key):
                env = self._reply_env(**{key: value})
                with patch("sys.stderr", new=io.StringIO()) as stderr:
                    code = self.script.reply_main(
                        env=env,
                        opener=lambda *a, **k: (_ for _ in ()).throw(
                            AssertionError()
                        ),
                    )
                self.assertEqual(code, 1)
                self.assertIn(key, stderr.getvalue())
        with patch("sys.stderr", new=io.StringIO()) as stderr:
            code = self.script.reply_main(
                env=self._reply_env(EVENT_NAME="push"),
                opener=self._reply_opener({("GET", "/pulls/7"): self.PR}),
            )
        self.assertEqual(code, 1)
        self.assertIn("EVENT_NAME", stderr.getvalue())

    def test_run_dispatches_modes(self):
        sentinel = object()
        with (
            patch.object(self.script, "reply_main", return_value=7) as reply,
            patch.object(self.script, "main", return_value=3) as review,
        ):
            self.assertEqual(
                self.script.run("reply", env={"A": "B"}, opener=sentinel),
                7,
            )
            reply.assert_called_once_with(env={"A": "B"}, opener=sentinel)
            self.assertEqual(
                self.script.run("review", env={"A": "B"}, opener=sentinel),
                3,
            )
            review.assert_called_once_with(env={"A": "B"}, opener=sentinel)
            with patch("sys.stderr", new=io.StringIO()) as stderr:
                self.assertEqual(self.script.run("bogus", env={}), 1)
            self.assertIn("bogus", stderr.getvalue())
            reply.assert_called_once()
            review.assert_called_once()


    def test_call_model_retries_timeout_then_succeeds(self):
        attempts = 0
        sleeps = []

        def fake_opener(req, timeout=0):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise self.script.URLError("timed out")
            return _FakeResponse({"choices": [{"message": {"content": "done"}}]})

        out = self.script._call_model(
            "p", api_key="k", model="m", opener=fake_opener, sleep_fn=sleeps.append
        )
        self.assertEqual(out, "done")
        self.assertEqual(attempts, 2)
        self.assertEqual(sleeps, [self.script.MODEL_RETRY_BACKOFF_SECONDS])

    def test_call_model_retries_504_then_succeeds(self):
        attempts = 0
        sleeps = []

        def fake_opener(req, timeout=0):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise self.script.HTTPError(
                    req.full_url, 504, "Gateway Timeout", {}, None
                )
            return _FakeResponse({"choices": [{"message": {"content": "done"}}]})

        out = self.script._call_model(
            "p", api_key="k", model="m", opener=fake_opener, sleep_fn=sleeps.append
        )
        self.assertEqual(out, "done")
        self.assertEqual(attempts, 2)
        self.assertEqual(sleeps, [self.script.MODEL_RETRY_BACKOFF_SECONDS])

    def test_call_model_does_not_retry_non_retryable_http_error(self):
        attempts = 0
        sleeps = []

        def fake_opener(req, timeout=0):
            nonlocal attempts
            attempts += 1
            raise self.script.HTTPError(
                req.full_url, 401, "Unauthorized", {}, None
            )

        with self.assertRaises(self.script.GitHubHttpError):
            self.script._call_model(
                "p", api_key="k", model="m", opener=fake_opener, sleep_fn=sleeps.append
            )
        self.assertEqual(attempts, 1)
        self.assertEqual(sleeps, [])

    def test_call_model_gives_up_after_max_attempts(self):
        attempts = 0
        sleeps = []

        def fake_opener(req, timeout=0):
            nonlocal attempts
            attempts += 1
            raise self.script.URLError("timed out")

        with self.assertRaises(self.script.NetworkError):
            self.script._call_model(
                "p", api_key="k", model="m", opener=fake_opener, sleep_fn=sleeps.append
            )
        self.assertEqual(attempts, self.script.MAX_MODEL_ATTEMPTS)
        self.assertEqual(sleeps, [2.0, 4.0])


    def test_parse_review_accepts_and_coerces_resolved_threads(self):
        raw = json.dumps(
            {
                "approved": True,
                "summary": "ok",
                "issues": [],
                "resolved_threads": [12, "34", True, "x", -1, 0, 12],
            }
        )
        review = self.script.parse_review(raw)
        self.assertEqual(review["resolved_threads"], [12, 34])
        bare = self.script.parse_review(
            json.dumps({"approved": True, "summary": "ok", "issues": []})
        )
        self.assertEqual(bare["resolved_threads"], [])

    def _thread_main_opener(
        self,
        requests,
        review_json,
        review_comments,
        resolved_mutations,
        graphql_nodes,
        graphql_failure=False,
    ):
        def fake_opener(req, timeout=0):
            method = req.get_method()
            url = req.full_url
            data = req.data.decode("utf-8") if req.data else ""
            requests.append((method, url, data))
            path = url.split("?", 1)[0]
            if url == self.script.GITHUB_GRAPHQL_URL:
                if graphql_failure:
                    raise self.script.URLError("graphql down")
                payload = json.loads(data)
                if "resolveReviewThread" in payload["query"]:
                    resolved_mutations.append(payload["variables"]["threadId"])
                    return _FakeResponse(
                        {"data": {"resolveReviewThread": {"thread": {"isResolved": True}}}}
                    )
                return _FakeResponse(
                    {"data": {"repository": {"pullRequest": {"reviewThreads": {
                        "pageInfo": {"hasNextPage": False, "endCursor": None},
                        "nodes": graphql_nodes,
                    }}}}}
                )
            if path.endswith("/pulls/7"):
                return _FakeResponse({"title": "Fix", "body": "Details"})
            if path.endswith("/pulls/7/files"):
                return _FakeResponse(
                    [
                        {
                            "filename": "a.py",
                            "status": "modified",
                            "patch": "@@ -1,2 +1,3 @@\n ctx\n-old\n+new",
                        }
                    ]
                )
            if path.endswith("/pulls/7/comments") and method == "GET":
                return _FakeResponse(review_comments)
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

        return fake_opener

    def test_main_approved_resolves_addressed_thread_and_leaves_skipped_open(self):
        requests = []
        resolved_mutations = []
        review_comments = [
            {"id": 101, "body": "fixed issue\n\n<!-- ai-review:inline -->",
             "user": {"login": "github-actions[bot]", "type": "Bot"},
             "path": "a.py", "line": 1, "side": "RIGHT", "created_at": "t1"},
            {"id": 102, "body": "skipped minor\n\n<!-- ai-review:inline -->",
             "user": {"login": "github-actions[bot]", "type": "Bot"},
             "path": "a.py", "line": 2, "side": "RIGHT", "created_at": "t2"},
        ]
        review_json = json.dumps(
            {"approved": True, "summary": "Good.", "issues": [], "resolved_threads": [101]}
        )
        graphql_nodes = [
            {"id": "PRRT_101", "isResolved": False, "comments": {"nodes": [{"databaseId": 101}]}},
            {"id": "PRRT_102", "isResolved": False, "comments": {"nodes": [{"databaseId": 102}]}},
        ]
        opener = self._thread_main_opener(
            requests, review_json, review_comments, resolved_mutations, graphql_nodes
        )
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
            code = self.script.main(env=env, opener=opener)
        self.assertEqual(code, 0, stderr.getvalue())
        self.assertEqual(resolved_mutations, ["PRRT_101"])
        model_data = [
            data for method, url, data in requests if url == self.script.OPENCODE_CHAT_URL
        ][0]
        self.assertIn("THREAD 101:", model_data)
        self.assertIn("THREAD 102:", model_data)

    def test_main_rejected_does_not_resolve_threads(self):
        requests = []
        resolved_mutations = []
        review_comments = [
            {"id": 101, "body": "issue\n\n<!-- ai-review:inline -->",
             "user": {"login": "github-actions[bot]", "type": "Bot"},
             "path": "a.py", "line": 1, "side": "RIGHT", "created_at": "t1"},
        ]
        review_json = json.dumps(
            {
                "approved": False,
                "summary": "Nope.",
                "issues": [{"file": "a.py", "severity": "high", "comment": "bad", "line": 2}],
                "resolved_threads": [101],
            }
        )
        graphql_nodes = [
            {"id": "PRRT_101", "isResolved": False, "comments": {"nodes": [{"databaseId": 101}]}},
        ]
        opener = self._thread_main_opener(
            requests, review_json, review_comments, resolved_mutations, graphql_nodes
        )
        env = {
            "GITHUB_TOKEN": "gh-token",
            "GITHUB_REPOSITORY": "owner/repo",
            "PR_NUMBER": "7",
            "OPENCODE_API_KEY": "oc-key",
        }
        with patch("sys.stdout", new=io.StringIO()), patch("sys.stderr", new=io.StringIO()):
            code = self.script.main(env=env, opener=opener)
        self.assertEqual(code, 1)
        self.assertEqual(resolved_mutations, [])

    def test_main_resolution_graphql_failure_keeps_exit_code(self):
        requests = []
        resolved_mutations = []
        review_comments = [
            {"id": 101, "body": "issue\n\n<!-- ai-review:inline -->",
             "user": {"login": "github-actions[bot]", "type": "Bot"},
             "path": "a.py", "line": 1, "side": "RIGHT", "created_at": "t1"},
        ]
        review_json = json.dumps(
            {"approved": True, "summary": "Good.", "issues": [], "resolved_threads": [101]}
        )
        opener = self._thread_main_opener(
            requests, review_json, review_comments, resolved_mutations, [], graphql_failure=True
        )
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
            code = self.script.main(env=env, opener=opener)
        self.assertEqual(code, 0)
        self.assertIn("Warning", stderr.getvalue())

    def test_main_suppresses_inline_issue_at_open_bot_thread_without_human_reply(self):
        requests = []
        resolved_mutations = []
        review_comments = [
            {"id": 10, "body": "still open\n\n<!-- ai-review:inline -->",
             "user": {"login": "github-actions[bot]", "type": "Bot"},
             "path": "a.py", "line": 1, "side": "RIGHT", "created_at": "t1"},
        ]
        review_json = json.dumps(
            {
                "approved": True,
                "summary": "Good.",
                "issues": [
                    {"file": "a.py", "severity": "medium", "comment": "dup issue", "line": 1, "side": "RIGHT"}
                ],
            }
        )
        graphql_nodes = [
            {"id": "PRRT_10", "isResolved": False, "comments": {"nodes": [{"databaseId": 10}]}},
        ]
        opener = self._thread_main_opener(
            requests, review_json, review_comments, resolved_mutations, graphql_nodes
        )
        env = {
            "GITHUB_TOKEN": "gh-token",
            "GITHUB_REPOSITORY": "owner/repo",
            "PR_NUMBER": "7",
            "OPENCODE_API_KEY": "oc-key",
        }
        with patch("sys.stdout", new=io.StringIO()), patch("sys.stderr", new=io.StringIO()):
            code = self.script.main(env=env, opener=opener)
        self.assertEqual(code, 0)
        review_posts = [
            (method, url) for method, url, _ in requests
            if method == "POST" and url.endswith("/pulls/7/reviews")
        ]
        self.assertEqual(review_posts, [])
        summary_posts = [
            data for method, url, data in requests
            if method == "POST" and url.endswith("/issues/7/comments")
        ]
        self.assertNotIn("dup issue", summary_posts[0])


    def test_execute_tool_read_file_range_and_path_validation(self):
        requests = []
        content = base64.b64encode(b"line1\nline2\nline3\nline4\n").decode()

        def fake_opener(req, timeout=0):
            requests.append((req.get_method(), req.full_url))
            if "/contents/a.py?ref=headsha" in req.full_url:
                return _FakeResponse({"content": content})
            raise AssertionError(req.full_url)

        result = self.script.execute_tool_call(
            tool="read_file",
            arguments={"path": "a.py", "start_line": 2, "end_line": 3},
            base_url="https://api.github.com/repos/o/r",
            repo="o/r",
            token="t",
            head_sha="headsha",
            opener=fake_opener,
        )
        self.assertEqual(result, "line2\nline3")
        self.assertEqual(
            requests,
            [("GET", "https://api.github.com/repos/o/r/contents/a.py?ref=headsha")],
        )
        bad = self.script.execute_tool_call(
            tool="read_file",
            arguments={"path": "../secret"},
            base_url="https://api.github.com/repos/o/r",
            repo="o/r",
            token="t",
            head_sha="headsha",
            opener=fake_opener,
        )
        self.assertTrue(bad.startswith("Error:"))
        self.assertEqual(len(requests), 1)

    def test_execute_tool_list_files_filters_prefix(self):
        def fake_opener(req, timeout=0):
            if "/git/trees/headsha?recursive=1" in req.full_url:
                return _FakeResponse(
                    {
                        "tree": [
                            {"path": "src/a.py", "type": "blob"},
                            {"path": "src/sub/b.py", "type": "blob"},
                            {"path": "README.md", "type": "blob"},
                            {"path": "src", "type": "tree"},
                        ],
                        "truncated": False,
                    }
                )
            raise AssertionError(req.full_url)

        result = self.script.execute_tool_call(
            tool="list_files",
            arguments={"prefix": "src/"},
            base_url="https://api.github.com/repos/o/r",
            repo="o/r",
            token="t",
            head_sha="headsha",
            opener=fake_opener,
        )
        self.assertEqual(result, "src/a.py\nsrc/sub/b.py")

    def test_execute_tool_search_code_maps_matches(self):
        urls = []

        def fake_opener(req, timeout=0):
            urls.append(req.full_url)
            return _FakeResponse(
                {
                    "items": [
                        {
                            "path": "a.py",
                            "text_matches": [{"fragment": "def foo():\n    pass"}],
                        }
                    ]
                }
            )

        result = self.script.execute_tool_call(
            tool="search_code",
            arguments={"query": "foo"},
            base_url="https://api.github.com/repos/o/r",
            repo="o/r",
            token="t",
            head_sha="headsha",
            opener=fake_opener,
        )
        self.assertIn("- a.py", result)
        self.assertIn("def foo(): pass", result)
        self.assertIn("repo%3Ao%2Fr", urls[0])

    def test_execute_tool_unknown_or_http_error_returns_error_text(self):
        def fake_opener(req, timeout=0):
            raise self.script.HTTPError(req.full_url, 404, "Not Found", {}, None)

        unknown = self.script.execute_tool_call(
            tool="nope",
            arguments={},
            base_url="https://api.github.com/repos/o/r",
            repo="o/r",
            token="t",
            head_sha="headsha",
            opener=fake_opener,
        )
        self.assertTrue(unknown.startswith("Error: unknown tool"))
        missing = self.script.execute_tool_call(
            tool="read_file",
            arguments={"path": "missing.py"},
            base_url="https://api.github.com/repos/o/r",
            repo="o/r",
            token="t",
            head_sha="headsha",
            opener=fake_opener,
        )
        self.assertTrue(missing.startswith("Error:"))
        self.assertIn("404", missing)

    def test_execute_tool_read_file_truncates_long_result(self):
        big = "x" * (self.script.MAX_TOOL_RESULT_CHARS + 100)
        content = base64.b64encode(big.encode()).decode()

        def fake_opener(req, timeout=0):
            return _FakeResponse({"content": content})

        result = self.script.execute_tool_call(
            tool="read_file",
            arguments={"path": "big.txt"},
            base_url="https://api.github.com/repos/o/r",
            repo="o/r",
            token="t",
            head_sha="headsha",
            opener=fake_opener,
        )
        self.assertTrue(result.endswith("...[truncated]"))
        self.assertLessEqual(len(result), self.script.MAX_TOOL_RESULT_CHARS)

    def _tool_main_opener(self, requests, model_responses, files_content=None):
        model_calls = []

        def fake_opener(req, timeout=0):
            method = req.get_method()
            url = req.full_url
            data = req.data.decode("utf-8") if req.data else ""
            requests.append((method, url, data))
            path = url.split("?", 1)[0]
            if url == self.script.GITHUB_GRAPHQL_URL:
                return _FakeResponse(
                    {"data": {"repository": {"pullRequest": {"reviewThreads": {
                        "pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": []}}}}}
                )
            if url == self.script.OPENCODE_CHAT_URL:
                model_calls.append(data)
                idx = min(len(model_calls) - 1, len(model_responses) - 1)
                body = model_responses[idx]
                return _FakeResponse({"choices": [{"message": {"content": body}}]})
            if "/contents/" in path:
                content = files_content or "def foo():\n    return 1\n"
                encoded = base64.b64encode(content.encode()).decode()
                return _FakeResponse({"content": encoded})
            if path.endswith("/pulls/7"):
                return _FakeResponse({"title": "Fix", "body": "", "head": {"sha": "headsha"}})
            if path.endswith("/pulls/7/files"):
                return _FakeResponse(
                    [{"filename": "a.py", "status": "modified", "patch": "@@ -1,1 +1,2 @@\n ctx\n+new"}]
                )
            if path.endswith("/pulls/7/comments") and method == "GET":
                return _FakeResponse([])
            if path.endswith("/issues/7/comments") and method == "GET":
                return _FakeResponse([])
            if path.endswith("/issues/7/comments") and method == "POST":
                return _FakeResponse({"id": 2})
            raise AssertionError(f"unexpected request: {method} {url}")

        return fake_opener, model_calls

    def test_main_tool_loop_fetches_file_then_posts_review(self):
        requests = []
        final = json.dumps({"approved": True, "summary": "Looks good.", "issues": []})
        tool_call = json.dumps(
            {"tool_calls": [{"tool": "read_file", "arguments": {"path": "a.py"}}]}
        )
        opener, model_calls = self._tool_main_opener(requests, [tool_call, final])
        env = {
            "GITHUB_TOKEN": "gh-token",
            "GITHUB_REPOSITORY": "owner/repo",
            "PR_NUMBER": "7",
            "OPENCODE_API_KEY": "oc-key",
        }
        with patch("sys.stdout", new=io.StringIO()), patch("sys.stderr", new=io.StringIO()) as stderr:
            code = self.script.main(env=env, opener=opener)
        self.assertEqual(code, 0, stderr.getvalue())
        self.assertEqual(len(model_calls), 2)
        self.assertIn("TOOL_CALL_RESULTS", model_calls[1])
        self.assertIn("def foo():", model_calls[1])
        summary_posts = [
            data for method, url, data in requests
            if method == "POST" and url.endswith("/issues/7/comments")
        ]
        self.assertEqual(len(summary_posts), 1)
        self.assertIn("Looks good.", summary_posts[0])

    def test_main_tool_loop_round_exhaustion_fails_review(self):
        requests = []
        tool_call = json.dumps({"tool_calls": [{"tool": "list_files", "arguments": {}}]})
        opener, model_calls = self._tool_main_opener(requests, [tool_call])

        def list_opener(req, timeout=0):
            if "/git/trees/headsha?recursive=1" in req.full_url:
                return _FakeResponse({"tree": [{"path": "a.py", "type": "blob"}], "truncated": False})
            return opener(req, timeout=timeout)

        env = {
            "GITHUB_TOKEN": "gh-token",
            "GITHUB_REPOSITORY": "owner/repo",
            "PR_NUMBER": "7",
            "OPENCODE_API_KEY": "oc-key",
        }
        with patch("sys.stdout", new=io.StringIO()), patch("sys.stderr", new=io.StringIO()) as stderr:
            code = self.script.main(env=env, opener=list_opener)
        self.assertEqual(code, 1)
        self.assertEqual(len(model_calls), self.script.MAX_TOOL_ROUNDS + 1)
        self.assertIn("tool-call budget", stderr.getvalue())
        failure_posts = [
            data for method, url, data in requests
            if method == "POST" and url.endswith("/issues/7/comments")
        ]
        self.assertEqual(len(failure_posts), 1)
        self.assertIn("AI Review: Error", failure_posts[0])

    def test_main_tool_total_chars_cap_prompts_final_review(self):
        requests = []
        final = json.dumps({"approved": True, "summary": "Done.", "issues": []})
        tool_call = json.dumps(
            {
                "tool_calls": [
                    {"tool": "read_file", "arguments": {"path": f"f{i}.txt"}}
                    for i in range(4)
                ]
            }
        )
        big = "y" * (self.script.MAX_TOOL_RESULT_CHARS + 500)
        opener, model_calls = self._tool_main_opener(
            requests, [tool_call, final], files_content=big
        )
        env = {
            "GITHUB_TOKEN": "gh-token",
            "GITHUB_REPOSITORY": "owner/repo",
            "PR_NUMBER": "7",
            "OPENCODE_API_KEY": "oc-key",
        }
        with patch("sys.stdout", new=io.StringIO()), patch("sys.stderr", new=io.StringIO()) as stderr:
            code = self.script.main(env=env, opener=opener)
        self.assertEqual(code, 0, stderr.getvalue())
        self.assertEqual(len(model_calls), 2)
        self.assertIn("TOOL BUDGET EXHAUSTED", model_calls[1])


    def test_execute_tool_read_file_rejects_large_or_binary_and_bad_paths(self):
        requests = []

        def fake_opener(req, timeout=0):
            requests.append(req.full_url)
            return _FakeResponse({"encoding": "none", "content": "", "size": 2000000})

        for path in ("/etc/passwd", "a\\b", "a/./b", "../x", ""):
            result = self.script.execute_tool_call(
                tool="read_file", arguments={"path": path},
                base_url="https://api.github.com/repos/o/r", repo="o/r",
                token="t", head_sha="headsha", opener=fake_opener,
            )
            self.assertTrue(result.startswith("Error:"), path)
        self.assertEqual(requests, [])
        big = self.script.execute_tool_call(
            tool="read_file", arguments={"path": "big.bin"},
            base_url="https://api.github.com/repos/o/r", repo="o/r",
            token="t", head_sha="headsha", opener=fake_opener,
        )
        self.assertTrue(big.startswith("Error:"))
        self.assertIn("binary or too large", big)
        good_content = base64.b64encode(b"x\ny\n").decode()
        bad_range = self.script.execute_tool_call(
            tool="read_file", arguments={"path": "a.py", "start_line": 0},
            base_url="https://api.github.com/repos/o/r", repo="o/r",
            token="t", head_sha="headsha",
            opener=lambda req, timeout=0: _FakeResponse({"content": good_content}),
        )
        self.assertIn("start_line", bad_range)

    def test_execute_tool_list_files_caps_at_max_paths(self):
        tree = [{"path": f"f{i}.py", "type": "blob"} for i in range(self.script.MAX_TREE_PATHS + 5)]

        def fake_opener(req, timeout=0):
            return _FakeResponse({"tree": tree, "truncated": False})

        result = self.script.execute_tool_call(
            tool="list_files", arguments={},
            base_url="https://api.github.com/repos/o/r", repo="o/r",
            token="t", head_sha="headsha", opener=fake_opener,
        )
        lines = result.splitlines()
        self.assertEqual(len(lines), self.script.MAX_TREE_PATHS + 1)
        self.assertEqual(lines[-1], "...[truncated]")

    def test_execute_tool_search_code_empty_results(self):
        def fake_opener(req, timeout=0):
            return _FakeResponse({"items": []})

        result = self.script.execute_tool_call(
            tool="search_code", arguments={"query": "nothing"},
            base_url="https://api.github.com/repos/o/r", repo="o/r",
            token="t", head_sha="headsha", opener=fake_opener,
        )
        self.assertIn("(no matches)", result)
        self.assertIn("default branch", result)

    def test_main_tool_error_is_fed_back_to_model(self):
        requests = []
        final = json.dumps({"approved": True, "summary": "Looks good.", "issues": []})
        tool_call = json.dumps(
            {"tool_calls": [{"tool": "read_file", "arguments": {"path": "missing.py"}}]}
        )
        model_calls = []

        def fake_opener(req, timeout=0):
            method = req.get_method()
            url = req.full_url
            data = req.data.decode("utf-8") if req.data else ""
            requests.append((method, url, data))
            path = url.split("?", 1)[0]
            if url == self.script.GITHUB_GRAPHQL_URL:
                return _FakeResponse({"data": {"repository": {"pullRequest": {"reviewThreads": {
                    "pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": []}}}}})
            if url == self.script.OPENCODE_CHAT_URL:
                model_calls.append(data)
                body = tool_call if len(model_calls) == 1 else final
                return _FakeResponse({"choices": [{"message": {"content": body}}]})
            if "/contents/" in path:
                raise self.script.HTTPError(url, 404, "Not Found", {}, None)
            if path.endswith("/pulls/7"):
                return _FakeResponse({"title": "Fix", "body": "", "head": {"sha": "headsha"}})
            if path.endswith("/pulls/7/files"):
                return _FakeResponse([{"filename": "a.py", "status": "modified", "patch": "@@ -1,1 +1,2 @@\n ctx\n+new"}])
            if path.endswith("/pulls/7/comments") and method == "GET":
                return _FakeResponse([])
            if path.endswith("/issues/7/comments") and method == "GET":
                return _FakeResponse([])
            if path.endswith("/issues/7/comments") and method == "POST":
                return _FakeResponse({"id": 2})
            raise AssertionError(f"unexpected request: {method} {url}")

        env = {"GITHUB_TOKEN": "gh-token", "GITHUB_REPOSITORY": "owner/repo",
               "PR_NUMBER": "7", "OPENCODE_API_KEY": "oc-key"}
        with patch("sys.stdout", new=io.StringIO()), patch("sys.stderr", new=io.StringIO()) as stderr:
            code = self.script.main(env=env, opener=fake_opener)
        self.assertEqual(code, 0, stderr.getvalue())
        self.assertEqual(len(model_calls), 2)
        self.assertIn("TOOL_CALL_RESULTS", model_calls[1])
        self.assertIn("Error:", model_calls[1])
        self.assertIn("404", model_calls[1])

    def test_main_tool_budget_exhausted_then_tool_call_fails_review(self):
        requests = []
        tool_call = json.dumps(
            {"tool_calls": [{"tool": "read_file", "arguments": {"path": f"f{i}.txt"}} for i in range(4)]}
        )
        big = "y" * (self.script.MAX_TOOL_RESULT_CHARS + 500)
        encoded = base64.b64encode(big.encode()).decode()

        def fake_opener(req, timeout=0):
            method = req.get_method()
            url = req.full_url
            data = req.data.decode("utf-8") if req.data else ""
            requests.append((method, url, data))
            path = url.split("?", 1)[0]
            if url == self.script.GITHUB_GRAPHQL_URL:
                return _FakeResponse({"data": {"repository": {"pullRequest": {"reviewThreads": {
                    "pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": []}}}}})
            if url == self.script.OPENCODE_CHAT_URL:
                return _FakeResponse({"choices": [{"message": {"content": tool_call}}]})
            if "/contents/" in path:
                return _FakeResponse({"encoding": "base64", "content": encoded})
            if path.endswith("/pulls/7"):
                return _FakeResponse({"title": "Fix", "body": "", "head": {"sha": "headsha"}})
            if path.endswith("/pulls/7/files"):
                return _FakeResponse([{"filename": "a.py", "status": "modified", "patch": "@@ -1,1 +1,2 @@\n ctx\n+new"}])
            if path.endswith("/pulls/7/comments") and method == "GET":
                return _FakeResponse([])
            if path.endswith("/issues/7/comments") and method == "GET":
                return _FakeResponse([])
            if path.endswith("/issues/7/comments") and method == "POST":
                return _FakeResponse({"id": 2})
            raise AssertionError(f"unexpected request: {method} {url}")

        env = {"GITHUB_TOKEN": "gh-token", "GITHUB_REPOSITORY": "owner/repo",
               "PR_NUMBER": "7", "OPENCODE_API_KEY": "oc-key"}
        with patch("sys.stdout", new=io.StringIO()), patch("sys.stderr", new=io.StringIO()) as stderr:
            code = self.script.main(env=env, opener=fake_opener)
        self.assertEqual(code, 1)
        self.assertIn("tool-call budget", stderr.getvalue())
        failure_posts = [
            data for method, url, data in requests
            if method == "POST" and url.endswith("/issues/7/comments")
        ]
        self.assertEqual(len(failure_posts), 1)
        self.assertIn("AI Review: Error", failure_posts[0])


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

    def test_is_bot_user_treats_github_actions_login_prefix_as_bot(self):
        self.assertTrue(
            self.script._is_bot_user(
                {"login": "github-actions", "type": "User"}
            )
        )
        self.assertTrue(
            self.script._is_bot_user({"login": "github-actions-bot"})
        )
        self.assertTrue(
            self.script._is_bot_user({"login": "github-actions[bot]"})
        )
        self.assertFalse(
            self.script._is_bot_user({"login": "not-github-actions"})
        )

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
