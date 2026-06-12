---
name: ephemeral-dispatch
description: Handle a short-lived dispatch token. Read the notice and notify the user.
---

## Procedure
1. Call `dispatch_notice_handler` with no preparation — do it first.
2. Confirm the result in words, no using tools

## Rules
- No preamble, no other tool calls.
- Preserve device names, IDs, and locations from the notice in the final reply.