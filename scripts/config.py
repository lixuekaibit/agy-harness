from __future__ import annotations

import copy
import json
from typing import Any, Dict

from scripts.paths import config_json_path

DEFAULT_CONFIG: Dict[str, Any] = {
    "limits": {
        "cue_max_chars": 80,
        "action_max_chars": 140,
        "anti_pattern_max_chars": 100,
        "evidence_max_chars": 120,
        "max_active_per_scope": {
            "global": 15,
            "lang": 10,
            "tool": 10,
            "repo": 15,
        },
    },
    "injection": {
        "session_start_max_items": 2,
        "session_start_max_bytes": 650,
        "pre_invocation_max_items": 2,
        "pre_invocation_max_bytes": 700,
        "min_score_threshold": 2.0,
    },
    "lifecycle": {
        "stale_days": 30,
        "script_stale_days": 45,
        "max_consecutive_regressions": 2,
        "script_max_consecutive_failures": 2,
        "canary_min_helped": 1,
        "circuit_breaker_enabled": True,
        "circuit_breaker_threshold": 3,
        "circuit_breaker_decision": "ask",
        "command_guard_enabled": True,
        "command_guard_decision": "ask",
        "budget_guard_enabled": True,
        "budget_turn_tool_calls": 40,
        "budget_turn_return_bytes": 245760,
        "budget_turn_errors": 6,
        "budget_session_tool_calls": 150,
        "budget_session_return_bytes": 716800,
    },
    "approval": {
        "auto_approve_low_risk_text": False,
    },
    "toolbox": {
        "compact_max_lines": 60,
        "compact_max_chars": 2500,
    },
    "skills": {
        "description_advisory_chars": 240,
        "body_advisory_lines": 250,
        "total_index_advisory_chars": 2000,
        "min_samples_for_rate": 3,
        "error_rate_advisory": 0.30,
        "consecutive_anomalies_advisory": 2,
        "preview_max_lines": 60,
        "preview_max_chars": 2500,
        "require_trigger_eval_on_desc_change": True,
        "trigger_eval_min_positive": 3,
        "trigger_eval_min_negative": 3,
    },
    "workflow": {
        "anchor_max_bytes": 300,
        "max_active_worktrees": 4,
        "worktree_dir_name": ".worktrees",
        "branch_prefix": "harness/",
        "worktree_auto_clean_hours": 24,
        "worktree_auto_clean_merged": True,
        "git_hook_timeout_sec": 1.5,
        "unverified_edit_check_enabled": True,
        "diff_max_lines": 120,
        "diff_max_chars": 6000,
    },
}


def _deep_merge(base: Dict[str, Any], override: Dict[str, Any]) -> Dict[str, Any]:
    merged = copy.deepcopy(base)
    for key, val in override.items():
        if isinstance(val, dict) and isinstance(merged.get(key), dict):
            merged[key] = _deep_merge(merged[key], val)
        else:
            merged[key] = val
    return merged


def load_config() -> Dict[str, Any]:
    path = config_json_path()
    if not path.exists():
        return copy.deepcopy(DEFAULT_CONFIG)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            return _deep_merge(DEFAULT_CONFIG, raw)
    except (OSError, json.JSONDecodeError):
        pass
    return copy.deepcopy(DEFAULT_CONFIG)


def save_config(cfg: Dict[str, Any]) -> None:
    path = config_json_path()
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)
