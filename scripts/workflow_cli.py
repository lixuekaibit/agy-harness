#!/usr/bin/env python3
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.config import load_config
from scripts.paths import (
    workflow_dir,
    workflow_state_path,
    worktree_backups_dir,
    worktree_registry_path,
)

VALID_STAGES: Tuple[str, ...] = ("IDLE", "SPEC", "PLAN", "EXEC", "REVIEW", "VERIFY", "DONE")
_SLUG_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,48}$")

STAGE_GATES: Dict[str, str] = {
    "SPEC": "对齐需求并写入workflow/spec.md，等确认后进PLAN",
    "PLAN": "拆工作包写入workflow/plan.md，确认后执行wt-create",
    "EXEC": "仅改wt内文件，测试先行，完成后跑wt-verify",
    "REVIEW": "跑wt-diff做单次双阶段审查，通过后进VERIFY",
    "VERIFY": "在wt内跑全量wt-verify并确认通过后执行wt-finish",
}


def now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso(ts: str) -> Optional[dt.datetime]:
    if not ts:
        return None
    try:
        return dt.datetime.strptime(ts[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=dt.timezone.utc)
    except ValueError:
        return None


def _atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def _read_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return raw
    except (OSError, json.JSONDecodeError):
        return default


def compact_text(text: str, max_lines: int, max_chars: int) -> str:
    lines = (text or "").splitlines()
    truncated = False
    if len(lines) > max_lines:
        lines = lines[-max_lines:]
        truncated = True
    out = "\n".join(lines)
    if len(out) > max_chars:
        out = out[-max_chars:]
        truncated = True
    if truncated:
        out = "... [compact output truncated]\n" + out
    return out.strip()


def _run_git(
    args: Sequence[str],
    cwd: Path,
    timeout: float = 10.0,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def resolve_git_context(cwd: Optional[str], timeout: float = 5.0) -> Dict[str, Any]:
    target = Path(cwd or os.getcwd()).expanduser().resolve()
    if target.is_file():
        target = target.parent
    if not target.exists():
        return {"is_git": False, "error": f"Path does not exist: {target}"}

    top = _run_git(["rev-parse", "--show-toplevel"], target, timeout=timeout)
    if top.returncode != 0:
        return {"is_git": False, "error": (top.stderr or "Not a git repository").strip()}
    toplevel = Path(top.stdout.strip()).resolve()

    common = _run_git(["rev-parse", "--git-common-dir"], target, timeout=timeout)
    if common.returncode != 0:
        return {"is_git": False, "error": (common.stderr or "Failed to resolve git common dir").strip()}
    raw_common = Path(common.stdout.strip())
    common_git_dir = raw_common.resolve() if raw_common.is_absolute() else (target / raw_common).resolve()

    if common_git_dir.name == ".git":
        main_repo_root = common_git_dir.parent.resolve()
    else:
        main_repo_root = toplevel

    head_branch = _run_git(["rev-parse", "--abbrev-ref", "HEAD"], main_repo_root, timeout=timeout)
    default_branch = head_branch.stdout.strip() if head_branch.returncode == 0 else "HEAD"
    if default_branch == "HEAD":
        default_branch = "HEAD"

    return {
        "is_git": True,
        "toplevel": str(toplevel),
        "main_repo_root": str(main_repo_root),
        "common_git_dir": str(common_git_dir),
        "is_worktree": toplevel != main_repo_root,
        "main_branch": default_branch,
    }


def ensure_worktree_excluded(
    main_repo_root: Path,
    common_git_dir: Path,
    dir_name: str = ".worktrees",
    timeout: float = 5.0,
) -> bool:
    """Ensure .worktrees/ is ignored via .git/info/exclude without touching tracked .gitignore."""
    chk = _run_git(["check-ignore", "-q", dir_name], main_repo_root, timeout=timeout)
    if chk.returncode == 0:
        return False

    exclude_file = common_git_dir / "info" / "exclude"
    exclude_file.parent.mkdir(parents=True, exist_ok=True)
    existing = exclude_file.read_text(encoding="utf-8", errors="replace") if exclude_file.exists() else ""
    rule = f"{dir_name.strip('/')}/"
    lines = [line.strip() for line in existing.splitlines()]
    if rule not in lines and dir_name.strip("/") not in lines:
        prefix = "" if (not existing or existing.endswith("\n")) else "\n"
        with exclude_file.open("a", encoding="utf-8") as fh:
            fh.write(f"{prefix}{rule}\n")
        return True
    return False


def _git_status_porcelain(repo_path: Path, timeout: float = 5.0) -> str:
    res = _run_git(["status", "--porcelain"], repo_path, timeout=timeout)
    return res.stdout if res.returncode == 0 else ""


def compute_worktree_fingerprint(wt_path: Path, timeout: float = 5.0) -> Dict[str, Any]:
    head_res = _run_git(["rev-parse", "HEAD"], wt_path, timeout=timeout)
    head_sha = head_res.stdout.strip() if head_res.returncode == 0 else ""
    status = _git_status_porcelain(wt_path, timeout=timeout)
    diff_res = _run_git(["diff", "HEAD"], wt_path, timeout=timeout)
    diff_txt = diff_res.stdout if diff_res.returncode == 0 else ""

    hasher = hashlib.sha256()
    hasher.update(head_sha.encode("utf-8"))
    hasher.update(b"\x00")
    hasher.update(status.encode("utf-8"))
    hasher.update(b"\x00")
    hasher.update(diff_txt.encode("utf-8"))

    # Include untracked file contents so post-verify edits to new files invalidate verification.
    for line in status.splitlines():
        if line.startswith("?? "):
            rel = line[3:].strip().strip('"')
            fpath = wt_path / rel
            hasher.update(b"\x00UNTRACKED:")
            hasher.update(rel.encode("utf-8"))
            if fpath.is_file():
                try:
                    data = fpath.read_bytes()[:65536]
                    hasher.update(str(fpath.stat().st_size).encode("utf-8"))
                    hasher.update(data)
                except OSError:
                    pass

    return {
        "head_sha": head_sha,
        "dirty": bool(status.strip()),
        "tree_hash": hasher.hexdigest()[:24],
    }


def _load_registry() -> Dict[str, Any]:
    data = _read_json(worktree_registry_path(), {"schema_version": 1, "entries": {}})
    if not isinstance(data, dict) or not isinstance(data.get("entries"), dict):
        return {"schema_version": 1, "entries": {}}
    return data


def _save_registry(reg: Dict[str, Any]) -> None:
    _atomic_write_json(worktree_registry_path(), reg)


def _registry_key(main_repo_root: Path, slug: str) -> str:
    return f"{main_repo_root.resolve()}::{slug}"


def load_workflow_state(conv_id: str, artifact_dir: Optional[str] = None) -> Dict[str, Any]:
    path = workflow_state_path(conv_id, artifact_dir)
    raw = _read_json(path, {})
    if not isinstance(raw, dict):
        return {}
    return raw


def save_workflow_state(conv_id: str, state: Dict[str, Any], artifact_dir: Optional[str] = None) -> Path:
    path = workflow_state_path(conv_id, artifact_dir)
    state["updated_at"] = now_iso()
    _atomic_write_json(path, state)
    return path


def set_workflow_stage(
    *,
    conv_id: str,
    stage: str,
    artifact_dir: Optional[str] = None,
    tier: Optional[int] = None,
    task: Optional[str] = None,
    summary: Optional[str] = None,
) -> Dict[str, Any]:
    stage_u = stage.strip().upper()
    if stage_u not in VALID_STAGES:
        raise ValueError(f"Invalid stage {stage!r}; expected one of {VALID_STAGES}")
    state = load_workflow_state(conv_id, artifact_dir)
    state.setdefault("conversation_id", conv_id)
    state["stage"] = stage_u
    if tier is not None:
        state["tier"] = int(tier)
    if task:
        state["task"] = task
    if summary is not None:
        state["summary"] = summary[:160]
    save_workflow_state(conv_id, state, artifact_dir)

    wt_slug = state.get("active_worktree_slug")
    main_root = state.get("main_repo_root")
    if wt_slug and main_root:
        reg = _load_registry()
        key = _registry_key(Path(main_root), str(wt_slug))
        if key in reg["entries"]:
            reg["entries"][key]["stage"] = stage_u
            reg["entries"][key]["last_heartbeat_at"] = now_iso()
            _save_registry(reg)
    return state


def touch_workflow_heartbeat(conv_id: str, artifact_dir: Optional[str] = None) -> Dict[str, Any]:
    """Lightweight Stop-hook heartbeat update (pure JSON, zero git calls)."""
    path = workflow_state_path(conv_id, artifact_dir)
    if not path.exists():
        return {"active": False}
    state = load_workflow_state(conv_id, artifact_dir)
    stage = str(state.get("stage", "IDLE")).upper()
    if stage in {"IDLE", "DONE"}:
        return {"active": False, "stage": stage}

    ts = now_iso()
    state["last_heartbeat_at"] = ts
    save_workflow_state(conv_id, state, artifact_dir)

    wt_slug = state.get("active_worktree_slug")
    main_root = state.get("main_repo_root")
    if wt_slug and main_root:
        reg = _load_registry()
        key = _registry_key(Path(main_root), str(wt_slug))
        if key in reg["entries"]:
            reg["entries"][key]["last_heartbeat_at"] = ts
            _save_registry(reg)
    return {
        "active": True,
        "stage": stage,
        "worktree_path": state.get("worktree_path", ""),
        "branch": state.get("branch", ""),
    }


def format_workflow_anchor(
    conv_id: str,
    artifact_dir: Optional[str] = None,
    cfg: Optional[Dict[str, Any]] = None,
) -> Dict[str, str]:
    """Pure JSON read (ZERO git calls) returning <=300B stage anchor when workflow is active."""
    path = workflow_state_path(conv_id, artifact_dir)
    if not path.exists():
        return {"text": "", "user_markdown": ""}
    state = load_workflow_state(conv_id, artifact_dir)
    stage = str(state.get("stage", "IDLE")).upper()
    if stage in {"IDLE", "DONE"} or stage not in VALID_STAGES:
        return {"text": "", "user_markdown": ""}

    cfg = cfg or load_config()
    max_bytes = int(cfg["workflow"]["anchor_max_bytes"])
    wt_path = str(state.get("worktree_path", "") or "")
    branch = str(state.get("branch", "") or "")
    gate = STAGE_GATES.get(stage, "")

    parts = [f"[harness-dev] stage={stage}"]
    if wt_path:
        parts.append(f"wt={wt_path}")
    if branch:
        parts.append(f"branch={branch}")
    if gate:
        parts.append(f"gate={gate}")
    text = " | ".join(parts)

    # Strictly enforce anchor_max_bytes while preserving worktree path when present.
    encoded = text.encode("utf-8")
    if len(encoded) > max_bytes:
        compact_parts = [f"[harness-dev] stage={stage}"]
        if wt_path:
            compact_parts.append(f"wt={wt_path}")
        if branch:
            compact_parts.append(f"branch={branch}")
        text = " | ".join(compact_parts)
        while len(text.encode("utf-8")) > max_bytes and len(text) > 20:
            text = text[:-4] + "..."

    badge = f"harness-dev 活跃阶段: {stage}"
    if branch:
        badge += f" ({branch})"
    return {"text": text, "user_markdown": badge}


def _parse_git_worktree_list(main_repo_root: Path, timeout: float = 5.0) -> List[Dict[str, Any]]:
    res = _run_git(["worktree", "list", "--porcelain"], main_repo_root, timeout=timeout)
    if res.returncode != 0:
        return []
    items: List[Dict[str, Any]] = []
    cur: Dict[str, Any] = {}
    for raw_line in res.stdout.splitlines():
        line = raw_line.strip()
        if not line:
            if cur:
                items.append(cur)
                cur = {}
            continue
        if line.startswith("worktree "):
            cur["path"] = str(Path(line[len("worktree ") :].strip()).resolve())
        elif line.startswith("HEAD "):
            cur["head"] = line[len("HEAD ") :].strip()
        elif line.startswith("branch "):
            ref = line[len("branch ") :].strip()
            cur["branch_ref"] = ref
            cur["branch"] = ref[len("refs/heads/") :] if ref.startswith("refs/heads/") else ref
        elif line == "bare":
            cur["bare"] = True
        elif line == "detached":
            cur["detached"] = True
        elif line.startswith("prunable"):
            cur["prunable"] = True
    if cur:
        items.append(cur)
    return items


def _is_harness_worktree(
    wt_entry: Dict[str, Any],
    main_repo_root: Path,
    wt_root_dir: Path,
    branch_prefix: str,
    reg_paths: Set[str],
) -> bool:
    wt_path = Path(wt_entry.get("path", "")).resolve()
    if wt_path == main_repo_root.resolve():
        return False
    if str(wt_path) in reg_paths:
        return True
    try:
        wt_path.relative_to(wt_root_dir.resolve())
        return True
    except ValueError:
        pass
    branch = str(wt_entry.get("branch", ""))
    return bool(branch and branch.startswith(branch_prefix))


def _commits_ahead(main_repo_root: Path, base_ref: str, branch: str, timeout: float = 5.0) -> int:
    if not base_ref or not branch:
        return 0
    res = _run_git(["rev-list", "--count", f"{base_ref}..{branch}"], main_repo_root, timeout=timeout)
    if res.returncode != 0:
        return 1  # Conservative: treat unknown as unmerged
    try:
        return int(res.stdout.strip())
    except ValueError:
        return 1


def _save_recovery_patch(wt_path: Path, slug: str, base_ref: str, timeout: float = 5.0) -> Optional[str]:
    status = _git_status_porcelain(wt_path, timeout=timeout)
    diff_working = _run_git(["diff", "HEAD"], wt_path, timeout=timeout)
    diff_commits = _run_git(["diff", f"{base_ref}..HEAD"], wt_path, timeout=timeout) if base_ref else None
    chunks: List[str] = []
    if status.strip():
        chunks.append("# git status --porcelain\n" + status.strip())
    if diff_commits and diff_commits.returncode == 0 and diff_commits.stdout.strip():
        chunks.append("# committed diff vs base\n" + diff_commits.stdout)
    if diff_working.returncode == 0 and diff_working.stdout.strip():
        chunks.append("# uncommitted working diff\n" + diff_working.stdout)
    # Capture untracked small text files safely
    for line in status.splitlines():
        if line.startswith("?? "):
            rel = line[3:].strip().strip('"')
            fp = wt_path / rel
            if fp.is_file():
                try:
                    raw = fp.read_text(encoding="utf-8", errors="replace")[:32768]
                    chunks.append(f"# untracked file: {rel}\n{raw}")
                except OSError:
                    pass
    if not chunks:
        return None
    ts = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%S")
    safe_slug = re.sub(r"[^a-zA-Z0-9._-]", "_", slug)[:40]
    patch_file = worktree_backups_dir() / f"{ts}_{safe_slug}.patch"
    patch_file.write_text("\n\n".join(chunks) + "\n", encoding="utf-8")
    return str(patch_file)


def _remove_worktree_and_branch(
    main_repo_root: Path,
    wt_path: Path,
    branch: str,
    *,
    force: bool = False,
    timeout: float = 10.0,
) -> None:
    rm_args = ["worktree", "remove"]
    if force:
        rm_args.append("--force")
    rm_args.append(str(wt_path))
    res = _run_git(rm_args, main_repo_root, timeout=timeout)
    if res.returncode != 0 and wt_path.exists():
        if force:
            shutil.rmtree(wt_path, ignore_errors=True)
            _run_git(["worktree", "prune"], main_repo_root, timeout=timeout)
        else:
            raise RuntimeError(f"Failed to remove worktree {wt_path}: {(res.stderr or res.stdout).strip()}")
    if branch:
        del_flag = "-D" if force else "-d"
        _run_git(["branch", del_flag, branch], main_repo_root, timeout=timeout)


def list_harness_worktrees(
    cwd: Optional[str],
    *,
    current_conv_id: str = "",
    cfg: Optional[Dict[str, Any]] = None,
    timeout: float = 5.0,
) -> Dict[str, Any]:
    cfg = cfg or load_config()
    wf_cfg = cfg["workflow"]
    dir_name = str(wf_cfg["worktree_dir_name"])
    branch_prefix = str(wf_cfg["branch_prefix"])
    auto_hours = float(wf_cfg["worktree_auto_clean_hours"])

    gctx = resolve_git_context(cwd, timeout=timeout)
    if not gctx.get("is_git"):
        return {"is_git": False, "worktrees": [], "dead_metadata": 0, "error": gctx.get("error", "")}

    main_root = Path(gctx["main_repo_root"])
    wt_root = main_root / dir_name
    reg = _load_registry()
    reg_entries = reg.get("entries", {})

    repo_prefix = f"{main_root.resolve()}::"
    reg_by_path: Dict[str, Tuple[str, Dict[str, Any]]] = {}
    for key, meta in reg_entries.items():
        if key.startswith(repo_prefix) and isinstance(meta, dict):
            wp = str(Path(meta.get("worktree_path", "")).resolve())
            reg_by_path[wp] = (key, meta)

    raw_wts = _parse_git_worktree_list(main_root, timeout=timeout)
    now_dt = dt.datetime.now(dt.timezone.utc)
    items: List[Dict[str, Any]] = []
    dead_count = 0

    for wt in raw_wts:
        if not _is_harness_worktree(wt, main_root, wt_root, branch_prefix, set(reg_by_path.keys())):
            continue
        wp_str = wt["path"]
        wp = Path(wp_str)
        branch = str(wt.get("branch", ""))
        key_meta = reg_by_path.get(wp_str)
        meta = key_meta[1] if key_meta else {}
        slug = str(meta.get("slug") or wp.name)
        base_ref = str(meta.get("base_branch") or gctx.get("main_branch") or "HEAD")

        if wt.get("prunable") or not wp.exists():
            dead_count += 1
            items.append(
                {
                    "slug": slug,
                    "path": wp_str,
                    "branch": branch,
                    "classification": "dead_metadata",
                    "dirty": False,
                    "commits_ahead": 0,
                    "stage": str(meta.get("stage", "UNKNOWN")),
                    "owner_conversation_id": str(meta.get("owner_conversation_id", "")),
                    "age_hours": 0.0,
                    "auto_clean_eligible": True,
                }
            )
            continue

        dirty = bool(_git_status_porcelain(wp, timeout=timeout).strip())
        ahead = _commits_ahead(main_root, base_ref, branch, timeout=timeout)
        stage = str(meta.get("stage", "UNKNOWN")).upper()
        owner = str(meta.get("owner_conversation_id", ""))
        hb = _parse_iso(str(meta.get("last_heartbeat_at") or meta.get("created_at") or ""))
        if hb is None:
            try:
                mtime = dt.datetime.fromtimestamp(wp.stat().st_mtime, tz=dt.timezone.utc)
                hb = mtime
            except OSError:
                hb = now_dt
        age_hours = round(max(0.0, (now_dt - hb).total_seconds() / 3600.0), 2)

        # Risk #1 4-condition gate: never auto-clean freshly created or active-session worktrees.
        is_done_or_expired = (stage == "DONE") or (age_hours >= auto_hours)
        not_owned_by_current = (not current_conv_id) or (owner != current_conv_id)
        auto_eligible = (not dirty) and (ahead == 0) and is_done_or_expired and not_owned_by_current

        if dirty:
            cls = "dirty"
        elif ahead > 0:
            cls = "unmerged"
        elif auto_eligible:
            cls = "clean_merged_stale"
        else:
            cls = "active_fresh"

        items.append(
            {
                "slug": slug,
                "path": wp_str,
                "branch": branch,
                "base_branch": base_ref,
                "classification": cls,
                "dirty": dirty,
                "commits_ahead": ahead,
                "stage": stage,
                "owner_conversation_id": owner,
                "age_hours": age_hours,
                "auto_clean_eligible": auto_eligible,
            }
        )

    return {
        "is_git": True,
        "main_repo_root": str(main_root),
        "worktrees": items,
        "dead_metadata": dead_count,
    }


def wt_create(
    *,
    cwd: Optional[str],
    task: str,
    base: Optional[str] = None,
    parent: Optional[str] = None,
    conv_id: str = "default",
    artifact_dir: Optional[str] = None,
    setup_cmd: Optional[str] = None,
    baseline_cmd: Optional[str] = None,
    keep_on_baseline_fail: bool = False,
    cfg: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    cfg = cfg or load_config()
    wf_cfg = cfg["workflow"]
    tb_cfg = cfg["toolbox"]

    slug = task.strip()
    if not _SLUG_RE.match(slug):
        raise ValueError(f"Invalid task slug {slug!r}; use letters, digits, '.', '_', '-'.")

    gctx = resolve_git_context(cwd)
    if not gctx.get("is_git"):
        raise RuntimeError(str(gctx.get("error", "Not a git repository")))

    main_root = Path(gctx["main_repo_root"])
    common_git_dir = Path(gctx["common_git_dir"])
    dir_name = str(wf_cfg["worktree_dir_name"])
    branch_prefix = str(wf_cfg["branch_prefix"])
    max_active = int(wf_cfg["max_active_worktrees"])

    # Prune dead metadata before checking capacity.
    _run_git(["worktree", "prune"], main_root)

    existing_info = list_harness_worktrees(str(main_root), current_conv_id=conv_id, cfg=cfg)
    live_existing = [w for w in existing_info["worktrees"] if w["classification"] != "dead_metadata"]
    if len(live_existing) >= max_active:
        names = ", ".join(f"{w['slug']}({w['classification']})" for w in live_existing)
        raise RuntimeError(
            f"Active harness worktree limit reached ({len(live_existing)}/{max_active}): {names}. "
            "Run workflow_cli.py wt-list / wt-prune before creating a new worktree."
        )

    wt_root = main_root / dir_name
    wt_path = (wt_root / slug).resolve()
    # Risk #2 guard: verify target stays directly under main_root/.worktrees (no nesting).
    if wt_path.parent != wt_root.resolve():
        raise ValueError(f"Refusing nested worktree path: {wt_path}")
    if wt_path.exists():
        raise RuntimeError(f"Worktree path already exists: {wt_path}")

    branch = f"{branch_prefix}{slug}"
    if parent:
        base_branch = f"{branch_prefix}{parent.strip()}"
    else:
        base_branch = (base or str(gctx.get("main_branch") or "HEAD")).strip()

    base_sha_res = _run_git(["rev-parse", base_branch], main_root)
    if base_sha_res.returncode != 0:
        raise RuntimeError(f"Base ref not found: {base_branch}")
    base_sha = base_sha_res.stdout.strip()

    excluded_added = ensure_worktree_excluded(main_root, common_git_dir, dir_name=dir_name)
    wt_root.mkdir(parents=True, exist_ok=True)

    created_wt = False
    try:
        add_res = _run_git(["worktree", "add", "-b", branch, str(wt_path), base_branch], main_root, timeout=30.0)
        if add_res.returncode != 0:
            raise RuntimeError(f"git worktree add failed: {(add_res.stderr or add_res.stdout).strip()}")
        created_wt = True

        setup_out = ""
        if setup_cmd:
            sproc = subprocess.run(
                setup_cmd,
                shell=True,
                cwd=str(wt_path),
                capture_output=True,
                text=True,
                timeout=120,
                check=False,
            )
            setup_out = compact_text(
                (sproc.stdout or "") + "\n" + (sproc.stderr or ""),
                int(tb_cfg["compact_max_lines"]),
                int(tb_cfg["compact_max_chars"]),
            )
            if sproc.returncode != 0:
                raise RuntimeError(f"Setup command failed (exit {sproc.returncode}):\n{setup_out}")

        baseline_info: Dict[str, Any] = {"ran": False, "passed": True, "exit_code": 0, "output": ""}
        if baseline_cmd:
            run_env = dict(os.environ)
            run_env.setdefault("PYTHONDONTWRITEBYTECODE", "1")
            bproc = subprocess.run(
                baseline_cmd,
                shell=True,
                cwd=str(wt_path),
                env=run_env,
                capture_output=True,
                text=True,
                timeout=180,
                check=False,
            )
            b_out = compact_text(
                (bproc.stdout or "") + "\n" + (bproc.stderr or ""),
                int(tb_cfg["compact_max_lines"]),
                int(tb_cfg["compact_max_chars"]),
            )
            baseline_info = {
                "ran": True,
                "passed": bproc.returncode == 0,
                "exit_code": bproc.returncode,
                "output": b_out,
            }
            if bproc.returncode != 0 and not keep_on_baseline_fail:
                _remove_worktree_and_branch(main_root, wt_path, branch, force=True)
                created_wt = False
                return {
                    "created": False,
                    "rolled_back": True,
                    "reason": "baseline_failed",
                    "slug": slug,
                    "base_branch": base_branch,
                    "base_sha": base_sha,
                    "baseline": baseline_info,
                }
    except Exception:
        if created_wt:
            _remove_worktree_and_branch(main_root, wt_path, branch, force=True)
        raise

    ts = now_iso()
    reg = _load_registry()
    entry: Dict[str, Any] = {
        "slug": slug,
        "main_repo_root": str(main_root),
        "worktree_path": str(wt_path),
        "branch": branch,
        "base_branch": base_branch,
        "base_sha": base_sha,
        "owner_conversation_id": conv_id,
        "stage": "EXEC",
        "parent_slug": parent.strip() if parent else "",
        "child_slugs": [],
        "created_at": ts,
        "last_heartbeat_at": ts,
    }
    reg["entries"][_registry_key(main_root, slug)] = entry
    if parent:
        pkey = _registry_key(main_root, parent.strip())
        if pkey in reg["entries"]:
            children = list(reg["entries"][pkey].get("child_slugs", []))
            if slug not in children:
                children.append(slug)
            reg["entries"][pkey]["child_slugs"] = children
            reg["entries"][pkey]["last_heartbeat_at"] = ts
    _save_registry(reg)

    if not parent:
        state = load_workflow_state(conv_id, artifact_dir)
        state.update(
            {
                "conversation_id": conv_id,
                "stage": "EXEC",
                "task": slug,
                "active_worktree_slug": slug,
                "main_repo_root": str(main_root),
                "worktree_path": str(wt_path),
                "branch": branch,
                "base_branch": base_branch,
                "base_sha": base_sha,
                "baseline": baseline_info,
                "last_verify": None,
                "last_heartbeat_at": ts,
            }
        )
        save_workflow_state(conv_id, state, artifact_dir)

    return {
        "created": True,
        "slug": slug,
        "main_repo_root": str(main_root),
        "worktree_path": str(wt_path),
        "branch": branch,
        "base_branch": base_branch,
        "base_sha": base_sha,
        "excluded_added": excluded_added,
        "setup_output": setup_out,
        "baseline": baseline_info,
    }


def _resolve_active_target(
    *,
    cwd: Optional[str],
    slug: Optional[str],
    conv_id: str,
    artifact_dir: Optional[str],
) -> Tuple[Path, Dict[str, Any], Dict[str, Any]]:
    state = load_workflow_state(conv_id, artifact_dir)
    gctx = resolve_git_context(cwd or state.get("main_repo_root"))
    if not gctx.get("is_git"):
        raise RuntimeError(str(gctx.get("error", "Not a git repository")))
    main_root = Path(gctx["main_repo_root"])
    target_slug = (slug or str(state.get("active_worktree_slug") or "")).strip()
    if not target_slug:
        raise RuntimeError("No active worktree in workflow state; pass --slug <task>.")
    reg = _load_registry()
    meta = reg["entries"].get(_registry_key(main_root, target_slug))
    if not isinstance(meta, dict):
        raise RuntimeError(f"Worktree {target_slug!r} not found in registry.")
    return main_root, meta, state


def wt_status(
    *,
    cwd: Optional[str],
    slug: Optional[str] = None,
    conv_id: str = "default",
    artifact_dir: Optional[str] = None,
) -> Dict[str, Any]:
    main_root, meta, state = _resolve_active_target(cwd=cwd, slug=slug, conv_id=conv_id, artifact_dir=artifact_dir)
    wt_path = Path(meta["worktree_path"])
    if not wt_path.exists():
        return {"exists": False, "slug": meta["slug"], "worktree_path": str(wt_path)}

    fp = compute_worktree_fingerprint(wt_path)
    main_dirty = bool(_git_status_porcelain(main_root).strip())
    last_v = meta.get("last_verify") or (state.get("last_verify") if state.get("active_worktree_slug") == meta["slug"] else None)

    verify_status = "NONE"
    if isinstance(last_v, dict):
        if int(last_v.get("exit_code", 1)) != 0:
            verify_status = "FAILED"
        elif last_v.get("fingerprint") == fp:
            verify_status = "VALID"
        else:
            verify_status = "STALE"

    stat_res = _run_git(["diff", "--shortstat", f"{meta['base_sha']}..HEAD"], wt_path)
    return {
        "exists": True,
        "slug": meta["slug"],
        "stage": meta.get("stage", state.get("stage", "EXEC")),
        "worktree_path": str(wt_path),
        "branch": meta["branch"],
        "base_branch": meta["base_branch"],
        "base_sha": meta["base_sha"][:12],
        "head_sha": fp["head_sha"][:12],
        "dirty": fp["dirty"],
        "main_repo_dirty": main_dirty,
        "verify_status": verify_status,
        "diff_shortstat": stat_res.stdout.strip() if stat_res.returncode == 0 else "",
        "child_slugs": list(meta.get("child_slugs", [])),
    }


def wt_diff(
    *,
    cwd: Optional[str],
    slug: Optional[str] = None,
    conv_id: str = "default",
    artifact_dir: Optional[str] = None,
    include_unstaged: bool = True,
    cfg: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    cfg = cfg or load_config()
    wf_cfg = cfg["workflow"]
    main_root, meta, _ = _resolve_active_target(cwd=cwd, slug=slug, conv_id=conv_id, artifact_dir=artifact_dir)
    wt_path = Path(meta["worktree_path"])
    base_sha = str(meta["base_sha"])

    stat_args = ["diff", "--stat", base_sha] if include_unstaged else ["diff", "--stat", f"{base_sha}..HEAD"]
    diff_args = ["diff", base_sha] if include_unstaged else ["diff", f"{base_sha}..HEAD"]
    stat_res = _run_git(stat_args, wt_path)
    diff_res = _run_git(diff_args, wt_path)

    compact_diff = compact_text(
        diff_res.stdout if diff_res.returncode == 0 else "",
        int(wf_cfg["diff_max_lines"]),
        int(wf_cfg["diff_max_chars"]),
    )
    return {
        "slug": meta["slug"],
        "branch": meta["branch"],
        "base_sha": base_sha[:12],
        "stat": stat_res.stdout.strip() if stat_res.returncode == 0 else "",
        "diff": compact_diff,
        "main_repo_dirty": bool(_git_status_porcelain(main_root).strip()),
    }


def wt_verify(
    *,
    cwd: Optional[str],
    cmd: str,
    slug: Optional[str] = None,
    conv_id: str = "default",
    artifact_dir: Optional[str] = None,
    timeout: int = 180,
    cfg: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    cfg = cfg or load_config()
    tb_cfg = cfg["toolbox"]
    main_root, meta, state = _resolve_active_target(cwd=cwd, slug=slug, conv_id=conv_id, artifact_dir=artifact_dir)
    wt_path = Path(meta["worktree_path"])
    if not wt_path.exists():
        raise RuntimeError(f"Worktree directory missing: {wt_path}")

    run_env = dict(os.environ)
    run_env.setdefault("PYTHONDONTWRITEBYTECODE", "1")
    proc = subprocess.run(
        cmd,
        shell=True,
        cwd=str(wt_path),
        env=run_env,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    output = compact_text(
        (proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else ""),
        int(tb_cfg["compact_max_lines"]),
        int(tb_cfg["compact_max_chars"]),
    )
    fp = compute_worktree_fingerprint(wt_path)
    main_dirty = bool(_git_status_porcelain(main_root).strip())
    ts = now_iso()

    verify_record = {
        "cmd": cmd,
        "exit_code": proc.returncode,
        "passed": proc.returncode == 0,
        "verified_at": ts,
        "fingerprint": fp,
        "output": output,
    }

    reg = _load_registry()
    key = _registry_key(main_root, meta["slug"])
    if key in reg["entries"]:
        reg["entries"][key]["last_verify"] = verify_record
        reg["entries"][key]["last_heartbeat_at"] = ts
        if proc.returncode == 0:
            reg["entries"][key]["stage"] = "VERIFY"
        _save_registry(reg)

    if state.get("active_worktree_slug") == meta["slug"]:
        state["last_verify"] = verify_record
        state["last_heartbeat_at"] = ts
        if proc.returncode == 0:
            state["stage"] = "VERIFY"
        save_workflow_state(conv_id, state, artifact_dir)

    return {
        "slug": meta["slug"],
        "worktree_path": str(wt_path),
        "passed": proc.returncode == 0,
        "exit_code": proc.returncode,
        "fingerprint": fp,
        "main_repo_dirty_warning": (
            "Warning: main repo has uncommitted changes outside the active worktree!"
            if main_dirty
            else ""
        ),
        "output": output,
    }


def _check_verify_fresh(wt_path: Path, meta: Dict[str, Any], state: Dict[str, Any]) -> Tuple[bool, str]:
    last_v = meta.get("last_verify") or (
        state.get("last_verify") if state.get("active_worktree_slug") == meta.get("slug") else None
    )
    if not isinstance(last_v, dict):
        return False, "No verification record found. Run workflow_cli.py wt-verify first."
    if int(last_v.get("exit_code", 1)) != 0:
        return False, f"Last verification failed (exit {last_v.get('exit_code')}). Fix and re-run wt-verify."
    current_fp = compute_worktree_fingerprint(wt_path)
    if last_v.get("fingerprint") != current_fp:
        return False, "Verification is stale because files or HEAD changed after wt-verify. Re-run wt-verify."
    return True, "ok"


def wt_merge_child(
    *,
    cwd: Optional[str],
    child_slug: str,
    conv_id: str = "default",
    artifact_dir: Optional[str] = None,
    allow_unverified: bool = False,
) -> Dict[str, Any]:
    main_root, child_meta, state = _resolve_active_target(
        cwd=cwd, slug=child_slug, conv_id=conv_id, artifact_dir=artifact_dir
    )
    parent_slug = str(child_meta.get("parent_slug") or "")
    if not parent_slug:
        raise ValueError(f"Worktree {child_slug!r} has no parent_slug.")

    reg = _load_registry()
    pkey = _registry_key(main_root, parent_slug)
    parent_meta = reg["entries"].get(pkey)
    if not isinstance(parent_meta, dict):
        raise RuntimeError(f"Parent worktree {parent_slug!r} not found in registry.")

    child_path = Path(child_meta["worktree_path"])
    parent_path = Path(parent_meta["worktree_path"])

    if _git_status_porcelain(child_path).strip():
        raise RuntimeError(f"Child worktree {child_slug!r} has uncommitted changes; commit before merging.")
    if not allow_unverified:
        ok, msg = _check_verify_fresh(child_path, child_meta, state)
        if not ok:
            raise RuntimeError(msg)

    merge_res = _run_git(["merge", "--no-ff", "--no-edit", child_meta["branch"]], parent_path, timeout=30.0)
    if merge_res.returncode != 0:
        _run_git(["merge", "--abort"], parent_path)
        raise RuntimeError(
            f"Merge conflict merging {child_meta['branch']} into {parent_meta['branch']}; merge aborted:\n"
            f"{(merge_res.stderr or merge_res.stdout).strip()}"
        )

    _remove_worktree_and_branch(main_root, child_path, child_meta["branch"], force=False)

    reg = _load_registry()
    reg["entries"].pop(_registry_key(main_root, child_slug), None)
    if pkey in reg["entries"]:
        children = [c for c in reg["entries"][pkey].get("child_slugs", []) if c != child_slug]
        reg["entries"][pkey]["child_slugs"] = children
        reg["entries"][pkey]["last_heartbeat_at"] = now_iso()
        # Parent tree changed, so parent verification must be re-run before final finish.
        reg["entries"][pkey]["last_verify"] = None
    _save_registry(reg)

    if state.get("active_worktree_slug") == parent_slug:
        state["last_verify"] = None
        save_workflow_state(conv_id, state, artifact_dir)

    return {
        "merged": True,
        "child_slug": child_slug,
        "parent_slug": parent_slug,
        "parent_branch": parent_meta["branch"],
    }


def wt_finish(
    *,
    cwd: Optional[str],
    mode: str,
    slug: Optional[str] = None,
    conv_id: str = "default",
    artifact_dir: Optional[str] = None,
    confirm: bool = False,
) -> Dict[str, Any]:
    mode_l = mode.strip().lower()
    if mode_l not in {"merge", "pr", "keep", "discard"}:
        raise ValueError("mode must be one of: merge, pr, keep, discard")

    main_root, meta, state = _resolve_active_target(cwd=cwd, slug=slug, conv_id=conv_id, artifact_dir=artifact_dir)
    wt_path = Path(meta["worktree_path"])
    branch = str(meta["branch"])
    base_branch = str(meta["base_branch"])
    base_sha = str(meta["base_sha"])

    if mode_l == "keep":
        reg = _load_registry()
        key = _registry_key(main_root, meta["slug"])
        if key in reg["entries"]:
            reg["entries"][key]["last_heartbeat_at"] = now_iso()
            _save_registry(reg)
        return {
            "status": "kept",
            "slug": meta["slug"],
            "worktree_path": str(wt_path),
            "branch": branch,
        }

    if mode_l == "discard":
        if not confirm:
            return {
                "status": "confirm_required",
                "message": f"Pass --confirm to discard worktree {meta['slug']} ({branch}). A recovery patch will be saved first.",
            }
        backup = _save_recovery_patch(wt_path, meta["slug"], base_branch) if wt_path.exists() else None
        _remove_worktree_and_branch(main_root, wt_path, branch, force=True)
        reg = _load_registry()
        reg["entries"].pop(_registry_key(main_root, meta["slug"]), None)
        _save_registry(reg)
        if state.get("active_worktree_slug") == meta["slug"]:
            state["stage"] = "DONE"
            state["active_worktree_slug"] = ""
            state["worktree_path"] = ""
            save_workflow_state(conv_id, state, artifact_dir)
        return {
            "status": "discarded",
            "slug": meta["slug"],
            "recovery_patch": backup or "",
        }

    # merge and pr require: no active unmerged children, clean worktree, fresh passing wt-verify
    reg = _load_registry()
    remaining_children: List[str] = []
    for cslug in list(meta.get("child_slugs", [])):
        ckey = _registry_key(main_root, cslug)
        cmeta = reg["entries"].get(ckey)
        if not isinstance(cmeta, dict):
            continue
        cpath = Path(cmeta["worktree_path"])
        if not cpath.exists():
            reg["entries"].pop(ckey, None)
            continue
        c_dirty = bool(_git_status_porcelain(cpath).strip())
        c_ahead = _commits_ahead(main_root, branch, str(cmeta.get("branch", "")))
        if not c_dirty and c_ahead == 0:
            _remove_worktree_and_branch(main_root, cpath, str(cmeta.get("branch", "")), force=False)
            reg["entries"].pop(ckey, None)
        else:
            remaining_children.append(cslug)
    _save_registry(reg)
    if remaining_children:
        raise RuntimeError(
            f"Unmerged or dirty child worktrees remain: {', '.join(remaining_children)}. "
            "Merge or discard them before finishing."
        )

    if _git_status_porcelain(wt_path).strip():
        raise RuntimeError("Worktree has uncommitted changes. Commit them and re-run wt-verify before finishing.")

    ok, msg = _check_verify_fresh(wt_path, meta, state)
    if not ok:
        raise RuntimeError(msg)

    stat_res = _run_git(["diff", "--stat", f"{base_sha}..HEAD"], wt_path)
    diff_stat = stat_res.stdout.strip() if stat_res.returncode == 0 else ""
    main_dirty = bool(_git_status_porcelain(main_root).strip())

    if mode_l == "pr":
        # Strictly draft commands for user confirmation; never push or open PR automatically.
        cmds = [
            f"git -C {wt_path} push -u origin {branch}",
            f"gh pr create --base {base_branch} --head {branch} --fill",
        ]
        return {
            "status": "pr_draft_ready",
            "slug": meta["slug"],
            "branch": branch,
            "base_branch": base_branch,
            "diff_stat": diff_stat,
            "main_repo_dirty": main_dirty,
            "commands_for_approval": cmds,
        }

    # mode == "merge"
    if main_dirty:
        raise RuntimeError("Main repository has uncommitted changes. Clean or stash main repo before merging.")

    if not confirm:
        return {
            "status": "preview",
            "slug": meta["slug"],
            "branch": branch,
            "base_branch": base_branch,
            "diff_stat": diff_stat,
            "commands_preview": [
                f"git -C {main_root} checkout {base_branch}",
                f"git -C {main_root} merge --no-ff {branch}",
                f"git -C {main_root} worktree remove {wt_path}",
                f"git -C {main_root} branch -d {branch}",
            ],
            "next_step": f"Re-run wt-finish --mode merge --slug {meta['slug']} --confirm to execute.",
        }

    cur_main = _run_git(["rev-parse", "--abbrev-ref", "HEAD"], main_root)
    if cur_main.returncode == 0 and cur_main.stdout.strip() != base_branch:
        co = _run_git(["checkout", base_branch], main_root)
        if co.returncode != 0:
            raise RuntimeError(f"Failed to checkout {base_branch}: {(co.stderr or co.stdout).strip()}")

    merge_res = _run_git(["merge", "--no-ff", "--no-edit", branch], main_root, timeout=30.0)
    if merge_res.returncode != 0:
        _run_git(["merge", "--abort"], main_root)
        raise RuntimeError(f"Merge failed and was aborted: {(merge_res.stderr or merge_res.stdout).strip()}")

    _remove_worktree_and_branch(main_root, wt_path, branch, force=False)
    reg = _load_registry()
    reg["entries"].pop(_registry_key(main_root, meta["slug"]), None)
    _save_registry(reg)

    if state.get("active_worktree_slug") == meta["slug"]:
        state["stage"] = "DONE"
        state["active_worktree_slug"] = ""
        state["worktree_path"] = ""
        save_workflow_state(conv_id, state, artifact_dir)

    return {
        "status": "merged",
        "slug": meta["slug"],
        "branch": branch,
        "base_branch": base_branch,
        "diff_stat": diff_stat,
    }


def wt_prune(
    *,
    cwd: Optional[str],
    current_conv_id: str = "",
    force: bool = False,
    confirm: bool = False,
    slug: Optional[str] = None,
    cfg: Optional[Dict[str, Any]] = None,
    timeout: float = 5.0,
) -> Dict[str, Any]:
    if force and not confirm:
        raise ValueError("Force prune requires both --force and --confirm.")

    cfg = cfg or load_config()
    info = list_harness_worktrees(cwd, current_conv_id=current_conv_id, cfg=cfg, timeout=timeout)
    if not info.get("is_git"):
        return {"is_git": False, "pruned_dead": 0, "removed": [], "skipped": [], "backups": []}

    main_root = Path(info["main_repo_root"])
    pruned_dead = info["dead_metadata"]
    if pruned_dead > 0:
        _run_git(["worktree", "prune"], main_root, timeout=timeout)

    reg = _load_registry()
    removed: List[str] = []
    skipped: List[Dict[str, Any]] = []
    backups: List[str] = []

    for item in info["worktrees"]:
        if slug and item["slug"] != slug:
            continue
        if item["classification"] == "dead_metadata":
            reg["entries"].pop(_registry_key(main_root, item["slug"]), None)
            continue

        wt_path = Path(item["path"])
        branch = str(item.get("branch", ""))
        base_branch = str(item.get("base_branch", "HEAD"))

        if item["auto_clean_eligible"]:
            _remove_worktree_and_branch(main_root, wt_path, branch, force=False, timeout=timeout)
            reg["entries"].pop(_registry_key(main_root, item["slug"]), None)
            removed.append(item["slug"])
        elif force and confirm:
            patch = _save_recovery_patch(wt_path, item["slug"], base_branch, timeout=timeout)
            if patch:
                backups.append(patch)
            _remove_worktree_and_branch(main_root, wt_path, branch, force=True, timeout=timeout)
            reg["entries"].pop(_registry_key(main_root, item["slug"]), None)
            removed.append(item["slug"])
        else:
            skipped.append(
                {
                    "slug": item["slug"],
                    "classification": item["classification"],
                    "dirty": item["dirty"],
                    "commits_ahead": item["commits_ahead"],
                }
            )

    _save_registry(reg)
    return {
        "is_git": True,
        "pruned_dead": pruned_dead,
        "removed": removed,
        "skipped": skipped,
        "backups": backups,
    }


def sweep_worktrees_for_session_start(
    cwd: Optional[str],
    current_conv_id: str,
    cfg: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Fast-path SessionStart sweep (<2ms skip when no .worktrees or registry entries exist)."""
    cfg = cfg or load_config()
    wf_cfg = cfg["workflow"]
    dir_name = str(wf_cfg["worktree_dir_name"])
    timeout = float(wf_cfg.get("git_hook_timeout_sec", 1.5))

    if not cwd:
        return {"ran": False, "user_markdown": ""}
    cwd_path = Path(cwd).expanduser().resolve()

    # Fast-path check before spawning any git subprocess.
    has_wt_dir = False
    for parent in [cwd_path, *cwd_path.parents]:
        if (parent / dir_name).is_dir():
            has_wt_dir = True
            break
        if (parent / ".git").exists():
            break

    reg = _load_registry()
    has_reg_entries = bool(reg.get("entries"))
    if not has_wt_dir and not has_reg_entries:
        return {"ran": False, "user_markdown": ""}

    try:
        info = list_harness_worktrees(str(cwd_path), current_conv_id=current_conv_id, cfg=cfg, timeout=timeout)
        if not info.get("is_git") or not info["worktrees"]:
            return {"ran": True, "user_markdown": "", "pruned_dead": 0, "auto_cleaned": [], "leftovers": []}

        auto_cleaned: List[str] = []
        pruned_dead = 0
        if wf_cfg.get("worktree_auto_clean_merged", True):
            pr = wt_prune(
                cwd=str(cwd_path),
                current_conv_id=current_conv_id,
                force=False,
                confirm=False,
                cfg=cfg,
                timeout=timeout,
            )
            pruned_dead = int(pr.get("pruned_dead", 0))
            auto_cleaned = list(pr.get("removed", []))
            leftovers = list(pr.get("skipped", []))
        else:
            leftovers = [w for w in info["worktrees"] if w["classification"] != "dead_metadata"]

        parts: List[str] = []
        if auto_cleaned:
            parts.append(f"已安全回收 {len(auto_cleaned)} 个过期 worktree")
        dirty_or_unmerged = [w for w in leftovers if w["classification"] in {"dirty", "unmerged"}]
        if dirty_or_unmerged:
            dirty_cnt = sum(1 for w in dirty_or_unmerged if w.get("dirty"))
            extra = f"其中 {dirty_cnt} 个含未提交改动" if dirty_cnt else "含未合并提交"
            parts.append(
                f"检测到 {len(dirty_or_unmerged)} 个遗留 worktree，{extra}，可运行 workflow_cli.py wt-list 查看"
            )
        banner = "agy-harness worktree 巡检: " + "；".join(parts) if parts else ""
        return {
            "ran": True,
            "pruned_dead": pruned_dead,
            "auto_cleaned": auto_cleaned,
            "leftovers": leftovers,
            "user_markdown": banner,
        }
    except Exception:
        return {"ran": False, "user_markdown": ""}


def schedule_work_packages(packages: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Schedule work packages into parallel batches; only overlapping file packages serialize."""
    normalized: List[Tuple[str, Set[str]]] = []
    for pkg in packages:
        pid = str(pkg.get("id", "")).strip()
        files = {str(f).strip().lstrip("./") for f in pkg.get("files", []) if str(f).strip()}
        if pid:
            normalized.append((pid, files))

    conflicts: List[Dict[str, Any]] = []
    for i in range(len(normalized)):
        id_a, files_a = normalized[i]
        for j in range(i + 1, len(normalized)):
            id_b, files_b = normalized[j]
            shared = sorted(files_a & files_b)
            if shared:
                conflicts.append({"pair": [id_a, id_b], "files": shared})

    batches: List[List[str]] = []
    batch_files: List[Set[str]] = []
    for pid, files in normalized:
        placed = False
        for idx, used in enumerate(batch_files):
            if not (used & files):
                batches[idx].append(pid)
                used |= files
                placed = True
                break
        if not placed:
            batches.append([pid])
            batch_files.append(set(files))

    return {"batches": batches, "conflicts": conflicts}


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="agy-harness deterministic workflow and worktree CLI")
    sub = p.add_subparsers(dest="cmd", required=True)

    st = sub.add_parser("stage", help="Set or inspect workflow stage")
    st.add_argument("--conv-id", default="default")
    st.add_argument("--artifact-dir", default=None)
    st.add_argument("--set", dest="set_stage", default=None)
    st.add_argument("--tier", type=int, default=None)
    st.add_argument("--task", default=None)
    st.add_argument("--summary", default=None)

    wc = sub.add_parser("wt-create", help="Create isolated harness git worktree")
    wc.add_argument("--cwd", default=None)
    wc.add_argument("--task", required=True)
    wc.add_argument("--base", default=None)
    wc.add_argument("--parent", default=None)
    wc.add_argument("--conv-id", default="default")
    wc.add_argument("--artifact-dir", default=None)
    wc.add_argument("--setup-cmd", default=None)
    wc.add_argument("--baseline-cmd", default=None)
    wc.add_argument("--keep-on-baseline-fail", action="store_true")

    ws = sub.add_parser("wt-status", help="Show compact active worktree status")
    ws.add_argument("--cwd", default=None)
    ws.add_argument("--slug", default=None)
    ws.add_argument("--conv-id", default="default")
    ws.add_argument("--artifact-dir", default=None)

    wd = sub.add_parser("wt-diff", help="Show bounded compact diff for review")
    wd.add_argument("--cwd", default=None)
    wd.add_argument("--slug", default=None)
    wd.add_argument("--conv-id", default="default")
    wd.add_argument("--artifact-dir", default=None)
    wd.add_argument("--committed-only", action="store_true")

    wv = sub.add_parser("wt-verify", help="Run verify command inside worktree and bind fingerprint")
    wv.add_argument("--cwd", default=None)
    wv.add_argument("--slug", default=None)
    wv.add_argument("--conv-id", default="default")
    wv.add_argument("--artifact-dir", default=None)
    wv.add_argument("--cmd", dest="verify_cmd", required=True)
    wv.add_argument("--timeout", type=int, default=180)

    wm = sub.add_parser("wt-merge-child", help="Merge verified child worktree back to parent worktree")
    wm.add_argument("--cwd", default=None)
    wm.add_argument("--child", required=True)
    wm.add_argument("--conv-id", default="default")
    wm.add_argument("--artifact-dir", default=None)
    wm.add_argument("--allow-unverified", action="store_true")

    wf = sub.add_parser("wt-finish", help="Finish worktree (merge, pr, keep, discard)")
    wf.add_argument("--cwd", default=None)
    wf.add_argument("--slug", default=None)
    wf.add_argument("--conv-id", default="default")
    wf.add_argument("--artifact-dir", default=None)
    wf.add_argument("--mode", required=True, choices=["merge", "pr", "keep", "discard"])
    wf.add_argument("--confirm", action="store_true")

    wl = sub.add_parser("wt-list", help="List harness-managed worktrees")
    wl.add_argument("--cwd", default=None)
    wl.add_argument("--conv-id", default="")

    wp = sub.add_parser("wt-prune", help="Safely prune stale or forced worktrees")
    wp.add_argument("--cwd", default=None)
    wp.add_argument("--conv-id", default="")
    wp.add_argument("--slug", default=None)
    wp.add_argument("--force", action="store_true")
    wp.add_argument("--confirm", action="store_true")

    ps = sub.add_parser("plan-schedule", help="Schedule work packages into parallel/serial batches")
    ps.add_argument("--packages-json", required=True, help="JSON list of {id, files} objects")

    return p


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        if args.cmd == "stage":
            if args.set_stage:
                out = set_workflow_stage(
                    conv_id=args.conv_id,
                    stage=args.set_stage,
                    artifact_dir=args.artifact_dir,
                    tier=args.tier,
                    task=args.task,
                    summary=args.summary,
                )
            else:
                out = load_workflow_state(args.conv_id, args.artifact_dir)
        elif args.cmd == "wt-create":
            out = wt_create(
                cwd=args.cwd,
                task=args.task,
                base=args.base,
                parent=args.parent,
                conv_id=args.conv_id,
                artifact_dir=args.artifact_dir,
                setup_cmd=args.setup_cmd,
                baseline_cmd=args.baseline_cmd,
                keep_on_baseline_fail=args.keep_on_baseline_fail,
            )
        elif args.cmd == "wt-status":
            out = wt_status(
                cwd=args.cwd,
                slug=args.slug,
                conv_id=args.conv_id,
                artifact_dir=args.artifact_dir,
            )
        elif args.cmd == "wt-diff":
            out = wt_diff(
                cwd=args.cwd,
                slug=args.slug,
                conv_id=args.conv_id,
                artifact_dir=args.artifact_dir,
                include_unstaged=not args.committed_only,
            )
        elif args.cmd == "wt-verify":
            out = wt_verify(
                cwd=args.cwd,
                cmd=args.verify_cmd,
                slug=args.slug,
                conv_id=args.conv_id,
                artifact_dir=args.artifact_dir,
                timeout=args.timeout,
            )
        elif args.cmd == "wt-merge-child":
            out = wt_merge_child(
                cwd=args.cwd,
                child_slug=args.child,
                conv_id=args.conv_id,
                artifact_dir=args.artifact_dir,
                allow_unverified=args.allow_unverified,
            )
        elif args.cmd == "wt-finish":
            out = wt_finish(
                cwd=args.cwd,
                mode=args.mode,
                slug=args.slug,
                conv_id=args.conv_id,
                artifact_dir=args.artifact_dir,
                confirm=args.confirm,
            )
        elif args.cmd == "wt-list":
            out = list_harness_worktrees(args.cwd, current_conv_id=args.conv_id)
        elif args.cmd == "wt-prune":
            out = wt_prune(
                cwd=args.cwd,
                current_conv_id=args.conv_id,
                force=args.force,
                confirm=args.confirm,
                slug=args.slug,
            )
        elif args.cmd == "plan-schedule":
            pkgs = json.loads(args.packages_json)
            if not isinstance(pkgs, list):
                raise ValueError("--packages-json must be a JSON array.")
            out = schedule_work_packages(pkgs)
        else:
            raise ValueError(f"Unknown subcommand: {args.cmd}")
        sys.stdout.write(json.dumps(out, ensure_ascii=False, indent=2) + "\n")
        return 0
    except Exception as exc:
        sys.stderr.write(f"error: {exc}\n")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
