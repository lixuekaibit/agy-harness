from __future__ import annotations

import json
import re
import shlex
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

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

_FAILURE_TAXONOMY_RULES: List[Tuple[str, re.Pattern[str]]] = [
    (
        "sandbox_or_permission",
        re.compile(
            r"operation\s+not\s+permitted|permission\s+denied|\[sandbox\]|\bEACCES\b|\bEPERM\b|"
            r"sandbox\s+errors|read-only\s+file\s+system",
            re.IGNORECASE,
        ),
    ),
    (
        "missing_dependency_or_cmd",
        re.compile(
            r"command\s+not\s+found|no\s+module\s+named|cannot\s+find\s+module|"
            r"no\s+such\s+file\s+or\s+directory|executable\s+file\s+not\s+found|"
            r"modulenotfounderror|importerror",
            re.IGNORECASE,
        ),
    ),
    (
        "argument_or_usage",
        re.compile(
            r"unrecognized\s+arguments|unknown\s+(flag|option)|invalid\s+(option|argument)|"
            r"missing\s+required\s+argument|\busage:\s",
            re.IGNORECASE,
        ),
    ),
    (
        "syntax_or_build",
        re.compile(
            r"syntaxerror|indentationerror|build\s+failed|compile\s+error|"
            r"exit\s+65|typeerror|referenceerror|cannot\s+compile|compilation\s+failed",
            re.IGNORECASE,
        ),
    ),
    (
        "test_or_assertion",
        re.compile(
            r"assertionerror|test\s+failed|\bfailures=\d+|\bfailed\s+\(\d+|"
            r"assertion\s+failed|pytest|unittest",
            re.IGNORECASE,
        ),
    ),
]

_SUBCOMMAND_BINARIES = {
    "git",
    "npm",
    "pnpm",
    "yarn",
    "uv",
    "pip",
    "pip3",
    "cargo",
    "go",
    "docker",
    "kubectl",
    "swift",
    "xcodebuild",
    "gh",
    "agy",
    "colab",
}
_INTERPRETER_BINARIES = {"python", "python3", "node", "bash", "sh", "zsh"}
_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=.*$")
_WRITE_TOOLS = {"edit_file", "write_file"}
_LARGE_OUTPUT_BYTES = 20000
_CODE_FILE_EXTENSIONS = {
    ".py", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs",
    ".swift", ".go", ".rs", ".java", ".kt", ".c", ".cc", ".cpp",
    ".h", ".hpp", ".sh", ".bash", ".zsh", ".rb", ".php", ".cs", ".scala", ".sql",
}
_VERIFY_CMD_RE = re.compile(
    r"\b(pytest|unittest|vitest|jest|mocha|rspec|phpunit|ruff|eslint|tsc|mypy|flake8|pylint|pyright|"
    r"wt-verify|xcodebuild|mvn|gradle)\b|"
    r"\b(npm|pnpm|yarn|bun|cargo|go|swift|make|just)\s+(test|check|build|vet|lint|verify)\b|"
    r"plugin\s+validate|--self-test",
    re.IGNORECASE,
)


def classify_error_kind(error_text: str, cmd: str = "") -> str:
    """Classify an error as external transient vs deterministic defect."""
    blob = f"{error_text} {cmd}".strip()
    if any(p.search(blob) for p in TRANSIENT_ERROR_PATTERNS):
        return "transient"
    return "deterministic"


def classify_failure_taxonomy(error_text: str, cmd: str = "", tool: str = "") -> str:
    """Classify an error into an actionable failure taxonomy category."""
    if classify_error_kind(error_text, cmd) == "transient":
        return "transient_network"
    blob = f"{error_text} {cmd}".strip()
    for tag, pat in _FAILURE_TAXONOMY_RULES:
        if pat.search(blob):
            return tag
    if tool and tool != "run_command":
        return f"tool_{tool}_error"
    return "other_deterministic"


def normalize_error_signature(error_text: str) -> str:
    """Reduce an error string to a stable signature for grouping near-duplicate failures."""
    cleaned = _strip_step_timestamps(error_text or "")
    lines = [ln.strip() for ln in cleaned.splitlines() if ln.strip()]
    core = ""
    for ln in reversed(lines):
        low = ln.lower()
        if low.startswith("command exited with code") or low == "command output:" or low == "[sandbox]":
            continue
        core = ln
        break
    if not core and lines:
        core = lines[-1]
    core = re.sub(r"0x[0-9a-fA-F]+", "<hex>", core)
    core = re.sub(r"\bline\s+\d+\b", "line <n>", core, flags=re.IGNORECASE)
    core = re.sub(r"\b\d{4,}\b", "<num>", core)
    return " ".join(core.lower().split())[:100]


def command_family_key(cmd: str) -> str:
    """Derive a safe grouping key so minor flag tweaks do not evade circuit breaking."""
    norm = " ".join((cmd or "").strip().split())
    if not norm:
        return ""
    # Focus on the primary command segment if preceded by a simple cd ... &&
    head = norm
    if "&&" in head:
        parts = [p.strip() for p in head.split("&&") if p.strip()]
        if len(parts) >= 2 and parts[0].startswith("cd "):
            head = parts[1]
        else:
            head = parts[0]
    try:
        tokens = shlex.split(head)
    except ValueError:
        tokens = head.split()
    idx = 0
    while idx < len(tokens) and _ENV_ASSIGN_RE.match(tokens[idx]):
        idx += 1
    if idx >= len(tokens):
        return ""
    exe = Path(tokens[idx]).name.lower()
    rest = tokens[idx + 1 :]

    if exe in _INTERPRETER_BINARIES:
        for i, tok in enumerate(rest):
            if tok == "-m" and i + 1 < len(rest):
                return f"{exe}:-m:{rest[i + 1].lower()}"
            if tok == "-c":
                return f"{exe}:-c"
            if not tok.startswith("-"):
                return f"{exe}:{Path(tok).name.lower()}"
        return exe

    if exe in _SUBCOMMAND_BINARIES:
        for tok in rest:
            if not tok.startswith("-"):
                return f"{exe}:{tok.lower()}"
        return exe

    for tok in rest:
        if not tok.startswith("-"):
            return f"{exe}:{Path(tok).name.lower()}"
    return exe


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
            "failure_taxonomy": {},
            "trajectory": {
                "failure_taxonomy": {},
                "duplicate_reads": 0,
                "blind_retry_streaks": 0,
                "large_tool_outputs": 0,
                "unverified_code_edit": False,
                "flags": [],
            },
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
    failure_taxonomy: Dict[str, int] = {}
    seen_read_keys: set[Tuple[str, str, str]] = set()
    duplicate_reads = 0
    large_tool_outputs = 0
    blind_retry_streaks = 0
    last_fail_family = ""
    fail_family_run = 0
    last_new_code_edit_pos = -1
    last_new_passing_verify_pos = -1

    for pos, step in enumerate(steps):
        if step["index"] > last_step_index:
            last_step_index = step["index"]
        if step["type"] in {"USER_INPUT", "PLANNER_RESPONSE"}:
            turns += 1
        if step["tool"]:
            tool_calls += 1
            out_bytes = len(step["output"].encode("utf-8"))
            tool_return_bytes += out_bytes
            is_new = step["index"] > min_step_index

            if is_new and out_bytes >= _LARGE_OUTPUT_BYTES:
                large_tool_outputs += 1

            if is_new and step["tool"] == "read_file":
                args = step["args"]
                r_path = _unwrap_json_str(args.get("Path") or args.get("path") or "").strip()
                r_start = str(args.get("StartLine", "") or "")
                r_end = str(args.get("EndLine", "") or "")
                if r_path:
                    r_key = (r_path, r_start, r_end)
                    if r_key in seen_read_keys:
                        duplicate_reads += 1
                    else:
                        seen_read_keys.add(r_key)

            if step["tool"] in _WRITE_TOOLS:
                last_fail_family = ""
                fail_family_run = 0
                if is_new and not bool(step["is_error"]):
                    w_args = step["args"]
                    w_path = _unwrap_json_str(w_args.get("Path") or w_args.get("path") or "").strip()
                    if w_path and Path(w_path).suffix.lower() in _CODE_FILE_EXTENSIONS:
                        last_new_code_edit_pos = pos

            is_err = bool(step["is_error"])
            if is_err:
                tool_errors += 1
                error_indices.append(pos)
                error_tools.append(step["tool"])
                cmd_norm = normalize_command(step["args"])
                error_blobs.append(f"{cmd_norm} {step['error']}".strip())
                if is_new:
                    new_tool_errors += 1
                    err_kind = classify_error_kind(step["error"], cmd_norm)
                    tax = classify_failure_taxonomy(step["error"], cmd_norm, step["tool"])
                    failure_taxonomy[tax] = failure_taxonomy.get(tax, 0) + 1
                    if err_kind == "transient":
                        new_transient_errors += 1
                    else:
                        new_deterministic_errors += 1
                    if step["tool"] == "run_command":
                        fam = command_family_key(cmd_norm)
                        if fam and fam == last_fail_family:
                            fail_family_run += 1
                            if fail_family_run == 2:
                                blind_retry_streaks += 1
                        else:
                            last_fail_family = fam
                            fail_family_run = 1
                    new_error_indices.append(pos)
                    new_error_events.append(
                        {
                            "index": step["index"],
                            "tool": step["tool"],
                            "cmd": cmd_norm,
                            "error": step["error"],
                            "error_kind": err_kind,
                            "taxonomy": tax,
                        }
                    )
            elif step["tool"] == "run_command":
                last_fail_family = ""
                fail_family_run = 0
                if is_new:
                    cmd_ok = normalize_command(step["args"])
                    if cmd_ok and _VERIFY_CMD_RE.search(cmd_ok):
                        last_new_passing_verify_pos = pos

    unverified_code_edit = (
        last_new_code_edit_pos >= 0 and last_new_passing_verify_pos < last_new_code_edit_pos
    )
    trajectory_flags: List[str] = []
    if blind_retry_streaks > 0:
        trajectory_flags.append("blind_retries")
    if duplicate_reads >= 2:
        trajectory_flags.append("duplicate_reads")
    if large_tool_outputs >= 2:
        trajectory_flags.append("large_outputs")
    if failure_taxonomy.get("sandbox_or_permission", 0) > 0:
        trajectory_flags.append("sandbox_blocks")
    if unverified_code_edit:
        trajectory_flags.append("unverified_code_edit")

    trajectory = {
        "failure_taxonomy": failure_taxonomy,
        "duplicate_reads": duplicate_reads,
        "blind_retry_streaks": blind_retry_streaks,
        "large_tool_outputs": large_tool_outputs,
        "unverified_code_edit": unverified_code_edit,
        "flags": trajectory_flags,
    }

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
        "failure_taxonomy": failure_taxonomy,
        "trajectory": trajectory,
    }


def analyze_recent_command_failures(
    transcript_path: Optional[str],
    target_command: str,
    tail_bytes: int = 65536,
) -> Dict[str, Any]:
    """O(1) tail reader for PreToolUse circuit breaker with exact + family/error grouping."""
    empty = {
        "exact_failures": 0,
        "family_failures": 0,
        "effective_failures": 0,
        "family_key": command_family_key(target_command),
        "last_error_sig": "",
        "match_mode": "none",
    }
    if not transcript_path or not target_command:
        return empty
    path = Path(transcript_path).expanduser()
    if not path.exists():
        return empty

    norm_target = " ".join(target_command.strip().split())
    target_family = command_family_key(norm_target)
    try:
        size = path.stat().st_size
        with path.open("rb") as fh:
            if size > tail_bytes:
                fh.seek(size - tail_bytes)
                fh.readline()  # discard partial first line
            chunk = fh.read().decode("utf-8", errors="replace")
    except OSError:
        return empty

    relevant_steps: List[Dict[str, Any]] = []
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
        if st["tool"] == "run_command" or st["tool"] in _WRITE_TOOLS:
            relevant_steps.append(st)

    exact = 0
    for st in reversed(relevant_steps):
        if st["tool"] != "run_command":
            continue
        if bool(st["is_error"]) and normalize_command(st["args"]) == norm_target:
            exact += 1
        else:
            break

    family = 0
    last_sig = ""
    require_same_sig = target_family.endswith(":-c")
    if target_family:
        for st in reversed(relevant_steps):
            if st["tool"] in _WRITE_TOOLS:
                # Code edits between command retries represent active debugging, not blind retry.
                break
            if st["tool"] != "run_command":
                continue
            if not bool(st["is_error"]):
                break
            cmd = normalize_command(st["args"])
            if command_family_key(cmd) != target_family:
                break
            sig = normalize_error_signature(st["error"])
            if not last_sig:
                last_sig = sig
            elif require_same_sig and sig != last_sig:
                break
            family += 1

    if exact >= family and exact > 0:
        mode = "exact"
        eff = exact
    elif family > 0:
        mode = "family"
        eff = family
    else:
        mode = "none"
        eff = 0

    return {
        "exact_failures": exact,
        "family_failures": family,
        "effective_failures": eff,
        "family_key": target_family,
        "last_error_sig": last_sig,
        "match_mode": mode,
    }


def count_recent_consecutive_command_failures(
    transcript_path: Optional[str],
    target_command: str,
    tail_bytes: int = 65536,
) -> int:
    """Backward-compatible wrapper returning exact consecutive failure count."""
    return int(analyze_recent_command_failures(transcript_path, target_command, tail_bytes)["exact_failures"])


def update_incremental_budget(
    transcript_path: Optional[str],
    state: Dict[str, Any],
) -> Dict[str, Any]:
    """O(1) incremental byte-offset tracker for per-turn and per-session tool budgets."""
    budget = state.setdefault(
        "budget",
        {
            "file_offset": 0,
            "session_tool_calls": 0,
            "session_return_bytes": 0,
            "session_errors": 0,
            "turn_tool_calls": 0,
            "turn_return_bytes": 0,
            "turn_errors": 0,
            "turn_warn_level": 0,
            "session_warn_level": 0,
            "pending_tools": [],
        },
    )
    if not transcript_path:
        return budget
    path = Path(transcript_path).expanduser()
    if not path.exists():
        return budget

    try:
        size = path.stat().st_size
    except OSError:
        return budget

    offset = int(budget.get("file_offset", 0))
    if offset > size:
        offset = 0
        budget["session_tool_calls"] = 0
        budget["session_return_bytes"] = 0
        budget["session_errors"] = 0
        budget["turn_tool_calls"] = 0
        budget["turn_return_bytes"] = 0
        budget["turn_errors"] = 0
        budget["turn_warn_level"] = 0
        budget["session_warn_level"] = 0
        budget["pending_tools"] = []

    if offset == size:
        return budget

    pending_calls: List[Dict[str, Any]] = [
        {"name": name, "args": {}} for name in list(budget.get("pending_tools", []))
    ]
    try:
        with path.open("rb") as fh:
            fh.seek(offset)
            raw_bytes = fh.read()
            new_offset = fh.tell()
    except OSError:
        return budget

    # Only consume complete newline-terminated lines so partial writes are never misparsed.
    last_nl = raw_bytes.rfind(b"\n")
    if last_nl == -1:
        return budget
    consumed = raw_bytes[: last_nl + 1]
    budget["file_offset"] = offset + len(consumed)

    text = consumed.decode("utf-8", errors="replace")
    for idx, line in enumerate(text.splitlines()):
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(rec, dict):
            continue
        st = _extract_step_fields(rec, idx, pending_calls)
        if st["type"] == "USER_INPUT":
            budget["turn_tool_calls"] = 0
            budget["turn_return_bytes"] = 0
            budget["turn_errors"] = 0
            budget["turn_warn_level"] = 0
        if st["tool"]:
            out_bytes = len(st["output"].encode("utf-8"))
            budget["session_tool_calls"] = int(budget.get("session_tool_calls", 0)) + 1
            budget["session_return_bytes"] = int(budget.get("session_return_bytes", 0)) + out_bytes
            budget["turn_tool_calls"] = int(budget.get("turn_tool_calls", 0)) + 1
            budget["turn_return_bytes"] = int(budget.get("turn_return_bytes", 0)) + out_bytes
            if st["is_error"]:
                budget["session_errors"] = int(budget.get("session_errors", 0)) + 1
                budget["turn_errors"] = int(budget.get("turn_errors", 0)) + 1

    budget["pending_tools"] = [str(c.get("name", "")) for c in pending_calls[-8:]]
    return budget
