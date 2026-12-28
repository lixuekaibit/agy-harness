# agy-harness

A lightweight, low-context, self-optimizing harness plugin for Google Antigravity CLI (`agy`), inspired by [google-research/harness2](https://github.com/google-research/harness2) and designed to complement [INK-Q/agy-fast](https://github.com/INK-Q/agy-fast).

## Key Capabilities

- Zero external dependencies: pure Python 3 standard library.
- Cache-friendly low-context injection:
  - `SessionStart` injects at most 2 verified stable repo entries (<= 650 bytes) once per session; new `tool_guidance`/`guardrail` rules start in `canary` until verified via `PreInvocation`.
  - `PreInvocation` runs only at `invocationNum == 0` with debouncing, injects at most 2 dynamic matches (<= 700 bytes), and shows a zero-token user status line via `metadata.user_markdown`.
  - `PreToolUse` runs deterministic `run_command` safety guardrails, command-family circuit breaking, and O(1) incremental P95 budget checkpoints.
  - No `PostToolUse` hook overhead; trajectory taxonomy, telemetry, and regression tracking run once in `Stop`.
- Conflict-free bounded experience store (`experience.json` + auto-rendered `EXPERIENCE.md`):
  - Enforces strict character caps and per-scope active limits (`global`, `lang`, `tool`, `repo`).
  - Unique `(scope, slot_key)` active constraint with 4-state atomic mutations (`ADD`, `MERGE`, `SUPERSEDE`, `SCOPE_SPLIT`), plus cross-repo `PROMOTE_SCOPE` and `PROMOTE_SCRIPT`.
  - Deterministic retrieval precedence (`repo > tool > lang > global`) deduplicates shared slots.
- Reusable Python script toolbox (`scripts/toolbox.py`):
  - Distills noisy logs and multi-step flows into stdlib-only scripts supporting `--mode compact|full` and `--self-test`.
  - AST static security scanner blocks unsafe imports, `eval`/`exec`, `shell=True`, and sensitive path access.
  - Enforces compact output truncation (60 lines / 2500 chars) and auto-disables broken scripts after 2 consecutive failures.
- Full CLI management (`scripts/exp_cli.py`):
  - Filter and group experiences by project, scope, time (`--since 7d`), category, status, slot, or keyword.
  - Soft remove (with anti-resurrection blacklist and instant `restore`), hard `--purge`, snapshot `rollback`, and `health` telemetry reports.

## Installation

Install or link this repository into your global Antigravity plugins folder:

```bash
agy plugin validate --strict /Users/lixuekaibit/workspace/agy-harness
ln -s /Users/lixuekaibit/workspace/agy-harness ~/.gemini/config/plugins/agy-harness
```

Or copy it directly into `~/.gemini/config/plugins/agy-harness`. To disable at any time:

```bash
agy plugin disable agy-harness
```

## Quick CLI Usage (0 Token)

```bash
# List active experiences grouped by project/scope
python3 scripts/exp_cli.py list --group-by scope

# Filter by repository and time window
python3 scripts/exp_cli.py list --repo ai-dynamic-island --since 14d --sort created

# Inspect or remove an experience
python3 scripts/exp_cli.py show EXP-001
python3 scripts/exp_cli.py remove EXP-001
python3 scripts/exp_cli.py restore EXP-001

# Review queued proposals, check store health, and run zero-token regression
python3 scripts/exp_cli.py proposals list
python3 scripts/exp_cli.py health
python3 scripts/exp_cli.py regress --cwd .
```

## Running Tests

```bash
python3 -m unittest discover -s tests -v
```
