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

TRANSIENT_ERROR_PATTERNS: List[re.Pattern[str]] = [
    re.compile(r"\b(502|503|504|429)\b", re.IGNORECASE),
    re.compile(
        r"service\s+unavailable|too\s+many\s+requests|gateway\s+timeout|bad\s+gateway|"
        r"temporarily\s+unavailable|rate\s+limit|readtimeout|timed\s+out|"
        r"connection\s+(reset|refused|aborted)|temporary\s+failure\s+in\s+name\s+resolution",
        re.IGNORECASE,
    ),
]

_SKILL_FILE_RE = re.compile(r"/skills/([a-z0-9][a-z0-9_-]{0,63})/SKILL\.md\b", re.IGNORECASE)
_SKILL_SCRIPT_RE = re.compile(r"/skills/([a-z0-9][a-z0-9_-]{0,63})/scripts/", re.IGNORECASE)
_SKILL_SLASH_RE = re.compile(r"(?:^|\s)/(?:[a-z0-9_-]+:)?([a-z0-9][a-z0-9_-]{1,63})\b")


def classify_error_kind(error_text: str, cmd: str = "") -> str:
    """Classify an error as external transient vs deterministic defect."""
    blob = f"{error_text} {cmd}".strip()
    if any(p.search(blob) for p in TRANSIENT_ERROR_PATTERNS):
        return "transient"
    return "deterministic"


def extract_active_skills(
    steps: List[Dict[str, Any]],
    known_skills: Optional[set[str]] = None,
) -> Dict[str, int]:
    """Return {skill_name: first_step_index} for skills activated in transcript steps."""
    found: Dict[str, int] = {}

    def _mark(name: str, step_idx: int) -> None:
        key = name.strip().lower()
        if not key:
            return
        if key not in found or step_idx < found[key]:
            found[key] = step_idx

    for step in steps:
        idx = int(step.get("index", 0))
        tool = str(step.get("tool", ""))
        args = step.get("args") if isinstance(step.get("args"), dict) else {}

        if tool == "read_file":
            path_val = _unwrap_json_str(args.get("Path") or args.get("path") or "")
            m = _SKILL_FILE_RE.search(path_val.replace("\\", "/"))
            if m:
                _mark(m.group(1), idx)

        if tool == "run_command":
            cmd_val = normalize_command(args).replace("\\", "/")
            for m in _SKILL_SCRIPT_RE.finditer(cmd_val):
                _mark(m.group(1), idx)
            for m in _SKILL_FILE_RE.finditer(cmd_val):
                _mark(m.group(1), idx)

        if step.get("type") == "USER_INPUT":
            out_text = str(step.get("output", ""))
            for m in _SKILL_FILE_RE.finditer(out_text.replace("\\", "/")):
                _mark(m.group(1), idx)
            if known_skills:
                for m in _SKILL_SLASH_RE.finditer(out_text):
                    cand = m.group(1).lower()
                    if cand in known_skills:
                        _mark(cand, idx)

    return found


def detect_user_correction(text: str) -> bool:
    if not text or len(text) > 1200:
        return False
    return any(p.search(text) for p in CORRECTION_PATTERNS)


def _unwrap_json_str(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        s = value.strip()
        if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
            try:
                decoded = json.loads(s)
                if isinstance(decoded, str):
                    return decoded
            except json.JSONDecodeError:
                pass
        return value
    return str(value)


def _parse_exit_code(value: Any) -> Optional[int]:
    if value is None or value == "":
        return None
    try:
        return int(str(value).strip())
    except ValueError:
        return None


_SANDBOX_HINT_RE = re.compile(
    r"There were sandbox errors that may or may not be related to the failure\."
    r"[^\n]*BypassSandbox[^\n]*",
    re.IGNORECASE,
)


def _strip_step_timestamps(text: str) -> str:
    lines = text.splitlines()
    while lines and (lines[0].startswith("Created At:") or lines[0].startswith("Completed At:")):
        lines.pop(0)
    cleaned = "\n".join(lines).strip() or text.strip()
    cleaned = _SANDBOX_HINT_RE.sub("[sandbox]", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n", cleaned)
    return cleaned.strip()


def _extract_step_fields(
    record: Dict[str, Any],
    idx: int,
    pending_calls: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    step_type = str(record.get("type") or record.get("stepType") or "").upper()
    status = str(record.get("status") or "").upper()

    if step_type == "PLANNER_RESPONSE" and pending_calls is not None:
        raw_calls = record.get("tool_calls")
        if isinstance(raw_calls, list):
            pending_calls[:] = [c for c in raw_calls if isinstance(c, dict)]
        else:
            pending_calls.clear()

    tool_name = str(
        record.get("tool")
        or record.get("toolName")
        or (record.get("toolCall", {}) if isinstance(record.get("toolCall"), dict) else {}).get("name", "")
    )
    args = record.get("args")
    if args is None and isinstance(record.get("toolCall"), dict):
        args = record["toolCall"].get("args")

    if not tool_name and step_type == "GENERIC" and pending_calls:
        matched_call = pending_calls.pop(0)
        tool_name = str(matched_call.get("name") or "")
        if args is None and isinstance(matched_call.get("args"), dict):
            args = matched_call["args"]

    output = record.get("output")
    if output is None:
        output = record.get("result")
    if output is None:
        output = record.get("content")
    if output is None:
        output = record.get("text") or ""

    exit_code = _parse_exit_code(record.get("exit_code"))
    error = str(record.get("error") or "")
    is_error = status == "ERROR" or bool(error) or (exit_code is not None and exit_code != 0)
    if not error and is_error:
        error = _strip_step_timestamps(str(output))[:300]

    raw_idx = record.get("step_index", record.get("index", idx))
    try:
        step_idx = int(raw_idx)
    except (TypeError, ValueError):
        step_idx = idx

    return {
        "index": step_idx,
        "type": step_type,
        "status": status,
        "tool": tool_name,
        "args": args if isinstance(args, dict) else {},
        "output": str(output),
        "exit_code": exit_code,
        "is_error": is_error,
        "error": error,
    }


def _iter_transcript_steps(transcript_path: Path) -> List[Dict[str, Any]]:
    if not transcript_path.exists():
        return []
    steps: List[Dict[str, Any]] = []
    pending_calls: List[Dict[str, Any]] = []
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
                    steps.append(_extract_step_fields(raw, idx, pending_calls))
    except OSError:
        return []
    return steps


def normalize_command(args: Dict[str, Any]) -> str:
    raw_cmd = args.get("CommandLine")
    if raw_cmd is None:
        raw_cmd = args.get("command")
    if raw_cmd is None:
        raw_cmd = args.get("cmd")
    cmd = _unwrap_json_str(raw_cmd).strip()
    return " ".join(cmd.split())


def analyze_transcript(
    transcript_path: Optional[str],
    max_slice_chars: int = 3800,
    min_step_index: int = -1,
    known_skills: Optional[set[str]] = None,
) -> Dict[str, Any]:
    if not transcript_path:
        return {
            "turns": 0,
            "tool_calls": 0,
            "tool_errors": 0,
            "new_tool_errors": 0,
            "new_deterministic_errors": 0,
            "new_transient_errors": 0,
            "last_step_index": min_step_index,
            "tool_return_bytes": 0,
            "error_tools": [],
            "error_slices": [],
            "error_text_blob": "",
            "new_error_events": [],
            "active_skills": [],
            "active_skill_steps": {},
        }

    steps = _iter_transcript_steps(Path(transcript_path).expanduser())
    active_skill_steps = extract_active_skills(steps, known_skills=known_skills)
    turns = 0
    tool_calls = 0
    tool_errors = 0
    new_tool_errors = 0
    new_deterministic_errors = 0
    new_transient_errors = 0
    last_step_index = min_step_index
    tool_return_bytes = 0
    error_indices: List[int] = []
    new_error_indices: List[int] = []
    error_tools: List[str] = []
    error_blobs: List[str] = []
    new_error_events: List[Dict[str, Any]] = []

    for pos, step in enumerate(steps):
        if step["index"] > last_step_index:
            last_step_index = step["index"]
        if step["type"] in {"USER_INPUT", "PLANNER_RESPONSE"}:
            turns += 1
        if step["tool"]:
            tool_calls += 1
            tool_return_bytes += len(step["output"].encode("utf-8"))
            is_err = bool(step["is_error"])
            if is_err:
                tool_errors += 1
                error_indices.append(pos)
                error_tools.append(step["tool"])
                cmd_norm = normalize_command(step["args"])
                error_blobs.append(f"{cmd_norm} {step['error']}".strip())
                if step["index"] > min_step_index:
                    new_tool_errors += 1
                    err_kind = classify_error_kind(step["error"], cmd_norm)
                    if err_kind == "transient":
                        new_transient_errors += 1
                    else:
                        new_deterministic_errors += 1
                    new_error_indices.append(pos)
                    new_error_events.append(
                        {
                            "index": step["index"],
                            "tool": step["tool"],
                            "cmd": cmd_norm,
                            "error": step["error"],
                            "error_kind": err_kind,
                        }
                    )

    # Build compact slices around errors only (step - 1 .. step + 1), bounded by max_slice_chars.
    target_err_indices = new_error_indices if new_error_indices else error_indices
    included: set[int] = set()
    for err_pos in target_err_indices[-6:]:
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
            "output_head": _strip_step_timestamps(st["output"])[:240],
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
        "new_tool_errors": new_tool_errors,
        "new_deterministic_errors": new_deterministic_errors,
        "new_transient_errors": new_transient_errors,
        "last_step_index": last_step_index,
        "tool_return_bytes": tool_return_bytes,
        "error_tools": sorted(set(error_tools)),
        "error_slices": slices,
        "error_text_blob": "\n".join(error_blobs),
        "new_error_events": new_error_events,
        "active_skills": sorted(active_skill_steps.keys()),
        "active_skill_steps": active_skill_steps,
    }


def count_recent_consecutive_command_failures(
    transcript_path: Optional[str],
    target_command: str,
    tail_bytes: int = 65536,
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
    pending_calls: List[Dict[str, Any]] = []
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
        st = _extract_step_fields(raw, idx, pending_calls)
        if st["tool"] == "run_command":
            cmd_steps.append(st)

    consecutive = 0
    for st in reversed(cmd_steps):
        is_err = bool(st["is_error"])
        cmd = normalize_command(st["args"])
        if is_err and cmd == norm_target:
            consecutive += 1
        else:
            break
    return consecutive
