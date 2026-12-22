#!/usr/bin/env python3
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Dict, List

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.paths import (
    detect_workspace_context,
    pending_slices_dir,
    runtime_state_path,
    telemetry_jsonl_path,
)
from scripts.store import load_store, now_iso, record_injection_outcomes
from scripts.transcript_analyzer import analyze_transcript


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
        return {"injected_exp_ids": [], "user_corrections": []}
    try:
        raw = json.loads(state_file.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {"injected_exp_ids": [], "user_corrections": []}
    except (OSError, json.JSONDecodeError):
        return {"injected_exp_ids": [], "user_corrections": []}


def _detect_regressions(injected_ids: List[str], error_text_blob: str, tool_errors: int) -> Dict[str, bool]:
    if not injected_ids or tool_errors == 0:
        return {eid: False for eid in injected_ids}
    store = load_store()
    by_id = {item["id"]: item for item in store.get("items", [])}
    blob_lower = error_text_blob.lower()
    out: Dict[str, bool] = {}
    for eid in injected_ids:
        item = by_id.get(eid)
        if not item:
            out[eid] = False
            continue
        anti = str(item.get("anti_pattern", "")).strip().lower()
        slot = str(item.get("slot_key", "")).strip().lower()
        matched = False
        if anti:
            words = [w for w in anti.split() if len(w) >= 3]
            if any(w in blob_lower for w in words):
                matched = True
        if not matched and slot and len(slot) >= 4 and slot in blob_lower:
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
    user_corrections: List[str] = list(state.get("user_corrections", []))

    metrics = analyze_transcript(str(transcript_path) if transcript_path else None)
    regressions = _detect_regressions(injected_ids, metrics["error_text_blob"], metrics["tool_errors"])
    outcome = record_injection_outcomes(injected_ids, had_matching_regression=regressions)

    anomaly = metrics["tool_errors"] >= 2 or len(user_corrections) > 0
    record = {
        "timestamp": now_iso(),
        "conversation_id": conv_id,
        "repo": ctx.get("repo_name", ""),
        "termination_reason": str(payload.get("terminationReason", "")),
        "turns": metrics["turns"],
        "tool_calls": metrics["tool_calls"],
        "tool_errors": metrics["tool_errors"],
        "tool_return_bytes": metrics["tool_return_bytes"],
        "user_corrections": len(user_corrections),
        "injected_exp_ids": injected_ids,
        "demoted_exp_ids": outcome.get("demoted", []),
        "anomaly": anomaly,
    }
    tel_path = telemetry_jsonl_path()
    tel_path.parent.mkdir(parents=True, exist_ok=True)
    with tel_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")

    if anomaly:
        safe_id = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in conv_id)[:40]
        slice_file = pending_slices_dir() / f"{now_iso().replace(':', '')}_{safe_id}.json"
        slice_payload = {
            "timestamp": now_iso(),
            "conversation_id": conv_id,
            "repo": ctx.get("repo_name", ""),
            "languages": ctx.get("languages", []),
            "user_corrections": user_corrections,
            "error_tools": metrics["error_tools"],
            "error_slices": metrics["error_slices"],
        }
        slice_file.write_text(json.dumps(slice_payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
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
