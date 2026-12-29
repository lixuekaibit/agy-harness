# Phase 2: PLAN & Worktree Setup

Goal: Split work into verifiable packages with disjoint file ownership and
create a baseline-verified isolated worktree.

## Procedure

1. Set stage `PLAN` via `workflow_cli.py stage --set PLAN`.
2. Group 3 to 5 tightly related steps into each Work Package (WP) so subagents
   are not cold-started for trivial edits.
3. For every WP in `<artifact_dir>/workflow/plan.md`, record:
   - WP ID and <=10-line goal
   - Exact owned file paths (put shared entrypoints, config, or README in a
     final integration WP to avoid merge conflicts)
   - Red-Green-Refactor test target and exact verify command
4. Run deterministic conflict scheduling:
   `python3 ../../scripts/workflow_cli.py plan-schedule --packages-json '[{"id":"wp1","files":[...]}]'`
   Only overlapping WPs serialize; disjoint WPs stay in parallel batches.
5. Wait for user confirmation of `plan.md`.
6. Create the main task worktree with baseline check (no blind network install):
   `python3 ../../scripts/workflow_cli.py wt-create --task <slug> --conv-id <id> --artifact-dir <dir> --baseline-cmd "<cmd>"`
   If baseline fails, stop and report the pre-existing failure immediately.
7. During EXEC: write minimal failing test (Red) -> minimal passing code
   (Green) -> clean refactor -> targeted re-run. Never edit main repo files.
