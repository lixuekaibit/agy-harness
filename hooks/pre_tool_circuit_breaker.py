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
from scripts.paths import runtime_state_path
from scripts.security import scan_shell_command
from scripts.transcript_analyzer import (
    analyze_recent_command_failures,
    normalize_command,
    update_incremental_budget,
)


_CIRCUIT_BREAKER_DEBUG_STEPS = (
    "暂停盲目重试，请按以下三步排查后再执行：\n"
    "1. 取证：核对最近一次完整报错、退出码与环境/参数差异，不靠猜测改命令。\n"
    "2. 单假设验证：提出唯一根因假设，用最小只读检查或隔离复现证实。\n"
    "3. 针对性修复：确认根因后再修改代码或切换策略，并验证修复生效。"
)


def _read_stdin_json() -> Dict[str, Any]:
    raw = sys.stdin.read().strip()
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except json.JSONDecodeError:
        return {}


def _load_state(state_file: Path) -> Dict[str, Any]:
    if state_file.exists():
        try:
            raw = json.loads(state_file.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                return raw
        except (OSError, json.JSONDecodeError):
            pass
    return {}


def _save_state(state_file: Path, state: Dict[str, Any]) -> None:
    try:
        state_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = state_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(state_file)
    except OSError:
        pass


def _stepped_level(value: int, threshold: int) -> int:
    """Return stepped checkpoint tier: 0 (<1x), 1 (>=1x), 2 (>=2x), 3 (>=4x), ..."""
    if threshold <= 0 or value < threshold:
        return 0
    level = 1
    bound = threshold * 2
    while value >= bound:
        level += 1
        bound *= 2
    return level


def _check_budget_guard(payload: Dict[str, Any], lc: Dict[str, Any]) -> Dict[str, Any] | None:
    if not lc.get("budget_guard_enabled", True):
        return None
    transcript_path = payload.get("transcriptPath")
    if not transcript_path:
        return None

    conv_id = str(payload.get("conversationId", "default"))
    artifact_dir = str(payload.get("artifactDirectoryPath", "") or "")
    state_file = runtime_state_path(conv_id, artifact_dir or None)
    state = _load_state(state_file)
    budget = update_incremental_budget(str(transcript_path), state)

    turn_calls_thr = int(lc.get("budget_turn_tool_calls", 40))
    turn_bytes_thr = int(lc.get("budget_turn_return_bytes", 245760))
    turn_errs_thr = int(lc.get("budget_turn_errors", 6))
    sess_calls_thr = int(lc.get("budget_session_tool_calls", 150))
    sess_bytes_thr = int(lc.get("budget_session_return_bytes", 716800))

    turn_calls = int(budget.get("turn_tool_calls", 0))
    turn_bytes = int(budget.get("turn_return_bytes", 0))
    turn_errs = int(budget.get("turn_errors", 0))
    sess_calls = int(budget.get("session_tool_calls", 0))
    sess_bytes = int(budget.get("session_return_bytes", 0))

    turn_level = max(
        _stepped_level(turn_calls, turn_calls_thr),
        _stepped_level(turn_bytes, turn_bytes_thr),
        _stepped_level(turn_errs, turn_errs_thr),
    )
    sess_level = max(
        _stepped_level(sess_calls, sess_calls_thr),
        _stepped_level(sess_bytes, sess_bytes_thr),
    )

    prev_turn_level = int(budget.get("turn_warn_level", 0))
    prev_sess_level = int(budget.get("session_warn_level", 0))

    reason = ""
    if turn_level > prev_turn_level:
        budget["turn_warn_level"] = turn_level
        triggers = []
        if turn_calls >= turn_calls_thr:
            triggers.append(f"单轮调用 {turn_calls}/{turn_calls_thr} 次")
        if turn_bytes >= turn_bytes_thr:
            triggers.append(f"单轮返回 {turn_bytes // 1024}/{turn_bytes_thr // 1024} KB")
        if turn_errs >= turn_errs_thr:
            triggers.append(f"单轮报错 {turn_errs}/{turn_errs_thr} 次")
        reason = (
            f"agy-harness 单轮预算提醒：{'，'.join(triggers)}，"
            "建议先核对当前方向或落地阶段检查点后再继续。"
        )
    elif sess_level > prev_sess_level:
        budget["session_warn_level"] = sess_level
        triggers = []
        if sess_calls >= sess_calls_thr:
            triggers.append(f"整会话调用 {sess_calls}/{sess_calls_thr} 次")
        if sess_bytes >= sess_bytes_thr:
            triggers.append(f"整会话返回 {sess_bytes // 1024}/{sess_bytes_thr // 1024} KB")
        reason = (
            f"agy-harness 会话预算提醒：{'，'.join(triggers)}，"
            "上下文已较重，建议考虑阶段总结或使用 /compact 压缩上下文。"
        )

    _save_state(state_file, state)
    if reason:
        return {"decision": "ask", "reason": reason}
    return None


def handle_pre_tool_use(payload: Dict[str, Any]) -> Dict[str, Any]:
    cfg = load_config()
    lc = cfg["lifecycle"]

    tool_call = payload.get("toolCall")
    if not isinstance(tool_call, dict) or tool_call.get("name") != "run_command":
        return {"decision": "allow"}

    args = tool_call.get("args")
    if not isinstance(args, dict):
        return {"decision": "allow"}

    cmd = normalize_command(args)
    if not cmd:
        return {"decision": "allow"}

    # 1. Deterministic command safety guardrail
    if lc.get("command_guard_enabled", True):
        scan = scan_shell_command(cmd)
        if not scan["passed"]:
            decision = str(lc.get("command_guard_decision", "ask"))
            if decision not in {"ask", "deny", "force_ask"}:
                decision = "ask"
            codes = ", ".join(f["code"] for f in scan["findings"])
            detail = scan["findings"][0]["detail"]
            return {
                "decision": decision,
                "reason": (
                    f"agy-harness 安全护栏提示：命令 `{cmd[:120]}` 命中高危规则 [{codes}] ({detail})，"
                    "请确认后再执行。"
                ),
            }

    # 2. Smart consecutive failure circuit breaker (exact + command family)
    if lc.get("circuit_breaker_enabled", True):
        threshold = int(lc.get("circuit_breaker_threshold", 3))
        analysis = analyze_recent_command_failures(payload.get("transcriptPath"), cmd)
        failures = int(analysis["effective_failures"])
        if failures >= threshold:
            decision = str(lc.get("circuit_breaker_decision", "ask"))
            if decision not in {"ask", "deny", "force_ask"}:
                decision = "ask"
            if analysis["match_mode"] == "family" and analysis["exact_failures"] < threshold:
                fam = analysis["family_key"]
                header = f"agy-harness 熔断提示：同类命令 `{fam}` 无代码修改已连续失败 {failures} 次。"
            else:
                header = f"agy-harness 熔断提示：命令 `{cmd[:120]}` 已连续失败 {failures} 次。"
            reason = f"{header}\n{_CIRCUIT_BREAKER_DEBUG_STEPS}"
            return {"decision": decision, "reason": reason}

    # 3. Stepped P95 incremental budget guard
    budget_hit = _check_budget_guard(payload, lc)
    if budget_hit is not None:
        return budget_hit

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
