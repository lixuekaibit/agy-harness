---
name: harness-evolve
description: >-
  Run contrastive task-level Propose-Probe-Compose harness optimization in an
  isolated branch workspace for recurring hard failures, gated by preflight and
  strict token budgets. Use when the user asks to evolve the harness or runs
  /harness-evolve.
---

# Harness Evolve (Task-Level Propose-Probe-Compose)

Use this skill only for recurring, reproducible failures with an objective
verification command (build, test, or lint).

## Procedure

1. Run preflight first to avoid slow or unsafe branch clones:
   - `python3 ../../scripts/exp_cli.py preflight --cwd .`
   - If `ready_for_branch_probe` is `false`, stop Probe and fall back to
     `/harness-reflect` slice reflection instead.
2. Extract the compact failure slice with `python3 ../../scripts/exp_cli.py slice`.
3. Propose one targeted candidate edit (`k=1` default) separating invariant
   rules from domain-specific skills or scripts.
4. Probe the candidate edit using `run_workflow` inside an isolated
   `workspace="branch"` wrapped in `with_budget(max_tokens=..., max_agents=3,
   max_seconds=300)` so candidate changes never pollute the working tree.
5. Compose strictly from observed behavioral contrasts:
   - Compare verification pass/fail, tool error count, turns, and tool output
     bytes against the baseline run.
   - Discard any edit that lacks measurable improvement or over-constrains valid
     solutions.
6. Stage only evidence-backed edits via `scripts/proposals.py` for user review.
