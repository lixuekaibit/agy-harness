# Phase 3: Single-Pass Two-Stage Review

Goal: Preserve independent Spec Compliance and Code Quality gates in one
read-only subagent call to cut review token cost in half.

## Procedure

1. Set stage `REVIEW` via `workflow_cli.py stage --set REVIEW`.
2. Generate bounded diff from the active worktree:
   `python3 ../../scripts/workflow_cli.py wt-diff --conv-id <id> --artifact-dir <dir>`
3. Dispatch ONE read-only `research` subagent (`Model="flash"` for routine
   changes; `"inherit"` for security or cross-module architecture changes).
4. Feed the subagent ONLY:
   - The 10-line WP spec and acceptance criteria
   - The compact `wt-diff` output and worktree path
   - The latest test exit code (never feed main chat history or self-praise)
5. Require strict two-section output in order:
   - **Stage 1: Spec Compliance (PASS / FAIL)**: Check missing requirements,
     broken constraints, or unrequested scope creep. If FAIL, list mandatory
     fixes and stop Stage 2.
   - **Stage 2: Code Quality & Test Rigor (only if Stage 1 PASS)**: Check edge
     cases, error handling, weak/mocked tests, and redundancy. Separate
     must-fix items from optional suggestions.
6. Fix all Stage 1 FAIL and Stage 2 must-fix items inside the worktree before
   merging a child WP (`wt-merge-child`) or moving to VERIFY.
