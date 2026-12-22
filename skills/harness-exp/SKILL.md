---
name: harness-exp
description: >-
  Query, filter, inspect, remove, restore, or health-check stored agy-harness
  experiences and toolbox scripts by project, time, status, or keyword. Use when
  the user wants to view, manage, or delete experiences or runs /harness-exp.
---

# Harness Experience Manager

Manage the structured experience store via local CLI without dumping raw JSON
files into context.

## Common Operations

1. List and categorize experiences:
   - By project/scope: `python3 ../../scripts/exp_cli.py list --group-by scope`
   - By repository and time: `python3 ../../scripts/exp_cli.py list --repo <name> --since 14d --sort created`
   - By status or keyword: `python3 ../../scripts/exp_cli.py list --status all --q <keyword>`
2. Inspect one entry in full detail:
   - `python3 ../../scripts/exp_cli.py show <EXP-ID>`
3. Manually remove an experience:
   - Default soft remove (disables immediately, adds anti-resurrection
     blacklist, archives exclusive script, reversible):
     `python3 ../../scripts/exp_cli.py remove <EXP-ID>`
   - If the output reports `previously_superseded`, ask the user whether to
     re-activate that older entry (or pass `--restore-superseded`).
   - Hard purge (only when the user explicitly requests permanent deletion):
     `python3 ../../scripts/exp_cli.py remove <EXP-ID> --purge`
4. Restore a soft-removed experience:
   - `python3 ../../scripts/exp_cli.py restore <EXP-ID>`
5. Run health check and telemetry report:
   - `python3 ../../scripts/exp_cli.py health`
   - List registered toolbox scripts: `python3 ../../scripts/toolbox.py list`
