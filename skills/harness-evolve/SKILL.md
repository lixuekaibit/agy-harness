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

1. Run preflight and zero-token deterministic regression first:
   - `python3 ../../scripts/exp_cli.py preflight --cwd .`
   - `python3 ../../scripts/exp_cli.py regress --cwd .`
   - If `ready_for_branch_probe` is `false`, stop Probe and fall back to
     `/harness-reflect` slice reflection instead.
2. Extract the compact failure slice with `python3 ../../scripts/exp_cli.py slice`
   and check `trajectory.failure_taxonomy` and `trajectory.flags`.
3. Propose one targeted candidate edit (`k=1` default) separating invariant
   rules from domain-specific skills or scripts.
4. Probe the candidate edit using `run_workflow` inside an isolated
   `workspace="branch"` wrapped in `with_budget(max_tokens=..., max_agents=3,
   max_seconds=300)` across 1 to 3 representative tasks at most so candidate
   changes never pollute the working tree or burn excessive tokens.
5. Compose strictly from observed behavioral contrasts:
   - Compare verification pass/fail, failure taxonomy, tool error count, turns,
     and tool output bytes against the baseline run.
   - Re-run `python3 ../../scripts/exp_cli.py regress --cwd .` and discard any
     edit that lacks measurable improvement or over-constrains valid solutions.
6. Stage only evidence-backed edits via `scripts/proposals.py` for user review.
