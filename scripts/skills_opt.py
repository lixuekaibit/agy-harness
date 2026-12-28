from __future__ import annotations

import datetime as dt
import difflib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Set

from scripts.config import load_config
from scripts.paths import (
    plugin_root,
    skill_snapshots_dir,
    skill_stats_path,
    skills_dir,
)
from scripts.security import scan_raw_text, scan_skill_script

_VALID_SKILL_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")


def _now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _today_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d")


def _atomic_write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def list_plugin_skill_names() -> Set[str]:
    root = skills_dir()
    if not root.exists():
        return set()
    names: Set[str] = set()
    for entry in root.iterdir():
        if entry.is_dir() and (entry / "SKILL.md").is_file():
            names.add(entry.name.lower())
    return names


def load_skill_stats() -> Dict[str, Any]:
    path = skill_stats_path()
    if not path.exists():
        return {"schema_version": 1, "skills": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("skills"), dict):
            return data
    except (OSError, json.JSONDecodeError):
        pass
    return {"schema_version": 1, "skills": {}}


def save_skill_stats(data: Dict[str, Any]) -> None:
    _atomic_write_json(skill_stats_path(), data)


def record_skill_run(
    active_skill_steps: Dict[str, int],
    new_error_events: List[Dict[str, Any]],
    had_new_correction: bool,
    turns: int,
    tool_return_bytes: int,
    already_counted: Optional[Set[str]] = None,
) -> List[str]:
    """Update per-skill telemetry in O(1) ms during Stop hook.

    Returns the list of newly counted skill names so callers can persist them
    per conversation and avoid double-counting multi-turn sessions.
    """
    if not active_skill_steps:
        return []

    counted = set(already_counted or set())
    stats_doc = load_skill_stats()
    skills_map: Dict[str, Any] = stats_doc.setdefault("skills", {})
    newly_counted: List[str] = []
    today = _today_iso()

    for skill_name, first_step in active_skill_steps.items():
        rec = skills_map.setdefault(
            skill_name,
            {
                "invocations": 0,
                "clean_runs": 0,
                "deterministic_error_runs": 0,
                "transient_error_runs": 0,
                "correction_runs": 0,
                "consecutive_anomalies": 0,
                "total_turns": 0,
                "total_return_bytes": 0,
                "last_used": today,
                "recent_errors": [],
            },
        )
        post_errors = [ev for ev in new_error_events if int(ev.get("index", 0)) >= int(first_step)]
        det_errors = [ev for ev in post_errors if ev.get("error_kind", "deterministic") != "transient"]
        trans_errors = [ev for ev in post_errors if ev.get("error_kind") == "transient"]

        is_first_in_conv = skill_name not in counted
        if is_first_in_conv:
            rec["invocations"] = int(rec.get("invocations", 0)) + 1
            rec["total_turns"] = int(rec.get("total_turns", 0)) + max(0, int(turns))
            rec["total_return_bytes"] = int(rec.get("total_return_bytes", 0)) + max(0, int(tool_return_bytes))
            newly_counted.append(skill_name)

        rec["last_used"] = today

        if det_errors or had_new_correction:
            if det_errors:
                rec["deterministic_error_runs"] = int(rec.get("deterministic_error_runs", 0)) + 1
                recent: List[str] = list(rec.get("recent_errors", []))
                for ev in det_errors[-3:]:
                    summary = f"{ev.get('tool', '')}: {ev.get('error', '')}".strip()[:160]
                    if summary:
                        recent.append(summary)
                rec["recent_errors"] = recent[-5:]
            if had_new_correction:
                rec["correction_runs"] = int(rec.get("correction_runs", 0)) + 1
            rec["consecutive_anomalies"] = int(rec.get("consecutive_anomalies", 0)) + 1
        elif trans_errors:
            # External transient errors (503, 429, timeout) are tracked separately
            # and do NOT increment consecutive_anomalies.
            rec["transient_error_runs"] = int(rec.get("transient_error_runs", 0)) + 1
        elif is_first_in_conv:
            rec["clean_runs"] = int(rec.get("clean_runs", 0)) + 1
            rec["consecutive_anomalies"] = 0

    save_skill_stats(stats_doc)
    return newly_counted


def parse_skill_frontmatter(md_text: str) -> Dict[str, Any]:
    lines = md_text.splitlines()
    total_lines = len(lines)
    if not lines or lines[0].strip() != "---":
        return {
            "valid": False,
            "name": "",
            "description": "",
            "description_chars": 0,
            "body_lines": total_lines,
            "total_lines": total_lines,
            "error": "Missing YAML frontmatter opening delimiter '---'.",
        }

    end_idx = -1
    for i in range(1, len(lines)):
        if lines[i].strip() == "---":
            end_idx = i
            break
    if end_idx == -1:
        return {
            "valid": False,
            "name": "",
            "description": "",
            "description_chars": 0,
            "body_lines": total_lines,
            "total_lines": total_lines,
            "error": "Missing YAML frontmatter closing delimiter '---'.",
        }

    fm_lines = lines[1:end_idx]
    body_lines = len(lines) - (end_idx + 1)

    fields: Dict[str, str] = {}
    i = 0
    while i < len(fm_lines):
        raw = fm_lines[i]
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            i += 1
            continue
        m = re.match(r"^([A-Za-z0-9_-]+)\s*:\s*(.*)$", raw)
        if not m:
            i += 1
            continue
        key = m.group(1).strip()
        val = m.group(2).strip()
        if val in {">", ">-", "|", "|-"}:
            block: List[str] = []
            i += 1
            while i < len(fm_lines):
                nxt = fm_lines[i]
                if nxt.startswith(" ") or nxt.startswith("\t") or not nxt.strip():
                    block.append(nxt.strip())
                    i += 1
                else:
                    break
            joiner = " " if val.startswith(">") else "\n"
            fields[key] = joiner.join(b for b in block if b).strip()
        else:
            if len(val) >= 2 and ((val[0] == '"' and val[-1] == '"') or (val[0] == "'" and val[-1] == "'")):
                val = val[1:-1]
            fields[key] = val
            i += 1

    name = fields.get("name", "").strip()
    desc = fields.get("description", "").strip()
    valid = bool(name and desc and _VALID_SKILL_NAME_RE.match(name))
    err = ""
    if not name:
        err = "Frontmatter missing required field 'name'."
    elif not _VALID_SKILL_NAME_RE.match(name):
        err = f"Invalid skill name in frontmatter: {name!r}."
    elif not desc:
        err = "Frontmatter missing required field 'description'."

    return {
        "valid": valid,
        "name": name,
        "description": desc,
        "description_chars": len(desc),
        "body_lines": body_lines,
        "total_lines": total_lines,
        "error": err,
    }


def run_skill_script_self_tests(skill_path: Path, timeout: int = 15) -> List[Dict[str, Any]]:
    scripts_path = skill_path / "scripts"
    if not scripts_path.exists():
        return []
    results: List[Dict[str, Any]] = []
    for py_file in sorted(scripts_path.glob("*.py")):
        try:
            text = py_file.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if "--self-test" not in text:
            continue
        try:
            proc = subprocess.run(
                [sys.executable, str(py_file), "--self-test"],
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
            results.append(
                {
                    "script": py_file.name,
                    "passed": proc.returncode == 0,
                    "returncode": proc.returncode,
                    "stderr": (proc.stderr or proc.stdout)[-300:].strip(),
                }
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            results.append(
                {
                    "script": py_file.name,
                    "passed": False,
                    "returncode": -1,
                    "stderr": str(exc),
                }
            )
    return results


def inspect_plugin_skills(run_self_tests: bool = False) -> Dict[str, Any]:
    cfg = load_config()["skills"]
    desc_adv = int(cfg["description_advisory_chars"])
    body_adv = int(cfg["body_advisory_lines"])
    total_idx_adv = int(cfg["total_index_advisory_chars"])
    min_samples = int(cfg["min_samples_for_rate"])
    rate_adv = float(cfg["error_rate_advisory"])
    consec_adv = int(cfg["consecutive_anomalies_advisory"])

    stats_map = load_skill_stats().get("skills", {})
    root = skills_dir()
    items: List[Dict[str, Any]] = []
    total_index_chars = 0
    optimization_candidates: List[str] = []
    broken_skill_scripts: List[str] = []

    if root.exists():
        for entry in sorted(root.iterdir()):
            md_path = entry / "SKILL.md"
            if not entry.is_dir() or not md_path.is_file():
                continue
            md_text = md_path.read_text(encoding="utf-8", errors="replace")
            fm = parse_skill_frontmatter(md_text)
            skill_name = entry.name
            st = stats_map.get(skill_name.lower(), {})

            inv = int(st.get("invocations", 0))
            det_err = int(st.get("deterministic_error_runs", 0))
            trans_err = int(st.get("transient_error_runs", 0))
            corr = int(st.get("correction_runs", 0))
            consec = int(st.get("consecutive_anomalies", 0))
            det_rate = round((det_err + corr) / inv, 3) if inv > 0 else 0.0

            advisories: List[str] = []
            if not fm["valid"]:
                advisories.append(f"invalid_frontmatter: {fm['error']}")
            if fm["description_chars"] > desc_adv:
                advisories.append(
                    f"description_advisory: {fm['description_chars']} chars > {desc_adv} (consider moving implementation details to body; never auto-truncated)"
                )
            if fm["body_lines"] > body_adv:
                advisories.append(
                    f"body_advisory: {fm['body_lines']} lines > {body_adv} (consider moving examples/tables to references/ or scripts/)"
                )

            script_tests = run_skill_script_self_tests(entry) if run_self_tests else []
            failed_scripts = [t["script"] for t in script_tests if not t["passed"]]
            for fs in failed_scripts:
                broken_skill_scripts.append(f"{skill_name}/{fs}")

            needs_opt = (
                consec >= consec_adv
                or (inv >= min_samples and det_rate > rate_adv)
                or bool(failed_scripts)
                or not fm["valid"]
            )
            if needs_opt:
                optimization_candidates.append(skill_name)

            total_index_chars += len(skill_name) + fm["description_chars"]
            items.append(
                {
                    "name": skill_name,
                    "path": str(md_path),
                    "valid_frontmatter": fm["valid"],
                    "description_chars": fm["description_chars"],
                    "body_lines": fm["body_lines"],
                    "invocations": inv,
                    "clean_runs": int(st.get("clean_runs", 0)),
                    "deterministic_error_runs": det_err,
                    "transient_error_runs": trans_err,
                    "correction_runs": corr,
                    "consecutive_anomalies": consec,
                    "deterministic_error_rate": det_rate,
                    "last_used": str(st.get("last_used", "")),
                    "recent_errors": list(st.get("recent_errors", [])),
                    "advisories": advisories,
                    "script_self_tests": script_tests,
                    "needs_optimization": needs_opt,
                }
            )

    index_advisory = ""
    if total_index_chars > total_idx_adv:
        index_advisory = (
            f"Total skill index chars ({total_index_chars}) exceeds advisory budget ({total_idx_adv})."
        )

    return {
        "skill_count": len(items),
        "total_index_chars": total_index_chars,
        "index_budget_advisory": index_advisory,
        "optimization_candidates": optimization_candidates,
        "broken_skill_scripts": broken_skill_scripts,
        "skills": items,
    }


def _safe_skill_rel_path(skill_dir: Path, rel_path: str) -> Path:
    rel = Path(rel_path)
    if rel.is_absolute() or ".." in rel.parts:
        raise ValueError(f"Unsafe relative path in PATCH_SKILL: {rel_path!r}")
    resolved = (skill_dir / rel).resolve()
    skill_resolved = skill_dir.resolve()
    if skill_resolved not in resolved.parents and resolved != skill_resolved:
        raise ValueError(f"Path escapes skill directory: {rel_path!r}")
    return resolved


def _truncate_preview(text: str, max_lines: int, max_chars: int) -> str:
    lines = text.splitlines()
    truncated = False
    if len(lines) > max_lines:
        lines = lines[:max_lines]
        truncated = True
    out = "\n".join(lines)
    if len(out) > max_chars:
        out = out[:max_chars]
        truncated = True
    if truncated:
        out += "\n... [preview truncated; full diff stored in proposal JSON]"
    return out


def _tokenize_trigger_text(text: str) -> Set[str]:
    lower = (text or "").lower()
    ascii_toks = set(re.findall(r"[a-z0-9_./-]{2,}", lower))
    cjk_chunks = re.findall(r"[\u4e00-\u9fff]{2,}", lower)
    toks: Set[str] = set(ascii_toks)
    for chunk in cjk_chunks:
        toks.add(chunk)
        for i in range(len(chunk) - 1):
            toks.add(chunk[i : i + 2])
    return toks


def validate_trigger_eval(
    skill_name: str,
    description: str,
    trigger_eval: Any,
    *,
    description_changed: bool,
    cfg: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Deterministic zero-token structural gate + lexical advisory for skill trigger_eval."""
    cfg = cfg or load_config()
    sk_cfg = cfg["skills"]
    require_on_change = bool(sk_cfg.get("require_trigger_eval_on_desc_change", True))
    min_pos = int(sk_cfg.get("trigger_eval_min_positive", 3))
    min_neg = int(sk_cfg.get("trigger_eval_min_negative", 3))

    if trigger_eval is None:
        if description_changed and require_on_change:
            return {
                "checked": True,
                "passed": False,
                "hard_failures": [
                    f"SKILL.md description changed without trigger_eval (need >= {min_pos} positive and >= {min_neg} negative examples)."
                ],
                "advisories": [],
                "positive_count": 0,
                "negative_count": 0,
            }
        return {
            "checked": False,
            "passed": True,
            "hard_failures": [],
            "advisories": [],
            "positive_count": 0,
            "negative_count": 0,
        }

    hard_failures: List[str] = []
    advisories: List[str] = []
    if not isinstance(trigger_eval, dict):
        return {
            "checked": True,
            "passed": False,
            "hard_failures": ["trigger_eval must be a dict with 'positive' and 'negative' string lists."],
            "advisories": [],
            "positive_count": 0,
            "negative_count": 0,
        }

    raw_pos = trigger_eval.get("positive")
    raw_neg = trigger_eval.get("negative")
    pos = [str(x).strip() for x in raw_pos if isinstance(x, str) and str(x).strip()] if isinstance(raw_pos, list) else []
    neg = [str(x).strip() for x in raw_neg if isinstance(x, str) and str(x).strip()] if isinstance(raw_neg, list) else []

    pos_norm = {p.lower() for p in pos}
    neg_norm = {n.lower() for n in neg}

    if len(pos_norm) < min_pos:
        hard_failures.append(f"trigger_eval requires at least {min_pos} unique non-empty positive examples (got {len(pos_norm)}).")
    if len(neg_norm) < min_neg:
        hard_failures.append(f"trigger_eval requires at least {min_neg} unique non-empty negative examples (got {len(neg_norm)}).")

    overlap = pos_norm & neg_norm
    if overlap:
        hard_failures.append(f"trigger_eval positive and negative examples overlap: {sorted(overlap)[:3]}.")

    desc_tokens = _tokenize_trigger_text(f"{skill_name} {description}")
    pos_hits = sum(1 for p in pos if _tokenize_trigger_text(p) & desc_tokens)
    neg_collisions = sum(1 for n in neg if len(_tokenize_trigger_text(n) & desc_tokens) >= 3)

    if pos and pos_hits == 0:
        advisories.append(
            "trigger_eval_advisory: none of the positive examples share lexical tokens with skill name/description (verify phrasing)."
        )
    if neg and neg_collisions > 0:
        advisories.append(
            f"trigger_eval_advisory: {neg_collisions} negative example(s) strongly overlap description tokens (check trigger boundary)."
        )

    return {
        "checked": True,
        "passed": len(hard_failures) == 0,
        "hard_failures": hard_failures,
        "advisories": advisories,
        "positive_count": len(pos_norm),
        "negative_count": len(neg_norm),
        "positive_lexical_hits": pos_hits,
        "negative_lexical_collisions": neg_collisions,
    }


def validate_skill_patch(
    skill_name: str,
    file_updates: Dict[str, str],
    cfg: Optional[Dict[str, Any]] = None,
    trigger_eval: Any = None,
) -> Dict[str, Any]:
    cfg = cfg or load_config()
    sk_cfg = cfg["skills"]
    if not _VALID_SKILL_NAME_RE.match(skill_name):
        raise ValueError(f"Invalid skill_name: {skill_name!r}")
    if not file_updates:
        raise ValueError("PATCH_SKILL requires non-empty file_updates.")

    skill_dir = skills_dir() / skill_name
    if not skill_dir.exists() or not (skill_dir / "SKILL.md").is_file():
        raise ValueError(f"Target skill not found: {skill_name!r} under {skills_dir()}")

    text_scans: Dict[str, Dict[str, Any]] = {}
    script_scans: Dict[str, Dict[str, Any]] = {}
    advisories: List[str] = []
    diffs: Dict[str, str] = {}
    hard_failures: List[str] = []
    trigger_eval_result: Dict[str, Any] = {"checked": False, "passed": True, "hard_failures": [], "advisories": []}

    for rel_path, new_content in file_updates.items():
        if not isinstance(new_content, str):
            raise ValueError(f"Content for {rel_path!r} must be a string.")
        target = _safe_skill_rel_path(skill_dir, rel_path)
        old_content = target.read_text(encoding="utf-8", errors="replace") if target.exists() else ""

        diff_lines = list(
            difflib.unified_diff(
                old_content.splitlines(keepends=True),
                new_content.splitlines(keepends=True),
                fromfile=f"a/{skill_name}/{rel_path}",
                tofile=f"b/{skill_name}/{rel_path}",
            )
        )
        diffs[rel_path] = "".join(diff_lines)

        if rel_path.endswith(".py"):
            scan = scan_skill_script(new_content)
            script_scans[rel_path] = scan
            if not scan["passed"]:
                hard_failures.append(f"AST security scan failed for {rel_path}")
        else:
            scan = scan_raw_text(new_content)
            text_scans[rel_path] = scan
            if not scan["passed"]:
                hard_failures.append(f"Text security scan failed for {rel_path}")

        if rel_path == "SKILL.md":
            old_fm = parse_skill_frontmatter(old_content)
            fm = parse_skill_frontmatter(new_content)
            if not fm["valid"]:
                hard_failures.append(f"Invalid SKILL.md frontmatter: {fm['error']}")
            else:
                if fm["description_chars"] > int(sk_cfg["description_advisory_chars"]):
                    advisories.append(
                        f"description_advisory: {fm['description_chars']} chars > {sk_cfg['description_advisory_chars']}"
                    )
                if fm["body_lines"] > int(sk_cfg["body_advisory_lines"]):
                    advisories.append(
                        f"body_advisory: {fm['body_lines']} lines > {sk_cfg['body_advisory_lines']}"
                    )
                desc_changed = fm["description"].strip() != old_fm.get("description", "").strip()
                trigger_eval_result = validate_trigger_eval(
                    fm["name"] or skill_name,
                    fm["description"],
                    trigger_eval,
                    description_changed=desc_changed,
                    cfg=cfg,
                )
                hard_failures.extend(trigger_eval_result["hard_failures"])
                advisories.extend(trigger_eval_result["advisories"])

    # Temp-copy rehearsal: run --self-test on skill scripts and agy plugin validate --strict
    self_tests: List[Dict[str, Any]] = []
    plugin_validation: Dict[str, Any] = {"ran": False, "passed": True, "output": ""}

    with tempfile.TemporaryDirectory(prefix="agy_skill_rehearsal_") as td:
        tmp_root = Path(td) / "plugin"
        tmp_root.mkdir(parents=True)
        for meta_name in ("plugin.json", "hooks.json"):
            src_meta = plugin_root() / meta_name
            if src_meta.is_file():
                shutil.copy2(src_meta, tmp_root / meta_name)
        src_hooks = plugin_root() / "hooks"
        if src_hooks.is_dir():
            shutil.copytree(src_hooks, tmp_root / "hooks", ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        shutil.copytree(
            skills_dir(),
            tmp_root / "skills",
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
        )
        tmp_skill_dir = tmp_root / "skills" / skill_name
        for rel_path, new_content in file_updates.items():
            dst = _safe_skill_rel_path(tmp_skill_dir, rel_path)
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_text(new_content, encoding="utf-8")

        if not hard_failures:
            self_tests = run_skill_script_self_tests(tmp_skill_dir)
            for st in self_tests:
                if not st["passed"]:
                    hard_failures.append(f"Script --self-test failed for {st['script']}: {st['stderr']}")

            agy_bin = shutil.which("agy")
            if agy_bin and (tmp_root / "plugin.json").is_file():
                try:
                    proc = subprocess.run(
                        [agy_bin, "plugin", "validate", "--strict", str(tmp_root)],
                        capture_output=True,
                        text=True,
                        timeout=15,
                        check=False,
                    )
                    out_txt = ((proc.stdout or "") + (proc.stderr or "")).strip()
                    plugin_validation = {
                        "ran": True,
                        "passed": proc.returncode == 0,
                        "output": out_txt[-400:],
                    }
                    if proc.returncode != 0:
                        hard_failures.append(f"agy plugin validate --strict failed: {out_txt[-200:]}")
                except (OSError, subprocess.TimeoutExpired) as exc:
                    plugin_validation = {"ran": True, "passed": False, "output": str(exc)}
                    hard_failures.append(f"agy plugin validate errored: {exc}")

    combined_diff = "\n".join(diffs[k] for k in sorted(diffs.keys()))
    preview = _truncate_preview(
        combined_diff,
        max_lines=int(sk_cfg["preview_max_lines"]),
        max_chars=int(sk_cfg["preview_max_chars"]),
    )

    has_medium = any(s.get("risk_level") == "medium" for s in script_scans.values())
    passed = len(hard_failures) == 0
    risk_level = "high" if not passed else ("medium" if has_medium else "low")

    return {
        "passed": passed,
        "risk_level": risk_level,
        "hard_failures": hard_failures,
        "advisories": advisories,
        "text_scans": text_scans,
        "script_scans": script_scans,
        "self_tests": self_tests,
        "plugin_validation": plugin_validation,
        "trigger_eval": trigger_eval_result,
        "diffs": diffs,
        "preview": preview,
    }


def snapshot_skill_dir(skill_name: str, reason: str = "patch") -> str:
    skill_dir = skills_dir() / skill_name
    if not skill_dir.exists():
        raise ValueError(f"Cannot snapshot missing skill: {skill_name!r}")
    ts = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%S%f")
    safe_reason = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in reason)[:24]
    snap_id = f"{ts}_{skill_name}_{safe_reason}"
    dest = skill_snapshots_dir() / snap_id
    shutil.copytree(skill_dir, dest / "content", ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    _atomic_write_json(
        dest / "meta.json",
        {
            "snapshot_id": snap_id,
            "skill_name": skill_name,
            "created_at": _now_iso(),
            "reason": reason,
        },
    )
    snaps = sorted(p for p in skill_snapshots_dir().iterdir() if p.is_dir())
    if len(snaps) > 30:
        for old in snaps[: len(snaps) - 30]:
            shutil.rmtree(old, ignore_errors=True)
    return snap_id


def apply_skill_patch(skill_name: str, file_updates: Dict[str, str], reason: str = "patch") -> Dict[str, Any]:
    skill_dir = skills_dir() / skill_name
    if not skill_dir.exists():
        raise ValueError(f"Skill not found: {skill_name!r}")
    snap_id = snapshot_skill_dir(skill_name, reason=reason)
    written: List[str] = []
    for rel_path, new_content in file_updates.items():
        dst = _safe_skill_rel_path(skill_dir, rel_path)
        dst.parent.mkdir(parents=True, exist_ok=True)
        tmp = dst.with_suffix(dst.suffix + f".{os.getpid()}.tmp")
        tmp.write_text(new_content, encoding="utf-8")
        tmp.replace(dst)
        written.append(rel_path)
    return {
        "op": "PATCH_SKILL",
        "skill_name": skill_name,
        "updated_files": sorted(written),
        "skill_snapshot_id": snap_id,
    }


def rollback_skill_snapshot(snapshot_id: Optional[str] = None) -> Dict[str, Any]:
    snaps = sorted((p for p in skill_snapshots_dir().iterdir() if p.is_dir()), reverse=True)
    if not snaps:
        raise ValueError("No skill snapshots available to rollback.")
    target: Optional[Path] = None
    if snapshot_id:
        cand = skill_snapshots_dir() / snapshot_id
        if cand.is_dir():
            target = cand
        else:
            raise ValueError(f"Skill snapshot not found: {snapshot_id}")
    else:
        target = snaps[0]

    meta = json.loads((target / "meta.json").read_text(encoding="utf-8"))
    skill_name = str(meta["skill_name"])
    dest = skills_dir() / skill_name
    content_dir = target / "content"
    if not content_dir.is_dir():
        raise ValueError(f"Corrupt skill snapshot missing content dir: {target}")

    tmp_restore = skills_dir() / f".restore_{skill_name}_{os.getpid()}"
    if tmp_restore.exists():
        shutil.rmtree(tmp_restore)
    shutil.copytree(content_dir, tmp_restore)
    backup_old = skills_dir() / f".old_{skill_name}_{os.getpid()}"
    if backup_old.exists():
        shutil.rmtree(backup_old)
    if dest.exists():
        dest.rename(backup_old)
    try:
        tmp_restore.rename(dest)
    except Exception:
        if backup_old.exists() and not dest.exists():
            backup_old.rename(dest)
        raise
    finally:
        if backup_old.exists():
            shutil.rmtree(backup_old, ignore_errors=True)

    return {
        "restored_skill_snapshot": target.name,
        "skill_name": skill_name,
    }
