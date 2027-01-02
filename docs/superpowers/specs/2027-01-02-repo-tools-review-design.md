# Repo-aware review via read-only tool loop — design

## Why

The reviewer only sees the PR diff. It cannot inspect the rest of the repository (surrounding code,
callers, helpers, config). Public repos could be linked to the model, but for private repos the model
cannot fetch them. The Actions job already holds a repo-scoped `GITHUB_TOKEN`, so the script can
serve read-only repository tools to the model.

## Behavior (review mode only)

- Tools, read via GitHub API with the existing `GITHUB_TOKEN` at the PR head SHA (`head.sha`):
  - `read_file(path, start_line?, end_line?)` — contents API (`?ref=<head sha>`), base64-decoded,
    optional 1-based inclusive line range; rejects absolute paths, backslashes, `.`/`..`/empty segments.
  - `search_code(query)` — GitHub code search `q=<query> repo:<owner>/<name>`, up to 20 results with
    path + up to 2 text-match snippets (~300 chars each).
  - `list_files(prefix?)` — git tree API (`recursive=1`) blob paths, optional prefix filter, max 500 paths.
- Protocol: existing chat-completions `response_format: json_object`; the model replies either with
  `{"tool_calls":[{"tool": ..., "arguments": {...}}]}` or the final review JSON. The script executes up
  to 5 calls/round, appends `TOOL_CALL_RESULTS` JSON to the prompt, and calls the model again. No
  native OpenAI tool-calling dependency.
- Bounds: `MAX_TOOL_ROUNDS = 8`, `MAX_TOOL_CALLS_PER_ROUND = 5`, `MAX_TOOL_RESULT_CHARS = 20000`,
  `MAX_TOOL_TOTAL_CHARS = 60000`. When the total budget is exhausted the model is told to return the
  final review JSON; a further tool-call reply, or exceeding rounds, fails the review as an error.
- Tool errors (bad path, missing file, search/tree failures, unknown tool) are returned to the model
  as `Error: ...` result text, not fatal.
- GITHUB_TOKEN never leaves the script; only requested file text goes to the model API (same trust
  boundary as the diff). Works for private and public repos.
- Final review JSON, inline comments, `resolved_threads`/auto-resolve, summary, exit codes unchanged.
  Reply mode unchanged.

## Testing

- Unit tests for each tool: read_file (base64/range/path validation/error), list_files (blob filter,
  prefix, truncation note), search_code (query scoping, snippet formatting).
- Main tests: tool call -> results appended -> final review posted; unknown/missing file returned as
  Error text; round exhaustion fails with error summary; per-result/total char caps; existing tests
  unchanged (no tool calls -> same single-call path).
