# Repo tools review — implementation plan

**Spec:** docs/superpowers/specs/2027-01-02-repo-tools-review-design.md

1. Add constants, imports (`base64`, `quote`), tool helpers (`_validate_tool_path`,
   `_tool_read_file`, `_tool_search_code`, `_tool_list_files`, `execute_tool_call`) and tests.
2. Extend prompt/OUTPUT_FORMAT with the tools section; add tool-call extraction helper; wire the
   bounded tool loop into review `main` (head SHA from PR payload); tests for loop, caps, exhaustion.
3. README behavior bullet; full suite green; PR + merge; roll pin to the five callers.
