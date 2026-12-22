from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Dict, List, Optional

CORRECTION_PATTERNS: List[re.Pattern[str]] = [
    re.compile(r"不要(再)?(用|这样|改|写|删)|别(用|改|删|这样)", re.IGNORECASE),
    re.compile(r"(改|换)成|错了|不对|不是这样|重新来|撤销", re.IGNORECASE),
    re.compile(r"\b(don't|do not|stop using|instead use|wrong|revert that)\b", re.IGNORECASE),
]


def detect_user_correction(text: str) -> bool:
    if not text or len(text) > 1200:
        return False
    return any(p.search(text) for p in CORRECTION_PATTERNS)


def _extract_step_fields(record: Dict[str, Any], idx: int) -> Dict[str, Any]:
    step_type = str(record.get("type") or record.get("stepType") or "").upper()
    status = str(record.get("status") or "").upper()
    tool_name = str(
        record.get("tool")
        or record.get("toolName")
        or (record.get("toolCall", {}) if isinstance(record.get("toolCall"), dict) else {}).get("name", "")
    )
    args = record.get("args")
    if args is None and isinstance(record.get("toolCall"), dict):
        args = record["toolCall"].get("args")
    output = record.get("output")
    if output is None:
        output = record.get("result") or record.get("text") or ""
    error = str(record.get("error") or "")
    if not error and status == "ERROR":
        error = str(output)[:300]

    return {
        "index": int(record.get("index", idx)),
        "type": step_type,
        "status": status,
        "tool": tool_name,
        "args": args if isinstance(args, dict) else {},
        "output": str(output),
        "error": error,
    }


def _iter_transcript_steps(transcript_path: Path) -> List[Dict[str, Any]]:
    if not transcript_path.exists():
        return []
    steps: List[Dict[str, Any]] = []
    try:
        with transcript_path.open("r", encoding="utf-8", errors="replace") as fh:
            for idx, line in enumerate(fh):
                line = line.strip()
                if not line:
                    continue
                try:
                    raw = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(raw, dict):
                    steps.append(_extract_step_fields(raw, idx))
    except OSError:
        return []
    return steps


def normalize_command(args: Dict[str, Any]) -> str:
    cmd = str(args.get("CommandLine") or args.get("command") or args.get("cmd") or "").strip()
    return " ".join(cmd.split())


def analyze_transcript(transcript_path: Optional[str], max_slice_chars: int = 3800) -> Dict[str, Any]:
    if not transcript_path:
        return {
            "turns": 0,
            "tool_calls": 0,
            "tool_errors": 0,
            "tool_return_bytes": 0,
            "error_tools": [],
            "error_slices": [],
            "error_text_blob": "",
        }

    steps = _iter_transcript_steps(Path(transcript_path).expanduser())
    turns = 0
    tool_calls = 0
    tool_errors = 0
    tool_return_bytes = 0
    error_indices: List[int] = []
    error_tools: List[str] = []
    error_blobs: List[str] = []

    for pos, step in enumerate(steps):
        if step["type"] in {"USER_INPUT", "PLANNER_RESPONSE"}:
            turns += 1
        if step["tool"]:
            tool_calls += 1
            tool_return_bytes += len(step["output"].encode("utf-8"))
            is_err = step["status"] == "ERROR" or bool(step["error"])
            if is_err:
                tool_errors += 1
                error_indices.append(pos)
                error_tools.append(step["tool"])
                error_blobs.append(f"{step['tool']} {normalize_command(step['args'])} {step['error']}")

    # Build compact slices around errors only (step - 1 .. step + 1), bounded by max_slice_chars.
    included: set[int] = set()
    for err_pos in error_indices[-6:]:
        for neighbor in (err_pos - 1, err_pos, err_pos + 1):
            if 0 <= neighbor < len(steps):
                included.add(neighbor)

    slices: List[Dict[str, Any]] = []
    used = 0
    for pos in sorted(included):
        st = steps[pos]
        compact_entry = {
            "index": st["index"],
            "type": st["type"],
            "tool": st["tool"],
            "status": st["status"],
            "cmd": normalize_command(st["args"])[:200],
            "error": st["error"][:280],
            "output_head": st["output"][:240],
        }
        encoded_len = len(json.dumps(compact_entry, ensure_ascii=False))
        if used + encoded_len > max_slice_chars:
            break
        slices.append(compact_entry)
        used += encoded_len

    return {
        "turns": turns,
        "tool_calls": tool_calls,
        "tool_errors": tool_errors,
        "tool_return_bytes": tool_return_bytes,
        "error_tools": sorted(set(error_tools)),
        "error_slices": slices,
        "error_text_blob": "\n".join(error_blobs),
    }


def count_recent_consecutive_command_failures(
    transcript_path: Optional[str],
    target_command: str,
    tail_bytes: int = 32768,
) -> int:
    """O(1) tail reader for PreToolUse circuit breaker without PostToolUse overhead."""
    if not transcript_path or not target_command:
        return 0
    path = Path(transcript_path).expanduser()
    if not path.exists():
        return 0

    norm_target = " ".join(target_command.strip().split())
    try:
        size = path.stat().st_size
        with path.open("rb") as fh:
            if size > tail_bytes:
                fh.seek(size - tail_bytes)
                fh.readline()  # discard partial first line
            chunk = fh.read().decode("utf-8", errors="replace")
    except OSError:
        return 0

    cmd_steps: List[Dict[str, Any]] = []
    for idx, line in enumerate(chunk.splitlines()):
        line = line.strip()
        if not line:
            continue
        try:
            raw = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(raw, dict):
            continue
        st = _extract_step_fields(raw, idx)
        if st["tool"] == "run_command":
            cmd_steps.append(st)

    consecutive = 0
    for st in reversed(cmd_steps):
        is_err = st["status"] == "ERROR" or bool(st["error"])
        cmd = normalize_command(st["args"])
        if is_err and cmd == norm_target:
            consecutive += 1
        else:
            break
    return consecutive
