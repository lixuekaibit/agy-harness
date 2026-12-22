#!/usr/bin/env python3
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Dict

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.paths import runtime_state_path
from scripts.retrieve import retrieve_for_session_start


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


def _save_state(state_file: Path, state: Dict[str, Any]) -> None:
    tmp = state_file.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(state_file)


def handle_session_start(payload: Dict[str, Any]) -> Dict[str, Any]:
    cwd = _pick_cwd(payload)
    conv_id = str(payload.get("conversationId", "default"))
    artifact_dir = str(payload.get("artifactDirectoryPath", "") or "")

    res = retrieve_for_session_start(cwd)
    injected_ids = [item["id"] for item in res["items"]]
    state_file = runtime_state_path(conv_id, artifact_dir or None)
    _save_state(
        state_file,
        {
            "conversation_id": conv_id,
            "cwd": cwd,
            "injected_exp_ids": injected_ids,
            "injected_buckets": [],
            "user_corrections": [],
        },
    )

    if not res["items"]:
        return {}

    return {
        "injectSteps": [
            {
                "systemMessage": {
                    "systemMessage": res["text"],
                    "metadata": {"user_markdown": res["user_markdown"]},
                }
            }
        ]
    }


def main() -> int:
    try:
        payload = _read_stdin_json()
        out = handle_session_start(payload)
    except Exception:
        out = {}
    sys.stdout.write(json.dumps(out, ensure_ascii=False) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
