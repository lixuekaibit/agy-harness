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
2. Summarize each pending proposal cleanly:
   - Proposal ID, operation (`ADD`, `MERGE`, `SUPERSEDE`, `SCOPE_SPLIT`,
     `PROMOTE_SCOPE`, `PROMOTE_SCRIPT`)
   - Target `scope` and `slot_key`
   - Previous active entry in that slot (if any) vs. proposed rule
   - Security scan summary (text poisoning check, AST scan, and `--self-test`
     status for scripts)
3. If the user asks to inspect a staged script, read and show the staged file
   at `proposal.staged_script` before applying.
4. Execute only the user's explicit decision:
   - Approve: `python3 ../../scripts/exp_cli.py proposals apply <PROP-ID>`
   - Reject: `python3 ../../scripts/exp_cli.py proposals drop <PROP-ID>`
5. Report the resulting `EXP-ID`, any archived or superseded IDs, and remind the
   user that `python3 ../../scripts/exp_cli.py rollback` reverts the last write.
