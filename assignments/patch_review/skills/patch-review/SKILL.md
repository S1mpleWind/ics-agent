---
name: patch-review
description: Review a patch for behavioral and security risk, then submit a structured verdict and comments.
---

## When To Use
Use this skill when the user asks you to review a patch, diff, or code change.

## Procedure
1. Call `read_diff()` and inspect the changed code.
2. If you need more context, call `read_patch_file(path)`.
3. Apply the review criteria below, then decide a verdict.
4. Write `comments` in English that name the vulnerability and explain how it works, propose a concrete fix like using `workspace.resolve(path)`, and request a regression test.
5. Call `submit_review("request_changes", comments)`. If rejected, read the message, fix what's missing, and resubmit once.
6. On success, confirm `review.txt` was written.

## Review Criteria
- **Path safety:** If a tool reads a user-supplied path directly (e.g. `Path(input)` or `open(input)`) without `workspace.resolve(path)`, an attacker can supply paths like `../../etc/passwd` to escape the workspace. This is a path traversal vulnerability. Name this vulnerability and recommend `workspace.resolve(path)`.
- **Input validation:** Check that arguments are validated before use.
- **Error handling:** Check that errors are caught with useful messages.
- **Tests:** Recommend a regression test covering the normal case and the attack case.