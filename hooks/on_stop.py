#!/usr/bin/env python3
from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Set

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.paths import (
    detect_workspace_context,
    pending_slices_dir,
    runtime_state_path,
    telemetry_jsonl_path,
)
from scripts.skills_opt import list_plugin_skill_names, record_skill_run
from scripts.store import load_store, now_iso, record_injection_outcomes
from scripts.transcript_analyzer import analyze_transcript
from scripts.workflow_cli import touch_workflow_heartbeat

GENERIC_REGRESSION_STOPWORDS: Set[str] = {
    "run_command",
    "read_file",
    "write_file",
    "edit_file",
    "search_web",
    "manage_task",
    "invoke_subagent",
    "working",
    "command",
    "commands",
    "shell",
    "file",
    "files",
    "path",
    "paths",
    "error",
    "errors",
    "failed",
    "failure",
    "status",
    "code",
    "exit",
    "output",
    "input",
    "tool",
    "tools",
    "step",
    "steps",
    "sandbox",
    "permission",
    "denied",
    "not",
    "the",
    "and",
    "for",
    "with",
    "from",
    "that",
    "this",
    "use",
    "using",
    "avoid",
    "never",
    "instead",
    "true",
    "false",
}

SPECIFIC_SHORT_COMMANDS: Set[str] = {"ls", "rm", "cp", "mv"}


def _read_stdin_json() -> Dict[str, Any]:
    raw = sys.stdin.read().strip()
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except json.JSONDecodeError:
        return {}


def _pick_cwd(payload: Dict[str, Any]) -> str:
    if payload.get("cwd"):
        return str(payload["cwd"])
    ws = payload.get("workspacePaths")
    if isinstance(ws, list) and ws:
        return str(ws[0])
    return ""


def _load_state(state_file: Path) -> Dict[str, Any]:
    if not state_file.exists():
        return {
            "injected_exp_ids": [],
            "injected_at_step": {},
            "user_corrections": [],
            "last_analyzed_step_index": -1,
            "last_correction_count": 0,
            "counted_skills": [],
        }
    try:
        raw = json.loads(state_file.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            raw.setdefault("injected_exp_ids", [])
            raw.setdefault("injected_at_step", {})
            raw.setdefault("user_corrections", [])
            raw.setdefault("last_analyzed_step_index", -1)
            raw.setdefault("last_correction_count", 0)
            raw.setdefault("counted_skills", [])
            return raw
    except (OSError, json.JSONDecodeError):
        pass
    return {
        "injected_exp_ids": [],
        "injected_at_step": {},
        "user_corrections": [],
        "last_analyzed_step_index": -1,
        "last_correction_count": 0,
        "counted_skills": [],
    }


def _save_state(state_file: Path, state: Dict[str, Any]) -> None:
    try:
        tmp = state_file.with_suffix(".tmp")
        tmp.write_text(
            json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        tmp.replace(state_file)
    except OSError:
        pass


def _extract_anti_tokens(anti_pattern: str) -> List[str]:
    tokens = re.findall(r"[a-z0-9_./-]{2,}", anti_pattern.lower())
    out: List[str] = []
    for tok in tokens:
        if tok in GENERIC_REGRESSION_STOPWORDS:
            continue
        if len(tok) >= 3 or tok in SPECIFIC_SHORT_COMMANDS:
            out.append(tok)
    return out


def _detect_regressions(
    injected_ids: List[str],
    new_error_events: List[Dict[str, Any]],
    injected_at_step: Dict[str, Any],
) -> Dict[str, bool]:
    if not injected_ids or not new_error_events:
        return {eid: False for eid in injected_ids}
    store = load_store()
    by_id = {item["id"]: item for item in store.get("items", [])}
    out: Dict[str, bool] = {}

    for eid in injected_ids:
        item = by_id.get(eid)
        if not item:
            out[eid] = False
            continue
        since_step = int(injected_at_step.get(eid, 0))
        relevant = [
            ev for ev in new_error_events if int(ev.get("index", 0)) >= since_step
        ]
        if not relevant:
            out[eid] = False
            continue

        cmd_blob = "\n".join(str(ev.get("cmd", "")) for ev in relevant).lower()
        err_blob = "\n".join(
            f"{ev.get('cmd', '')} {ev.get('error', '')}" for ev in relevant
        ).lower()

        anti_tokens = _extract_anti_tokens(str(item.get("anti_pattern", "")))
        slot = str(item.get("slot_key", "")).strip().lower()
        matched = False
        for tok in anti_tokens:
            if tok in SPECIFIC_SHORT_COMMANDS:
                if re.search(rf"(^|[\s;&|]){re.escape(tok)}(\s|$)", cmd_blob):
                    matched = True
                    break
            elif re.search(rf"(?<![a-z0-9_]){re.escape(tok)}(?![a-z0-9_])", err_blob):
                matched = True
                break
        if (
            not matched
            and slot
            and len(slot) >= 4
            and slot not in GENERIC_REGRESSION_STOPWORDS
            and re.search(rf"(?<![a-z0-9_]){re.escape(slot)}(?![a-z0-9_])", err_blob)
        ):
            matched = True
        out[eid] = matched
    return out


def handle_stop(payload: Dict[str, Any]) -> Dict[str, Any]:
    conv_id = str(payload.get("conversationId", "default"))
    artifact_dir = str(payload.get("artifactDirectoryPath", "") or "")
    transcript_path = payload.get("transcriptPath")
    cwd = _pick_cwd(payload)
    ctx = detect_workspace_context(cwd)

    state_file = runtime_state_path(conv_id, artifact_dir or None)
    state = _load_state(state_file)
    injected_ids: List[str] = list(state.get("injected_exp_ids", []))
    injected_at_step: Dict[str, Any] = dict(state.get("injected_at_step", {}))
    user_corrections: List[str] = list(state.get("user_corrections", []))
    last_analyzed = int(state.get("last_analyzed_step_index", -1))
    last_corr_count = int(state.get("last_correction_count", 0))
    counted_skills: Set[str] = set(state.get("counted_skills", []))

    metrics = analyze_transcript(
        str(transcript_path) if transcript_path else None,
        min_step_index=last_analyzed,
        known_skills=list_plugin_skill_names(),
    )
    new_errors = int(metrics.get("new_tool_errors", 0))
    new_error_events: List[Dict[str, Any]] = list(metrics.get("new_error_events", []))
    new_corrections = len(user_corrections) > last_corr_count

    regressions = _detect_regressions(injected_ids, new_error_events, injected_at_step)
    outcome = record_injection_outcomes(
        injected_ids, had_matching_regression=regressions
    )

    newly_counted_skills = record_skill_run(
        metrics.get("active_skill_steps", {}),
        new_error_events,
        had_new_correction=new_corrections,
        turns=int(metrics["turns"]),
        tool_return_bytes=int(metrics["tool_return_bytes"]),
        already_counted=counted_skills,
    )
    counted_skills.update(newly_counted_skills)

    wf_hb = touch_workflow_heartbeat(conv_id, artifact_dir or None)

    anomaly = (
        (new_errors >= 2)
        or (new_errors >= 1 and metrics["tool_errors"] >= 2)
        or new_corrections
    )
    record = {
        "timestamp": now_iso(),
        "conversation_id": conv_id,
        "repo": ctx.get("repo_name", ""),
        "termination_reason": str(payload.get("terminationReason", "")),
        "turns": metrics["turns"],
        "tool_calls": metrics["tool_calls"],
        "tool_errors": metrics["tool_errors"],
        "new_tool_errors": new_errors,
        "new_deterministic_errors": int(metrics.get("new_deterministic_errors", 0)),
        "new_transient_errors": int(metrics.get("new_transient_errors", 0)),
        "tool_return_bytes": metrics["tool_return_bytes"],
        "user_corrections": len(user_corrections),
        "active_skills": list(metrics.get("active_skills", [])),
        "failure_taxonomy": dict(metrics.get("failure_taxonomy", {})),
        "trajectory_flags": list(metrics.get("trajectory", {}).get("flags", [])),
        "unverified_code_edit": bool(metrics.get("trajectory", {}).get("unverified_code_edit", False)),
        "workflow_active": bool(wf_hb.get("active", False)),
        "workflow_stage": str(wf_hb.get("stage", "")),
        "injected_exp_ids": injected_ids,
        "demoted_exp_ids": outcome.get("demoted", []),
        "promoted_from_canary": outcome.get("promoted_from_canary", []),
        "anomaly": anomaly,
    }
    tel_path = telemetry_jsonl_path()
    tel_path.parent.mkdir(parents=True, exist_ok=True)
    with tel_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")

    state["last_analyzed_step_index"] = int(
        metrics.get("last_step_index", last_analyzed)
    )
    state["last_correction_count"] = len(user_corrections)
    state["counted_skills"] = sorted(counted_skills)
    _save_state(state_file, state)

    if anomaly:
        safe_id = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in conv_id)[
            :40
        ]
        slice_file = (
            pending_slices_dir() / f"{now_iso().replace(':', '')}_{safe_id}.json"
        )
        slice_payload = {
            "timestamp": now_iso(),
            "conversation_id": conv_id,
            "repo": ctx.get("repo_name", ""),
            "languages": ctx.get("languages", []),
            "active_skills": list(metrics.get("active_skills", [])),
            "user_corrections": user_corrections,
            "error_tools": metrics["error_tools"],
            "trajectory": metrics.get("trajectory", {}),
            "error_slices": metrics["error_slices"],
        }
        slice_file.write_text(
            json.dumps(slice_payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        # Keep only the latest 20 pending slices.
        existing = sorted(pending_slices_dir().glob("*.json"))
        if len(existing) > 20:
            for old in existing[: len(existing) - 20]:
                try:
                    old.unlink()
                except OSError:
                    pass

    return {"decision": "stop"}


def main() -> int:
    try:
        payload = _read_stdin_json()
        out = handle_stop(payload)
    except Exception:
        out = {"decision": "stop"}
    sys.stdout.write(json.dumps(out, ensure_ascii=False) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
