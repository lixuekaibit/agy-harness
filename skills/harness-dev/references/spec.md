# Phase 1: SPEC (Lightweight Interactive Alignment)

Goal: Resolve requirement ambiguities before touching any code, without long
back-and-forth loops.

## Procedure

1. Read only the minimal existing files needed to understand current behavior
   and constraints.
2. Set stage:
   `python3 ../../scripts/workflow_cli.py stage --conv-id <id> --artifact-dir <dir> --set SPEC --tier <1|2>`
3. Identify only decision-changing ambiguities (scope boundary, data model,
   failure handling, compatibility, acceptance criteria).
4. Use `ask_question` with crisp multiple-choice options and a recommended
   default. Keep total Q&A to 1 or 2 focused rounds.
5. Write a compact specification (<=40 lines) to `<artifact_dir>/workflow/spec.md`:
   - Problem and goal
   - Explicit in-scope and out-of-scope items
   - Key design decisions agreed with the user
   - Concrete acceptance criteria and verification commands
6. Present a brief summary (<=10 lines) plus the link to `spec.md` and wait for
   user approval before entering PLAN.
