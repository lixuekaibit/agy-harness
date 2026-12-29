#!/usr/bin/env python3
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Dict, List

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.paths import runtime_state_path
from scripts.retrieve import retrieve_for_pre_invocation
from scripts.transcript_analyzer import detect_user_correction
from scripts.workflow_cli import format_workflow_anchor


def _read_stdin_json() -> Dict[str, Any]:
    raw = sys.stdin.read().strip()
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except json.JSONDecodeError:
        return {}


def _load_state(state_file: Path, conv_id: str, cwd: str) -> Dict[str, Any]:
    if state_file.exists():
        try:
            raw = json.loads(state_file.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                return raw
        except (OSError, json.JSONDecodeError):
            pass
    return {
        "conversation_id": conv_id,
        "cwd": cwd,
        "injected_exp_ids": [],
        "injected_buckets": [],
        "user_corrections": [],
    }


def _save_state(state_file: Path, state: Dict[str, Any]) -> None:
    tmp = state_file.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(state_file)


def _pick_cwd(payload: Dict[str, Any]) -> str:
    if payload.get("cwd"):
        return str(payload["cwd"])
    ws = payload.get("workspacePaths")
    if isinstance(ws, list) and ws:
        return str(ws[0])
    return ""


def handle_pre_invocation(payload: Dict[str, Any]) -> Dict[str, Any]:
    # Only run on invocationNum == 0 to avoid repeated injection on follow-up tool calls.
    if int(payload.get("invocationNum", 0)) != 0:
        return {}

    cwd = _pick_cwd(payload)
    conv_id = str(payload.get("conversationId", "default"))
    artifact_dir = str(payload.get("artifactDirectoryPath", "") or "")
    user_input = str(payload.get("lastUserInput", "") or "")
    bucket = f"step_{int(payload.get('initialNumSteps', 0))}"

    state_file = runtime_state_path(conv_id, artifact_dir or None)
    state = _load_state(state_file, conv_id, cwd)

    if detect_user_correction(user_input):
        corrections: List[str] = list(state.get("user_corrections", []))
        snippet = user_input.strip()[:180]
        if snippet and (not corrections or corrections[-1] != snippet):
            corrections.append(snippet)
            state["user_corrections"] = corrections[-10:]

    buckets = list(state.get("injected_buckets", []))
    if bucket in buckets:
        _save_state(state_file, state)
        return {}

    already_injected = set(state.get("injected_exp_ids", []))
    res = retrieve_for_pre_invocation(cwd, user_input, exclude_ids=already_injected)
    anchor = format_workflow_anchor(conv_id, artifact_dir or None)
    anchor_text = anchor.get("text", "")
    anchor_md = anchor.get("user_markdown", "")
    buckets.append(bucket)
    state["injected_buckets"] = buckets[-20:]

    if not res["items"] and not anchor_text:
        _save_state(state_file, state)
        return {}

    if res["items"]:
        new_ids = [item["id"] for item in res["items"]]
        step_num = int(payload.get("initialNumSteps", 0))
        injected_at = dict(state.get("injected_at_step", {}))
        for eid in new_ids:
            injected_at.setdefault(eid, step_num)
        state["injected_at_step"] = injected_at
        state["injected_exp_ids"] = sorted(already_injected | set(new_ids))
    _save_state(state_file, state)

    sys_parts = [p for p in (anchor_text, res["text"]) if p]
    md_parts = [p for p in (anchor_md, res["user_markdown"]) if p]

    return {
        "injectSteps": [
            {
                "systemMessage": {
                    "systemMessage": "\n".join(sys_parts),
                    "metadata": {"user_markdown": " | ".join(md_parts)},
                }
            }
        ]
    }


def main() -> int:
    try:
        payload = _read_stdin_json()
        out = handle_pre_invocation(payload)
    except Exception:
        out = {}
    sys.stdout.write(json.dumps(out, ensure_ascii=False) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
