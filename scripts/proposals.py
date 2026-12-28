from __future__ import annotations

import datetime as dt
import json
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

from scripts.config import load_config
from scripts.paths import proposals_dir, proposals_scripts_dir, toolbox_dir
from scripts.security import scan_experience_text, scan_python_script
from scripts.skills_opt import apply_skill_patch, validate_skill_patch
from scripts.store import (
    apply_mutation,
    find_active_by_slot,
    load_store,
    now_iso,
    scope_kind,
    validate_experience_fields,
)
from scripts.toolbox import sync_registry


def _proposal_path(proposal_id: str) -> Path:
    return proposals_dir() / f"{proposal_id}.json"


def _next_proposal_id() -> str:
    ts = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d_%H%M%S_%f")
    return f"PROP-{ts}"


def _run_script_self_test(script_path: Path) -> Dict[str, Any]:
    try:
        proc = subprocess.run(
            [sys.executable, str(script_path), "--self-test"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        return {
            "passed": proc.returncode == 0,
            "returncode": proc.returncode,
            "stdout": proc.stdout[:500],
            "stderr": proc.stderr[:500],
        }
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"passed": False, "returncode": -1, "stdout": "", "stderr": str(exc)}


def create_proposal(
    op: str,
    payload: Dict[str, Any],
    *,
    target_id: Optional[str] = None,
    split_update: Optional[Dict[str, Any]] = None,
    script_source: Optional[str] = None,
    script_filename: Optional[str] = None,
    rationale: str = "",
) -> Dict[str, Any]:
    cfg = load_config()
    op_upper = op.strip().upper()

    if op_upper == "PATCH_SKILL":
        skill_name = str(payload.get("skill_name", "")).strip()
        file_updates = payload.get("file_updates")
        if not skill_name or not isinstance(file_updates, dict) or not file_updates:
            raise ValueError("PATCH_SKILL requires payload with 'skill_name' and non-empty 'file_updates' dict.")
        validation = validate_skill_patch(
            skill_name,
            file_updates,
            cfg,
            trigger_eval=payload.get("trigger_eval"),
        )
        prop_id = _next_proposal_id()
        proposal = {
            "proposal_id": prop_id,
            "created_at": now_iso(),
            "status": "pending",
            "op": "PATCH_SKILL",
            "payload": {
                "skill_name": skill_name,
                "summary": str(payload.get("summary", "")).strip(),
                "evidence": str(payload.get("evidence", "")).strip(),
                "trigger_eval": payload.get("trigger_eval"),
                "file_updates": file_updates,
            },
            "target_id": None,
            "split_update": None,
            "rationale": rationale,
            "staged_script": "",
            "script_filename": "",
            "existing_slot_item": None,
            "security": {
                "passed": validation["passed"],
                "risk_level": validation["risk_level"],
                "hard_failures": validation["hard_failures"],
                "advisories": validation["advisories"],
                "text_scans": validation["text_scans"],
                "script_scans": validation["script_scans"],
                "self_tests": validation["self_tests"],
                "plugin_validation": validation["plugin_validation"],
                "trigger_eval": validation["trigger_eval"],
            },
            "diffs": validation["diffs"],
            "preview": validation["preview"],
            "requires_manual_approval": True,
        }
        _proposal_path(prop_id).write_text(json.dumps(proposal, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return {"proposal": proposal, "auto_applied": False}

    validate_experience_fields(payload, cfg)

    text_scan = scan_experience_text(payload)
    script_scan: Optional[Dict[str, Any]] = None
    self_test: Optional[Dict[str, Any]] = None
    staged_script: str = ""

    if op_upper == "PROMOTE_SCRIPT":
        if not script_source or not script_filename:
            raise ValueError("PROMOTE_SCRIPT requires script_source and script_filename.")
        if not script_filename.endswith(".py"):
            script_filename += ".py"
        script_scan = scan_python_script(script_source)
        staged_path = proposals_scripts_dir() / script_filename
        staged_path.write_text(script_source, encoding="utf-8")
        staged_script = str(staged_path)
        if script_scan["passed"]:
            self_test = _run_script_self_test(staged_path)

    store = load_store()
    existing_slot = find_active_by_slot(store, payload["scope"], payload["slot_key"])

    requires_manual = True
    if (
        cfg["approval"].get("auto_approve_low_risk_text", False)
        and op_upper in {"ADD", "MERGE", "SUPERSEDE"}
        and not text_scan["requires_manual_approval"]
        and payload.get("source") == "user_correction"
    ):
        requires_manual = False

    prop_id = _next_proposal_id()
    proposal: Dict[str, Any] = {
        "proposal_id": prop_id,
        "created_at": now_iso(),
        "status": "pending",
        "op": op_upper,
        "payload": payload,
        "target_id": target_id,
        "split_update": split_update,
        "rationale": rationale,
        "staged_script": staged_script,
        "script_filename": script_filename or "",
        "existing_slot_item": existing_slot,
        "security": {
            "text_scan": text_scan,
            "script_scan": script_scan,
            "self_test": self_test,
        },
        "requires_manual_approval": requires_manual,
    }
    _proposal_path(prop_id).write_text(json.dumps(proposal, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    if not requires_manual:
        result = apply_proposal(prop_id)
        return {"proposal": proposal, "auto_applied": True, "apply_result": result}
    return {"proposal": proposal, "auto_applied": False}


def list_proposals(status: str = "pending") -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for p in sorted(proposals_dir().glob("PROP-*.json")):
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if status == "all" or data.get("status") == status:
            out.append(data)
    return out


def get_proposal(proposal_id: str) -> Dict[str, Any]:
    path = _proposal_path(proposal_id)
    if not path.exists():
        raise ValueError(f"Proposal not found: {proposal_id}")
    return json.loads(path.read_text(encoding="utf-8"))


def apply_proposal(proposal_id: str, *, force: bool = False) -> Dict[str, Any]:
    prop = get_proposal(proposal_id)
    if prop.get("status") != "pending":
        raise ValueError(f"Proposal {proposal_id} is not pending (status={prop.get('status')}).")

    op = prop["op"]
    payload = dict(prop["payload"])
    sec = prop.get("security", {})

    if op == "PATCH_SKILL":
        if not sec.get("passed") and not force:
            raise ValueError(f"PATCH_SKILL failed safety/validation gates: {sec.get('hard_failures')}")
        mut_result = apply_skill_patch(
            str(payload["skill_name"]),
            dict(payload["file_updates"]),
            reason=proposal_id,
        )
    elif op == "PROMOTE_SCRIPT":
        script_scan = sec.get("script_scan") or {}
        if not script_scan.get("passed") and not force:
            raise ValueError(f"Script failed AST security scan: {script_scan.get('findings')}")
        staged = Path(prop["staged_script"])
        if not staged.exists():
            raise ValueError(f"Staged script missing: {staged}")

        sc_kind = scope_kind(payload["scope"])
        if sc_kind == "repo":
            repo_name = payload["scope"].split(":", 1)[1].strip()
            dest_dir = toolbox_dir() / "repos" / repo_name
        else:
            dest_dir = toolbox_dir() / "common"
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest_path = dest_dir / staged.name
        shutil.copy2(staged, dest_path)

        tool_name = dest_path.stem
        sync_registry()

        payload["category"] = "script_pointer"
        payload["script_name"] = tool_name
        store = load_store()
        existing = find_active_by_slot(store, payload["scope"], payload["slot_key"])
        mut_op = "SUPERSEDE" if existing is not None else "ADD"
        mut_result = apply_mutation(mut_op, payload, target_id=existing["id"] if existing else None, force=force)
        mut_result["installed_script"] = str(dest_path)
    else:
        mut_result = apply_mutation(
            op,
            payload,
            target_id=prop.get("target_id"),
            split_update=prop.get("split_update"),
            force=force,
        )

    prop["status"] = "applied"
    prop["applied_at"] = now_iso()
    prop["apply_result"] = mut_result
    _proposal_path(proposal_id).write_text(json.dumps(prop, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return mut_result


def drop_proposal(proposal_id: str) -> Dict[str, Any]:
    prop = get_proposal(proposal_id)
    prop["status"] = "dropped"
    prop["dropped_at"] = now_iso()
    _proposal_path(proposal_id).write_text(json.dumps(prop, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return {"proposal_id": proposal_id, "status": "dropped"}


def detect_cross_repo_candidates() -> List[Dict[str, Any]]:
    """Find slot_keys repeated across 2+ distinct repo:* scopes eligible for PROMOTE_SCOPE."""
    store = load_store()
    by_slot: Dict[str, List[Dict[str, Any]]] = {}
    for item in store.get("items", []):
        if item.get("status") != "active":
            continue
        if scope_kind(item["scope"]) != "repo":
            continue
        by_slot.setdefault(item["slot_key"], []).append(item)

    candidates: List[Dict[str, Any]] = []
    for slot_key, entries in by_slot.items():
        distinct_repos = sorted({e["scope"] for e in entries})
        if len(distinct_repos) >= 2:
            candidates.append(
                {
                    "slot_key": slot_key,
                    "repos": distinct_repos,
                    "source_ids": [e["id"] for e in entries],
                    "sample_actions": [e["action"] for e in entries],
                }
            )
    return candidates
