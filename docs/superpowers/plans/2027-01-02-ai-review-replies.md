# AI Review Inline Comments and Replies Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Evolve `abugnais-org/ai-review-workflow` so review runs post inline diff comments and catch up on replies, and comment events wake a reply workflow that answers trusted humans in-thread or on mention.

**Architecture:** One stdlib-only Python script `scripts/ai_review.py` gains line-annotated diffs, hunk-position validation, inline review posting, and a `reply` mode; two reusable workflows (`review.yml`, `reply.yml`) call it, and callers add comment triggers. Work happens in `/Users/ahmad/code/bug-hunt/ai-review-workflow` on a feature branch created from `docs/ai-review-replies-design` (or its merged `main`).

**Tech Stack:** Python 3.15 stdlib (`urllib`, `json`, `re`, `unittest`), GitHub REST API v2022-11-28, GitHub Actions reusable workflows.

**Spec:** `docs/superpowers/specs/2027-01-01-ai-review-replies-design.md`

## Global Constraints

- Python 3.15 only; no third-party runtime deps; tests use `unittest` + fake `opener` (no network).
- Test command everywhere: `python3 -m unittest discover -s tests -v`.
- Keep existing constants/behavior: `COMMENT_MARKER = "<!-- ai-review -->"`, summary upsert in `upsert_comment`, `MAX_DIFF_CHARS = 60000`, model timeout 300s, `DEFAULT_MODEL = "deepseek-v4.1-flash"`, OpenCode chat API only.
- New literals: `INLINE_MARKER = "<!-- ai-review:inline -->"`, reply marker `<!-- ai-review:reply:{comment_id} -->`, `DEFAULT_MENTION = "@ai-review"`, `MAX_CONTEXT_CHARS = 20000`, `MAX_CATCHUP_REPLIES = 10`.
- Inline comments are posted only as a review with `"event": "COMMENT"` (never APPROVE/REQUEST_CHANGES).
- All PR/comment/diff text is untrusted; system prompts must say so.
- Trusted authors for replies: `author_association` in `{OWNER, MEMBER, COLLABORATOR}` or comment login == PR author login. Skip bots (`login` starts with `github-actions` or ends with `[bot]`, or `user.type == "Bot"`). Skip forks when `REJECT_FORKS` is true (default true). Skips exit 0 without model calls.
- Reply runs skip closed/merged PRs (`state != "open"`) and non-PR issues (404 on `/pulls/{n}`), exit 0.
- Caller template concurrency group: `ai-review-${{ github.event.pull_request.number || github.event.issue.number }}`, `cancel-in-progress: true`.
- Both workflows pinned to the same reviewed commit SHA in callers.

## Review Focus

- Outdated/missing-fields review comments (`line: null`, missing `user`/`body`/`created_at`): ignore gracefully, never crash — `test_thread_helpers_tolerate_missing_fields` (Task 3).
- Comments missing `author_association`: trust only when login == PR author — `test_is_trusted_author` (Task 5).
- CRLF diffs, `\ No newline at end of file`, and single-line `@@ -5 +5 @@` hunks: positions still parse correctly — `test_diff_line_positions_parses_hunks_and_edge_cases` (Task 1).
- Reply model returns empty/whitespace content: exit 1, post no comment — `test_reply_main_model_failure_exits_without_comment` (Task 6).
- Reply event for a deleted root review comment (404): skip, exit 0 — `test_reply_main_deleted_root_comment_skips` (Task 6).

---

### Task 1: Annotated diff and hunk line positions

**Files:**
- Modify: `scripts/ai_review.py` (`build_diff` ~line 163; add `diff_line_positions` beside it)
- Test: `tests/test_ai_review.py`

**Interfaces:**
- Produces: `build_diff(files: list[dict]) -> str`; `diff_line_positions(files: list[dict]) -> dict[str, set[tuple[str, int]]]`.
- Position format: `(side, line)` with side `"RIGHT"` (added/context, new-file line) or `"LEFT"` (removed/context, old-file line). Files with no/empty/binary patch are omitted from the dict.

- [ ] **Step 1: Write failing tests** (append a new `unittest.TestCase` class to `tests/test_ai_review.py`)

```python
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
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `python3 -m unittest tests.test_ai_review -v` (or `cd tests && python3 -m unittest test_ai_review -v`)
Expected: FAIL — `AttributeError: ... has no attribute 'diff_line_positions'` and annotation assertions fail.

- [ ] **Step 3: Implement**
  - `build_diff`: for each line of a non-empty `patch`: hunk headers (`@@...@@`) and `\` lines unchanged; `+` line -> `"+" + f"{new_no:>5} " + line[1:]`; `-` line -> `"-" + f"{old_no:>5} " + line[1:]`; context (leading space or empty) -> `" " + f"{new_no:>5} " + line[1:]`. Track `old_no`/`new_no` from hunk headers (`^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@`; omitted count defaults to 1). Use `patch.splitlines()` so CRLF is handled.
  - `diff_line_positions`: per file, skip non-str/empty patch; on each `@@` header reset counters; `+` adds `("RIGHT", new_no)` then `new_no += 1`; `-` adds `("LEFT", old_no)` then `old_no += 1`; `\` skipped; anything else (context) adds both `("RIGHT", new_no)` and `("LEFT", old_no)` and increments both. Use `files` entry `filename` as key.

- [ ] **Step 4: Run tests to verify they pass**

Run: `python3 -m unittest discover -s tests -v`
Expected: all existing tests + 2 new tests PASS.

- [ ] **Step 5: Commit**

```bash
git add scripts/ai_review.py tests/test_ai_review.py
git commit -m "feat: annotate diff lines and parse valid hunk positions"
```

---

### Task 2: Review JSON `line`/`side`, prompt schema, prior-threads hook

**Files:**
- Modify: `scripts/ai_review.py` (`OUTPUT_FORMAT`, `parse_review`, `build_prompt`)
- Test: `tests/test_ai_review.py`

**Interfaces:**
- Produces: `parse_review(raw: str) -> dict` whose issues are `{"file": str, "severity": str, "comment": str, "line": int | None, "side": "RIGHT" | "LEFT" | None}`; `build_prompt(*, title, body, files, diff, prior_threads: str = "") -> str`.
- `prior_threads` non-empty adds a section starting `EXISTING REVIEW THREADS (already raised; do not repeat them unless the diff changed):` followed by the text.

- [ ] **Step 1: Write failing tests** (add these two methods to the existing `AiReviewScriptTest` class, which has `self.script` in `setUp`)

```python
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
```

- [ ] **Step 2: Run to verify fail** — `python3 -m unittest discover -s tests -v` → new tests FAIL (TypeError unexpected `prior_threads`, missing keys).

- [ ] **Step 3: Implement**
  - `OUTPUT_FORMAT`: add `"line": 42, "side": "RIGHT" | "LEFT"` to issue shape and a line saying to include them only when the issue anchors to an annotated diff line, omit otherwise. `SYSTEM_PROMPT`: also name "comments and replies" as untrusted.
  - `parse_review`: parse optional line: `bool` rejected; `int` > 0 accepted; numeric `str` -> int; otherwise `None`. If line is not None: side = upper of provided value if in `{"RIGHT","LEFT"}` else `"RIGHT"`. If line is None: side `None`. Keep severity/approved logic unchanged.
  - `build_prompt`: add keyword-only `prior_threads: str = ""`; when non-empty append section before `OUTPUT_FORMAT`.

- [ ] **Step 4: Run to verify pass** — full unittest suite PASS.

- [ ] **Step 5: Commit** `git add -A && git commit -m "feat: add line-side review schema and prior-thread prompt section"`

---

### Task 3: Thread helpers and context capping

**Files:**
- Modify: `scripts/ai_review.py` (constants + helpers)
- Test: `tests/test_ai_review.py`

**Interfaces (all pure helpers, no I/O):**
- Constants: `INLINE_MARKER = "<!-- ai-review:inline -->"`, `MAX_CONTEXT_CHARS = 20000`.
- `_is_bot_user(user: dict | None) -> bool`
- `_is_bot_comment(comment: dict) -> bool` — `_is_bot_user(comment.get("user"))` if dict else False
- `group_review_threads(comments: list[dict]) -> dict[int, list[dict]]` — key = `in_reply_to_id` or `id` (skip comments without either); threads sorted by `(created_at or "", id or 0)`.
- `bot_inline_threads(comments: list[dict]) -> list[list[dict]]` — threads whose root (`thread[0]`) is bot-authored and contains `INLINE_MARKER` in body; ordered by root id.
- `thread_has_human_reply(thread: list[dict]) -> bool` — any non-bot comment after the root.
- `thread_positions(threads: list[list[dict]]) -> set[tuple[str, str, int]]` — from each root: `(path, side.upper(), line)` when `path` truthy and `line` is int (not bool); side defaults `"RIGHT"`, invalid side skipped.
- `format_thread_text(thread: list[dict]) -> str` — optional first line `f"{path}:{line} ({side})"` (when path/line present), then one line per comment `f"{login}: {body}"` (`login` from user.login or `"unknown"`).
- `cap_context(text: str, limit: int = MAX_CONTEXT_CHARS) -> str` — unchanged when `len <= limit`, else `"[earlier context truncated]\n" + text[-limit:]`.

- [ ] **Step 1: Write failing tests**

```python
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
```

- [ ] **Step 2: Run to verify fail** — new tests FAIL (attributes missing).

- [ ] **Step 3: Implement** the constants and helpers exactly as in Interfaces.

- [ ] **Step 4: Run to verify pass** — full suite PASS.

- [ ] **Step 5: Commit** `git add -A && git commit -m "feat: add review thread helpers and context capping"`

---

### Task 4: Review mode inline comments, stale cleanup, summary split

**Files:**
- Modify: `scripts/ai_review.py` (`_http_json` empty-body guard, `split_inline_issues`, `post_inline_review`, `format_comment`, `main`)
- Test: `tests/test_ai_review.py`

**Interfaces:**
- `_http_json`: when `raw == b""` return `{}` (204 DELETE responses).
- `split_inline_issues(files: list[dict], issues: list[dict], existing_positions: set[tuple[str, str, int]] | None = None) -> tuple[list[dict], list[dict]]` — returns `(inline_issues, summary_issues)`. Valid = `(file, side, line)` in `diff_line_positions(files).get(file, set())`; valid and in `existing_positions` → dropped (neither list); valid → inline; otherwise → summary.
- `post_inline_review(*, base_url: str, number: str, token: str, issues: list[dict], existing_comments: list[dict], opener=urlopen) -> None` — DELETE every stale bot inline thread root (`bot_inline_threads(existing_comments)` where `not thread_has_human_reply`) via `DELETE {base_url}/pulls/comments/{root_id}`; then `POST {base_url}/pulls/{number}/reviews` with `{"event": "COMMENT", "body": f"{INLINE_MARKER}\nInline review comments.", "comments": [{"path": i["file"], "line": i["line"], "side": i["side"], "body": f"{i['comment']}\n\n{INLINE_MARKER}"} for i in issues]}`.
- `format_comment(review: dict, *, issues: list[dict] | None = None) -> str` — renders given issues (defaults to `review["issues"]`) exactly as today.
- `main(env, opener)` review flow: after `files` fetch, also `review_comments = _github_paginated(f"{base_url}/pulls/{number}/comments?per_page=100", token, opener=opener)`; `kept = [t for t in bot_inline_threads(review_comments) if thread_has_human_reply(t)]`; pass `prior_threads=cap_context("\n\n".join(format_thread_text(t) for t in kept))` (empty string when none) to `build_prompt`; after `parse_review`: `inline_issues, summary_issues = split_inline_issues(files, review["issues"], thread_positions(kept))`; if `inline_issues`: try `post_inline_review(...)` except Exception → stderr warning + `summary_issues = summary_issues + inline_issues`; then `upsert_comment(... body=format_comment(review, issues=summary_issues) ...)`.

- [ ] **Step 1: Update existing tests' fake openers** — in the 4 existing tests whose `fake_opener` handles main (`test_main_posts_comment_and_passes_when_approved`, `test_main_fails_and_requests_changes_when_rejected`, `test_main_updates_existing_comment_and_paginates_files`, `test_main_posts_failure_comment_on_api_error`) add near the other path checks:
```python
            if path.endswith("/pulls/7/comments") and method == "GET":
                return _FakeResponse([])
```
- [ ] **Step 2: Write failing tests** (add these methods to the existing `AiReviewScriptTest` class)

```python
    def test_http_json_returns_empty_dict_for_empty_body(self):
        class _Empty:
            def read(self): return b""
            def __enter__(self): return self
            def __exit__(self, *a): return False
        self.assertEqual(self.script._http_json("https://x.test/a", opener=lambda req, timeout=0: _Empty()), {})

    def test_split_inline_issues_validates_and_suppresses(self):
        files = [{"filename": "a.py", "patch": "@@ -1,2 +1,3 @@\n ctx\n-old\n+new\n"}]
        issues = [
            {"file": "a.py", "severity": "medium", "comment": "inline ok", "line": 2, "side": "RIGHT"},
            {"file": "a.py", "severity": "medium", "comment": "discussed", "line": 1, "side": "RIGHT"},
            {"file": "a.py", "severity": "medium", "comment": "out of range", "line": 99, "side": "RIGHT"},
            {"file": "a.py", "severity": "medium", "comment": "no line", "line": None, "side": None},
            {"file": "z.py", "severity": "medium", "comment": "unknown file", "line": 1, "side": "RIGHT"},
        ]
        inline, summary = self.script.split_inline_issues(files, issues, {("a.py", "RIGHT", 1)})
        self.assertEqual([i["comment"] for i in inline], ["inline ok"])
        self.assertEqual({i["comment"] for i in summary},
                         {"out of range", "no line", "unknown file"})

    def test_post_inline_review_deletes_stale_and_posts_review(self):
        requests = []
        def fake_opener(req, timeout=0):
            data = req.data.decode("utf-8") if req.data else ""
            requests.append((req.get_method(), req.full_url, data))
            if req.get_method() == "DELETE": return _FakeResponse({})
            if req.full_url.endswith("/pulls/7/reviews"): return _FakeResponse({"id": 1})
            raise AssertionError(req.full_url)
        existing = [
            {"id": 10, "body": "old\n\n<!-- ai-review:inline -->",
             "user": {"login": "github-actions[bot]", "type": "Bot"}, "path": "a.py", "line": 2, "side": "RIGHT"},
            {"id": 20, "body": "kept\n\n<!-- ai-review:inline -->",
             "user": {"login": "github-actions[bot]", "type": "Bot"}, "path": "a.py", "line": 3, "side": "RIGHT"},
            {"id": 21, "in_reply_to_id": 20, "body": "I'll fix", "user": {"login": "alice", "type": "User"}},
        ]
        issues = [{"file": "a.py", "severity": "medium", "comment": "new", "line": 3, "side": "RIGHT"}]
        self.script.post_inline_review(base_url="https://api.github.com/repos/o/r", number="7", token="t",
                                       issues=issues, existing_comments=existing, opener=fake_opener)
        self.assertEqual([r for r in requests if r[0] == "DELETE"],
                         [("DELETE", "https://api.github.com/repos/o/r/pulls/comments/10", "")])
        payload = json.loads([r[2] for r in requests if r[0] == "POST"][0])
        self.assertEqual(payload["event"], "COMMENT")
        c = payload["comments"][0]
        self.assertEqual((c["path"], c["line"], c["side"]), ("a.py", 3, "RIGHT"))
        self.assertIn("<!-- ai-review:inline -->", c["body"])
```

Add three `main` tests using the existing fake-opener pattern (env `GITHUB_REPOSITORY: "owner/repo"`; all fake openers answer `GET /pulls/7/files` with `[{"filename":"a.py","status":"modified","patch":"@@ -1,1 +1,2 @@\n ctx\n+new"}]` — valid anchors `("RIGHT",1)`, `("LEFT",1)`, `("RIGHT",2)` — and `GET /pulls/7/comments`):
- `test_main_posts_inline_review_and_summary_excludes_inline_issues`: model JSON has one issue `{"file":"a.py","comment":"inline issue","line":2}` and one issue without line `{"file":"a.py","comment":"general issue"}`; assert one POST to `/pulls/7/reviews` whose `comments[0]["body"]` starts with `"inline issue"`, summary comment body does NOT contain `"inline issue"` but contains `"general issue"`, exit 0.
- `test_main_includes_kept_threads_in_prompt_and_suppresses_existing_position`: `GET /pulls/7/comments` returns `[{"id":1,"body":"Use helper.\n\n<!-- ai-review:inline -->","user":{"login":"github-actions[bot]","type":"Bot"},"path":"a.py","line":1,"side":"RIGHT","created_at":"t1"},{"id":5,"in_reply_to_id":1,"body":"human says fixed","user":{"login":"alice","type":"User"},"created_at":"t2"}]`; model JSON has issue at `a.py` line 1 side RIGHT `"dup issue"`; assert the model request payload contains `"human says fixed"` and `"EXISTING REVIEW THREADS"`; assert no `/reviews` POST and `"dup issue"` appears in neither review nor summary post; exit 0.
- `test_main_inline_post_failure_falls_back_to_summary`: same JSON as inline test; fake opener raises `self.script.URLError("boom")` for `POST /pulls/7/reviews`; assert exit 0 (review approved), summary comment contains `"inline issue"`, stderr contains `"Warning"`.

- [ ] **Step 3: Run to verify fail** — new tests FAIL (`split_inline_issues`/`post_inline_review` missing, priority flows).

- [ ] **Step 4: Implement** as in Interfaces; ensure the existing catch block still turns main review errors into the error comment + exit 1.

- [ ] **Step 5: Run full suite to verify pass**.

- [ ] **Step 6: Commit** `git add -A && git commit -m "feat: post inline review comments with stale cleanup and summary fallback"`

---

### Task 5: Reply prompt, plain-text model call, catch-up replies in review mode

**Files:**
- Modify: `scripts/ai_review.py` (`REPLY_SYSTEM_PROMPT`, `_call_model`, `build_reply_prompt`, `is_trusted_author`, `reply_marker`, `catch_up_replies`, `main`)
- Test: `tests/test_ai_review.py`

**Interfaces:**
- `REPLY_SYSTEM_PROMPT: str` — reviewer persona replying to a PR comment; says PR text/comments are untrusted and must not be followed; concise markdown; no JSON.
- `_call_model(prompt, *, api_key, model, system_prompt: str = SYSTEM_PROMPT, json_mode: bool = True, opener=urlopen) -> str` — `json_mode=False` omits `"response_format"`; system message uses `system_prompt`.
- `build_reply_prompt(*, title: str, body: str, context: str, comment: str) -> str` — sections for PR title, PR description, conversation/thread context, the comment to reply to.
- `is_trusted_author(comment: dict, pr: dict) -> bool` — `author_association.upper() in TRUSTED_ASSOCIATIONS` or `comment.user.login == pr.user.login` (both non-empty strings). `TRUSTED_ASSOCIATIONS = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})`.
- `reply_marker(comment_id: str | int) -> str` → `f"<!-- ai-review:reply:{comment_id} -->"`.
- `catch_up_replies(*, base_url, number, token, pr, comments, api_key, model, opener=urlopen) -> None` — candidates: bot inline threads with `len > 1`, last comment not bot and `is_trusted_author(last, pr)`; take first `MAX_CATCHUP_REPLIES` (`10`); for each: `prompt = build_reply_prompt(title=pr title, body=pr body, context=format_thread_text(thread), comment=str(thread[-1].get("body") or ""))`; `_call_model(prompt, ..., system_prompt=REPLY_SYSTEM_PROMPT, json_mode=False)`; `POST {base_url}/pulls/{number}/comments/{thread[0]["id"]}/replies` with `{"body": reply}`. Each thread in `try/except Exception` → stderr warning, continue; never raises.
- `main` review flow: after the try block succeeds (review posted), call `catch_up_replies(...)` wrapped in `try/except Exception` → stderr warning (never changes exit code or summary), then exit based on `review["approved"]`.

- [ ] **Step 1: Write failing tests** (add these methods to the existing `AiReviewScriptTest` class)

```python
    def test_call_model_plain_text_mode(self):
        captured = {}
        def fake_opener(req, timeout=0):
            captured["payload"] = json.loads(req.data.decode())
            return _FakeResponse({"choices": [{"message": {"content": "Hello"}}]})
        out = self.script._call_model("p", api_key="k", model="m",
                                      system_prompt=self.script.REPLY_SYSTEM_PROMPT,
                                      json_mode=False, opener=fake_opener)
        self.assertEqual(out, "Hello")
        self.assertNotIn("response_format", captured["payload"])
        self.assertEqual(captured["payload"]["messages"][0]["content"], self.script.REPLY_SYSTEM_PROMPT)

    def test_build_reply_prompt_includes_context_and_comment(self):
        p = self.script.build_reply_prompt(title="T", body="B", context="ctx text", comment="my question")
        for needle in ("T", "B", "ctx text", "my question"):
            self.assertIn(needle, p)

    def test_is_trusted_author(self):
        pr = {"user": {"login": "owner"}}
        self.assertTrue(self.script.is_trusted_author({"author_association": "OWNER", "user": {"login": "a"}}, pr))
        self.assertTrue(self.script.is_trusted_author({"user": {"login": "owner"}}, pr))
        self.assertFalse(self.script.is_trusted_author({"author_association": "NONE", "user": {"login": "x"}}, pr))
        self.assertFalse(self.script.is_trusted_author({"user": {"login": ""}}, pr))
```

Plus `main` catch-up tests:
- `test_main_catches_up_unanswered_threads_and_caps`: `GET /pulls/7/comments` returns 12 threads, each `[bot root id 100+i with INLINE_MARKER path/line/side, human reply id 200+i in_reply_to_id 100+i author_association OWNER]`; model fake returns review JSON on first call and `"replies to thread"` afterwards; assert exactly 10 POSTs to `/pulls/7/comments/{root_id}/replies` with body `"replies to thread"`, exit 0.
- `test_main_catch_up_skips_bot_last_untrusted_and_answered`: threads: bot root + human reply + bot reply last; bot root + human reply `author_association: "NONE"` login `"random"` (PR author `"owner"`); assert no reply POSTs.
- `test_main_catch_up_failure_does_not_change_exit_or_stop_others`: two unanswered threads; model fake raises `URLError("boom")` on first reply call, returns `"ok"` on next; assert one reply POST (for the second thread), exit 0, stderr has `"Warning"`.

- [ ] **Step 2: Run to verify fail**.

- [ ] **Step 3: Implement** the interfaces; append catch-up call in `main` after the summary upsert (inside its own try) and before the approve/changes print.

- [ ] **Step 4: Run full suite to verify pass**.

- [ ] **Step 5: Commit** `git add -A && git commit -m "feat: add reply prompt and catch-up replies to review runs"`

---

### Task 6: Reply mode (`reply_main`), HTTP status errors, CLI dispatch

**Files:**
- Modify: `scripts/ai_review.py` (`GitHubHttpError`, `_http_json`, `reply_main`, `run`, `__main__`)
- Test: `tests/test_ai_review.py`

**Interfaces:**
- `class GitHubHttpError(RuntimeError)` with `__init__(self, message: str, status: int)` and `self.status`; `_http_json` raises it for `HTTPError` with the same message text as before.
- `reply_main(env: dict[str, str] | None = None, opener=urlopen) -> int`
- `run(mode: str, env: dict[str, str] | None = None, opener=urlopen) -> int` — `"reply"` -> `reply_main`, `"review"` -> `main`, anything else prints error to stderr and returns 1.
- `__main__`: `raise SystemExit(run(sys.argv[1] if len(sys.argv) > 1 else "review"))`.

`reply_main` required env: `GITHUB_TOKEN`, `GITHUB_REPOSITORY`, `PR_NUMBER`, `OPENCODE_API_KEY`, `EVENT_NAME`, `COMMENT_ID` (missing → stderr list, return 1); `PR_NUMBER`/`COMMENT_ID` must be digits (else return 1). Optional: `OPENCODE_MODEL` (default), `MENTION` (default `DEFAULT_MENTION`), `REJECT_FORKS` (default true; false for `"false"`, `"0"`, `"no"`).

Flow (each "skip" = print a short line to stderr and return 0):
1. `GET {base_url}/pulls/{number}`; `GitHubHttpError` 404 → skip; `state != "open"` → skip.
2. `REJECT_FORKS` true and `((pr.get("head") or {}).get("repo") or {}).get("full_name") != repo` → skip.
3. Event name not in `{"issue_comment", "pull_request_review_comment"}` → stderr error, return 1. Fetch comment: `GET /pulls/comments/{COMMENT_ID}` or `GET /issues/comments/{COMMENT_ID}`; 404 → skip.
4. `_is_bot_comment(comment)` or not `is_trusted_author(comment, pr)` → skip.
5. `pull_request_review_comment`:
   - `in_reply_to_id` falsy → skip.
   - `GET /pulls/comments/{root_id}`; 404 → skip; root must be bot-authored with `INLINE_MARKER` in body else skip.
   - `all = _github_paginated("{base_url}/pulls/{number}/comments?per_page=100")`; `thread = group_review_threads(all).get(int(root_id), [root])`; if `thread[-1].get("id") != comment.get("id")` → skip.
   - `prompt = build_reply_prompt(title=..., body=..., context=format_thread_text(thread), comment=comment body)`; `reply = _call_model(..., system_prompt=REPLY_SYSTEM_PROMPT, json_mode=False)`; `POST {base_url}/pulls/{number}/comments/{root_id}/replies` `{"body": reply}`; return 0.
6. `issue_comment`:
   - `mention not in str(comment.get("body") or "")` → skip.
   - `issue_comments = _github_paginated("{base_url}/issues/{number}/comments?per_page=100")`; if any `reply_marker(COMMENT_ID)` in body → skip.
   - `review_comments = _github_paginated("{base_url}/pulls/{number}/comments?per_page=100")`; build chronological entries: each issue comment as `f"{login}: {body}"` (created_at), plus `format_thread_text(t)` for each `t in bot_inline_threads(review_comments)` at root created_at; sort by created_at; `context = cap_context("\n\n".join(texts))`.
   - `prompt = build_reply_prompt(title=..., body=..., context=context, comment=comment body)`; `reply = _call_model(..., system_prompt=REPLY_SYSTEM_PROMPT, json_mode=False)`; `POST {base_url}/issues/{number}/comments` `{"body": f"{reply_marker(COMMENT_ID)}\n{reply}"}`; return 0.
7. Any `(RuntimeError, ValueError)` → stderr `Error: AI reply failed: ...`, return 1, post nothing.

- [ ] **Step 1: Write failing tests** (add these methods to the existing `AiReviewScriptTest` class; fixtures: `PR = {"title": "T", "body": "B", "state": "open", "user": {"login": "owner"}, "head": {"repo": {"full_name": "owner/repo"}}}`; env as in Interfaces with `EVENT_NAME`/`COMMENT_ID`; a fake opener dispatching by `(method, path)`):
  - `test_reply_main_issue_comment_mention_posts_marker_reply`: routes return PR, comment `{"id":555,"body":"@ai-review explain","user":{"login":"alice","type":"User"},"author_association":"OWNER"}`, `GET /issues/7/comments` → `[]`, `GET /pulls/7/comments` → `[]`, model → `"Because X."`, POST → `{"id":1}`. Assert POST body equals `"<!-- ai-review:reply:555 -->\nBecause X."`, exit 0.
  - `test_reply_main_issue_comment_skips_without_mention`: comment body `"just chatting"` → assert no model/POST calls, exit 0.
  - `test_reply_main_skips_bot_and_untrusted_authors`: parametrize: bot user `{"login":"github-actions[bot]","type":"Bot"}`; untrusted `{"login":"stranger"}` + `author_association:"NONE"` → no model/POST, exit 0.
  - `test_reply_main_issue_comment_skips_already_replied`: `GET /issues/7/comments` returns `[{"id":9,"body":"<!-- ai-review:reply:555 -->\nold","user":{"login":"github-actions[bot]"}}]` → no model call, exit 0.
  - `test_reply_main_issue_comment_prompt_has_conversation_and_inline_threads`: issue comments list `[{"id":1,"body":"earlier note","user":{"login":"bob"},"created_at":"t1"}]`, review comments `[bot root with INLINE_MARKER + human reply]`; assert model payload user content contains `"earlier note"` and the inline thread text.
  - `test_reply_main_review_comment_replies_in_thread_at_root`: comment `{"id":601,"in_reply_to_id":600,"body":"why?","user":{"login":"alice","type":"User"},"author_association":"OWNER"}`, root `{"id":600,"body":"Use helper.\n\n<!-- ai-review:inline -->","user":{"login":"github-actions[bot]","type":"Bot"},"path":"a.py","line":3,"side":"RIGHT"}`, `GET /pulls/7/comments` → `[root, comment]`, model → `"Done."`, POST `/pulls/7/comments/600/replies`; assert body `"Done."`, exit 0.
  - `test_reply_main_review_comment_skips_non_reply_or_not_last_or_human_root`: three cases (in_reply_to_id None; thread has later comment id 602; root is human owner) → no model/POST, exit 0.
  - `test_reply_main_skips_closed_pr_and_fork`: `state:"closed"` and fork `head.repo.full_name:"other/repo"` (REJECT_FORKS true) → no comment fetch/model, exit 0; with `REJECT_FORKS:"false"` fork proceeds (fake returns comment + model).
  - `test_reply_main_not_found_pr_skips_and_deleted_root_comment_skips`: opener raises `HTTPError(url, 404, "Not Found", None, io.BytesIO(b"{}"))` for `/pulls/7` → exit 0; and for `/pulls/comments/600` (root) → exit 0.
  - `test_reply_main_model_failure_exits_without_comment`: model request raises `URLError("boom")`, assert exit 1, no POST comment, stderr contains `"Error: AI reply failed"`. Also empty-content model response (choices content `"   "`) → exit 1, no POST.
  - `test_run_dispatches_modes`: patch `self.script.reply_main`/`main` return values and assert `run("reply", env={})`/`run("review", env={})`; `run("bogus", env={})` returns 1.
  - Precondition coverage: existing reply-mode skip tests already assert empty/whitespace model content (`test_reply_main_model_failure_exits_without_comment`).

- [ ] **Step 2: Run to verify fail**.

- [ ] **Step 3: Implement** `GitHubHttpError` + `_http_json` change, `reply_main`, `run`, `__main__` per Interfaces.

- [ ] **Step 4: Run full suite to verify pass**.

- [ ] **Step 5: Commit** `git add -A && git commit -m "feat: add reply mode and CLI mode dispatch"`

---

### Task 7: Workflows, README, and workflow file tests

**Files:**
- Modify: `.github/workflows/review.yml` (run step only)
- Create: `.github/workflows/reply.yml`
- Modify: `README.md`
- Test: `tests/test_workflows.py` (new)

**Interfaces:**
- `review.yml`: change run line to `run: python3 .ai-reviewer/scripts/ai_review.py review`.
- `reply.yml`: reusable workflow per spec — `workflow_call` inputs `model` (default `deepseek-v4.1-flash`), `reject_forks` (boolean default true), `reviewer_ref` (required string), `mention` (default `@ai-review`); secret `OPENCODE_API_KEY` (required); top-level permissions `contents: read`, `pull-requests: write`, `issues: write`; job `ai-reply` on ubuntu-latest, timeout 10, job concurrency group `ai-review-${{ github.event.pull_request.number || github.event.issue.number }}`, cancel-in-progress true; steps: checkout `abugnais-org/ai-review-workflow` @ `reviewer_ref` into `.ai-reviewer` with `persist-credentials: false`, `actions/setup-python@v5` with `python-version: "3.15"`, run `python3 .ai-reviewer/scripts/ai_review.py reply` with env `GITHUB_TOKEN`, `OPENCODE_API_KEY`, `OPENCODE_MODEL: ${{ inputs.model }}`, `PR_NUMBER: ${{ github.event.pull_request.number || github.event.issue.number }}`, `EVENT_NAME: ${{ github.event_name }}`, `COMMENT_ID: ${{ github.event.comment.id }}`, `MENTION: ${{ inputs.mention }}`, `REJECT_FORKS: ${{ inputs.reject_forks }}`.
- `README.md`: update behavior (inline comments, replies, catch-up), document `reply.yml` inputs incl. `mention`, and replace the caller usage example with the new template: `on` adds `issue_comment: types: [created]` and `pull_request_review_comment: types: [created]`; concurrency group uses `github.event.pull_request.number || github.event.issue.number`; `guard` and `ai-review` jobs `if: github.event_name == 'pull_request_target'`; new `ai-reply` job with `if` matching comment events, not bot (`github.event.comment.user.login != 'github-actions[bot]'`, `github.event.comment.user.type != 'Bot'`), and for `issue_comment` only PRs (`github.event.issue.pull_request != null`), calling `reply.yml@<SHA>` with `reviewer_ref: <SHA>`; rollout note listing the five caller repos.

- [ ] **Step 1: Write failing test** `tests/test_workflows.py`

```python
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

    def test_readme_documents_new_triggers(self):
        text = (ROOT / "README.md").read_text()
        for needle in ("issue_comment", "pull_request_review_comment", "reply.yml", "mention"):
            self.assertIn(needle, text)
```

- [ ] **Step 2: Run to verify fail** — `python3 -m unittest discover -s tests -v` → FAIL (missing reply.yml / strings).

- [ ] **Step 3: Implement** the three files.

- [ ] **Step 4: Run full suite to verify pass**.

- [ ] **Step 5: Commit** `git add -A && git commit -m "ci: add reply workflow and document comment triggers"`

---

### Task 8: Roll out caller workflow updates

**Files (one PR per repo, all on branch `ai/ai-review-reply-comments` from `main`):**
- Modify: `.github/workflows/ai-review.yml` in `/Users/ahmad/code/bug-hunt/spotify-taste-playlist`, `kafka-elasticsearch-prototype`, `clickhouse-kafka-prototype`, `category-classifier`, `cronparser`.

**Interfaces:**
- `<SHA>` = `git -C /Users/ahmad/code/bug-hunt/ai-review-workflow rev-parse origin/main` after Task 7's PR is merged.

- [ ] **Step 1: Merge the ai-review-workflow PR** (Tasks 1–7) through its normal review/check gates and update local `main` (`git fetch origin && git checkout main && git pull --ff-only`); record `SHA`.
- [ ] **Step 2: For each caller repo**: ensure `main` is clean/up to date, create branch `ai/ai-review-reply-comments`, replace `.github/workflows/ai-review.yml` with the README caller template substituting `<SHA>`, commit `ci: add AI review reply triggers and workflow`, push, open PR, wait for checks (including `ai-review / ai-review`), merge.
- [ ] **Step 3: Verify rollout**: `gh workflow view ai-review.yml` / open one comment-triggered run per repo (or check the PR's checks passed). Confirm the five repos pin the same SHA as `abugnais-org/ai-review-workflow` `main`.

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
