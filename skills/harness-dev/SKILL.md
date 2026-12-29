---
name: harness-dev
description: >-
  Run low-context worktree-isolated engineering workflow (spec, plan, TDD,
  single-pass two-stage review, verified finish) for multi-file features or
  refactors. Skip for pure Q&A or single-file tweaks.
---

# Harness Dev (Worktree-Isolated Low-Context Workflow)

Orchestrate disciplined engineering with deterministic git worktrees while
keeping conversation context small. Read only the reference manual for the
active phase.

## Step 0: Complexity Triage

Classify the request before doing any heavy work:

- **Tier 0 (Single-file tweak or trivial bug)**: Skip this workflow. Edit in
  place, run a targeted verification command, and finish.
- **Tier 1 (2 to 4 files, clear requirements)**: Clarify any remaining ambiguity
  once via `ask_question`, write a <=15-line plan to `workflow/plan.md`, confirm
  with the user, then run a single task worktree through EXEC -> REVIEW ->
  VERIFY -> FINISH.
- **Tier 2 (Multi-module feature, refactor, or fuzzy requirements)**: Run the
  full pipeline SPEC -> PLAN -> EXEC -> REVIEW -> VERIFY -> FINISH with
  disjoint-file child worktrees where parallelizable.

## Phase Protocol (Read On Demand)

1. **SPEC (Tier 2 or ambiguous Tier 1)**: Read [spec.md](./references/spec.md).
   Set stage via `python3 ../../scripts/workflow_cli.py stage --set SPEC`, align
   requirements via `ask_question`, write `workflow/spec.md`, and wait for user
   confirmation. Suggest `/compact` after approval if context is already large.
2. **PLAN**: Read [plan.md](./references/plan.md).
   Set stage `PLAN`, write work packages with explicit file lists and verify
   commands to `workflow/plan.md`, run `workflow_cli.py plan-schedule` to
   separate parallel vs. serial batches, and wait for user confirmation.
3. **WORKTREE & EXEC**:
   - Create isolated worktree with baseline check:
     `python3 ../../scripts/workflow_cli.py wt-create --task <slug> --baseline-cmd "<cmd>"`
   - All edits MUST target paths inside the active `.worktrees/<slug>` directory,
     never the main repo root.
   - Follow Red-Green-Refactor per work package using targeted tests first.
   - For Tier 2 parallel batches, create child worktrees with `--parent <slug>`,
     feed subagents ONLY the 10-line slice, file list, worktree path, and verify
     command, then merge via `wt-merge-child`.
4. **REVIEW**: Read [review.md](./references/review.md).
   Export bounded diff via `workflow_cli.py wt-diff` and run a single-pass
   two-stage read-only subagent review (Stage 1 Spec Compliance, Stage 2 Code
   Quality and Test Rigor).
5. **VERIFY & FINISH**: Read [finish.md](./references/finish.md).
   Run full verification inside the worktree via `workflow_cli.py wt-verify`
   (binds `head_sha` + tree fingerprint), then finalize via `wt-finish`
   (`merge`, `pr`, `keep`, or `discard`). Never push or open a PR before the
   user approves the drafted commands.
