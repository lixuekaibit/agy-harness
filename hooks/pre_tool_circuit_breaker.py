#!/usr/bin/env python3
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Dict

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.config import load_config
from scripts.transcript_analyzer import count_recent_consecutive_command_failures, normalize_command


def _read_stdin_json() -> Dict[str, Any]:
    raw = sys.stdin.read().strip()
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except json.JSONDecodeError:
        return {}


def handle_pre_tool_use(payload: Dict[str, Any]) -> Dict[str, Any]:
    cfg = load_config()
    lc = cfg["lifecycle"]
    if not lc.get("circuit_breaker_enabled", True):
        return {"decision": "allow"}

    tool_call = payload.get("toolCall")
    if not isinstance(tool_call, dict) or tool_call.get("name") != "run_command":
        return {"decision": "allow"}

    args = tool_call.get("args")
    if not isinstance(args, dict):
        return {"decision": "allow"}

    cmd = normalize_command(args)
    if not cmd:
        return {"decision": "allow"}

    threshold = int(lc.get("circuit_breaker_threshold", 3))
    failures = count_recent_consecutive_command_failures(payload.get("transcriptPath"), cmd)
    if failures >= threshold:
        decision = str(lc.get("circuit_breaker_decision", "ask"))
        if decision not in {"ask", "deny", "force_ask"}:
            decision = "ask"
        return {
            "decision": decision,
            "reason": (
                f"agy-harness 熔断提示：命令 `{cmd[:120]}` 已连续失败 {failures} 次，"
                "建议先排查根因或切换策略后再重试。"
            ),
        }
    return {"decision": "allow"}


def main() -> int:
    try:
        payload = _read_stdin_json()
        out = handle_pre_tool_use(payload)
    except Exception:
        out = {"decision": "allow"}
    sys.stdout.write(json.dumps(out, ensure_ascii=False) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
