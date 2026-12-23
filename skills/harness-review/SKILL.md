---
name: harness-review
description: >-
  Review, inspect, approve, edit, or drop pending agy-harness experience and
  script proposals queued for user approval. Use when the user asks to review
  staged harness proposals or runs /harness-review.
---

# Harness Review

Inspect and apply pending proposals stored in the plugin data directory.

## Procedure

1. List pending proposals:
   - Run `python3 ../../scripts/exp_cli.py proposals list`
   - For `PATCH_SKILL` proposals, inspect compact diff previews without loading
     full files via `python3 ../../scripts/exp_cli.py proposals preview <PROP-ID>`.
2. Summarize each pending proposal cleanly:
   - Proposal ID, operation (`ADD`, `MERGE`, `SUPERSEDE`, `SCOPE_SPLIT`,
     `PROMOTE_SCOPE`, `PROMOTE_SCRIPT`, `PATCH_SKILL`)
   - Target `scope` and `slot_key` (or `skill_name` and updated files)
   - Previous active entry in that slot (if any) vs. proposed rule or diff preview
   - Security scan summary (text poisoning check, AST scan, `--self-test`,
     strict plugin validation, and non-blocking advisories)
3. If the user asks to inspect a staged script or full diff, read only the
   requested file/section before applying.
4. Execute only the user's explicit decision:
   - Approve: `python3 ../../scripts/exp_cli.py proposals apply <PROP-ID>`
   - Reject: `python3 ../../scripts/exp_cli.py proposals drop <PROP-ID>`
5. Report the resulting `EXP-ID` or `skill_snapshot_id`, any archived or
   superseded IDs, and remind the user that `python3 ../../scripts/exp_cli.py rollback`
   (or `rollback --skill` for `PATCH_SKILL`) reverts the last write.
