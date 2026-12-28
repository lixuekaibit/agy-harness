from __future__ import annotations

import copy
import datetime as dt
import hashlib
import json
import os
import shutil
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from scripts.config import load_config
from scripts.paths import (
    blacklist_json_path,
    experience_json_path,
    experience_md_path,
    snapshots_dir,
    toolbox_dir,
    toolbox_registry_path,
)

VALID_CATEGORIES = {"invariant", "tool_guidance", "guardrail", "script_pointer"}
VALID_STATUSES = {"active", "superseded", "archived", "needs_review", "removed"}
SCOPE_PRECEDENCE = {"repo": 4, "tool": 3, "lang": 2, "global": 1}


def today_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d")


def now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def scope_kind(scope: str) -> str:
    if scope == "global":
        return "global"
    prefix = scope.split(":", 1)[0].strip().lower()
    if prefix in SCOPE_PRECEDENCE:
        return prefix
    raise ValueError(f"Unsupported scope format: {scope!r}. Expected global, repo:<name>, lang:<name>, or tool:<name>.")


def normalize_signature(scope: str, slot_key: str, action: str) -> str:
    norm = " ".join(f"{scope.lower()}|{slot_key.lower()}|{action.lower()}".split())
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()[:16]


def _atomic_write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def load_store() -> Dict[str, Any]:
    path = experience_json_path()
    if not path.exists():
        return {"schema_version": 1, "next_id": 1, "items": []}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("items"), list):
            data.setdefault("schema_version", 1)
            data.setdefault("next_id", len(data["items"]) + 1)
            return data
    except (OSError, json.JSONDecodeError):
        pass
    return {"schema_version": 1, "next_id": 1, "items": []}


def save_store(data: Dict[str, Any], create_snapshot: bool = True, reason: str = "update") -> Optional[str]:
    snap_id = None
    path = experience_json_path()
    if create_snapshot and path.exists():
        snap_id = _write_snapshot(reason)
    _atomic_write_json(path, data)
    render_markdown(data)
    return snap_id


def _write_snapshot(reason: str) -> str:
    ts = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%S%f")
    safe_reason = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in reason)[:24]
    snap_id = f"{ts}_{safe_reason}"
    dest = snapshots_dir() / f"{snap_id}.json"
    current = load_store()
    _atomic_write_json(dest, {"snapshot_id": snap_id, "created_at": now_iso(), "reason": reason, "store": current})
    _prune_snapshots(keep=30)
    return snap_id


def _prune_snapshots(keep: int = 30) -> None:
    snaps = sorted(snapshots_dir().glob("*.json"))
    if len(snaps) > keep:
        for old in snaps[: len(snaps) - keep]:
            try:
                old.unlink()
            except OSError:
                pass


def list_snapshots() -> List[Dict[str, str]]:
    out: List[Dict[str, str]] = []
    for p in sorted(snapshots_dir().glob("*.json"), reverse=True):
        out.append({"snapshot_id": p.stem, "path": str(p)})
    return out


def rollback(snapshot_id: Optional[str] = None) -> Dict[str, Any]:
    snaps = sorted(snapshots_dir().glob("*.json"), reverse=True)
    if not snaps:
        raise ValueError("No snapshots available to rollback.")
    target: Optional[Path] = None
    if snapshot_id:
        candidate = snapshots_dir() / f"{snapshot_id}.json"
        if candidate.exists():
            target = candidate
        else:
            raise ValueError(f"Snapshot not found: {snapshot_id}")
    else:
        target = snaps[0]
    payload = json.loads(target.read_text(encoding="utf-8"))
    store_data = payload["store"]
    save_store(store_data, create_snapshot=False)
    return {"restored_snapshot": target.stem, "active_count": sum(1 for x in store_data["items"] if x.get("status") == "active")}


def load_blacklist() -> Dict[str, Any]:
    path = blacklist_json_path()
    if not path.exists():
        return {"signatures": {}}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict) and isinstance(raw.get("signatures"), dict):
            return raw
    except (OSError, json.JSONDecodeError):
        pass
    return {"signatures": {}}


def save_blacklist(bl: Dict[str, Any]) -> None:
    _atomic_write_json(blacklist_json_path(), bl)


def is_blacklisted(scope: str, slot_key: str, action: str) -> bool:
    sig = normalize_signature(scope, slot_key, action)
    return sig in load_blacklist().get("signatures", {})


def validate_experience_fields(item: Dict[str, Any], cfg: Optional[Dict[str, Any]] = None) -> None:
    cfg = cfg or load_config()
    limits = cfg["limits"]

    scope = str(item.get("scope", "")).strip()
    scope_kind(scope)

    slot_key = str(item.get("slot_key", "")).strip()
    if not slot_key:
        raise ValueError("slot_key is required and cannot be empty.")

    category = str(item.get("category", "tool_guidance")).strip()
    if category not in VALID_CATEGORIES:
        raise ValueError(f"Invalid category: {category!r}. Must be one of {sorted(VALID_CATEGORIES)}.")

    cue = str(item.get("cue", "")).strip()
    action = str(item.get("action", "")).strip()
    anti = str(item.get("anti_pattern", "")).strip()
    evidence = str(item.get("evidence", "")).strip()

    if not cue or not action:
        raise ValueError("Both cue and action are required.")
    if len(cue) > limits["cue_max_chars"]:
        raise ValueError(f"cue exceeds max length ({len(cue)} > {limits['cue_max_chars']}).")
    if len(action) > limits["action_max_chars"]:
        raise ValueError(f"action exceeds max length ({len(action)} > {limits['action_max_chars']}).")
    if len(anti) > limits["anti_pattern_max_chars"]:
        raise ValueError(f"anti_pattern exceeds max length ({len(anti)} > {limits['anti_pattern_max_chars']}).")
    if len(evidence) > limits["evidence_max_chars"]:
        raise ValueError(f"evidence exceeds max length ({len(evidence)} > {limits['evidence_max_chars']}).")


def _new_exp_id(store: Dict[str, Any]) -> str:
    idx = int(store.get("next_id", 1))
    store["next_id"] = idx + 1
    return f"EXP-{idx:03d}"


def _find_item(store: Dict[str, Any], exp_id: str) -> Optional[Dict[str, Any]]:
    for item in store["items"]:
        if item.get("id") == exp_id:
            return item
    return None


def find_active_by_slot(store: Dict[str, Any], scope: str, slot_key: str) -> Optional[Dict[str, Any]]:
    for item in store["items"]:
        if item.get("status") == "active" and item.get("scope") == scope and item.get("slot_key") == slot_key:
            return item
    return None


def _build_record(store: Dict[str, Any], payload: Dict[str, Any]) -> Dict[str, Any]:
    ts = now_iso()
    today = today_iso()
    category = str(payload.get("category", "tool_guidance")).strip()
    raw_stage = str(payload.get("rollout_stage", "")).strip().lower()
    if raw_stage in {"canary", "stable"}:
        rollout_stage = raw_stage
    else:
        rollout_stage = "stable" if category in {"invariant", "script_pointer"} else "canary"
    return {
        "id": _new_exp_id(store),
        "scope": str(payload["scope"]).strip(),
        "slot_key": str(payload["slot_key"]).strip(),
        "cue": str(payload["cue"]).strip(),
        "action": str(payload["action"]).strip(),
        "anti_pattern": str(payload.get("anti_pattern", "")).strip(),
        "category": category,
        "evidence": str(payload.get("evidence", "")).strip(),
        "script_name": str(payload.get("script_name", "")).strip(),
        "source": str(payload.get("source", "reflection")).strip(),
        "rollout_stage": rollout_stage,
        "created_at": ts,
        "updated_at": ts,
        "supersedes": str(payload.get("supersedes", "")).strip(),
        "superseded_by": "",
        "stats": {
            "hits": 0,
            "helped": 0,
            "regressions": 0,
            "consecutive_regressions": 0,
            "last_used": today,
        },
        "status": "active",
    }


def _utility_score(item: Dict[str, Any], today: dt.date) -> float:
    stats = item.get("stats", {})
    hits = int(stats.get("hits", 0))
    helped = int(stats.get("helped", 0))
    regressions = int(stats.get("regressions", 0))
    last_used_str = str(stats.get("last_used", "") or item.get("created_at", "")[:10])
    try:
        last_used = dt.date.fromisoformat(last_used_str[:10])
        age_days = max(0, (today - last_used).days)
    except ValueError:
        age_days = 0
    return helped * 2.0 + hits * 0.3 - regressions * 3.0 - (age_days * 0.05)


def enforce_capacity(store: Dict[str, Any], scope: str, cfg: Optional[Dict[str, Any]] = None) -> List[str]:
    cfg = cfg or load_config()
    kind = scope_kind(scope)
    cap = int(cfg["limits"]["max_active_per_scope"].get(kind, 15))
    stale_days = int(cfg["lifecycle"]["stale_days"])
    today = dt.date.fromisoformat(today_iso())

    archived_ids: List[str] = []
    active_in_scope = [x for x in store["items"] if x.get("status") == "active" and x.get("scope") == scope]
    if len(active_in_scope) <= cap:
        return archived_ids

    # Prefer archiving stale entries first, then lowest utility score.
    def evict_sort_key(item: Dict[str, Any]) -> Tuple[int, float, str]:
        last_used_str = str(item.get("stats", {}).get("last_used", "") or item.get("created_at", "")[:10])
        try:
            age_days = (today - dt.date.fromisoformat(last_used_str[:10])).days
        except ValueError:
            age_days = 0
        is_stale = 0 if age_days >= stale_days else 1
        return (is_stale, _utility_score(item, today), str(item.get("created_at", "")))

    active_in_scope.sort(key=evict_sort_key)
    excess = len(active_in_scope) - cap
    for victim in active_in_scope[:excess]:
        victim["status"] = "archived"
        victim["updated_at"] = now_iso()
        archived_ids.append(victim["id"])
    return archived_ids


def apply_mutation(
    op: str,
    payload: Dict[str, Any],
    *,
    target_id: Optional[str] = None,
    split_update: Optional[Dict[str, Any]] = None,
    force: bool = False,
    cfg: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    cfg = cfg or load_config()
    op_upper = op.strip().upper()
    store = load_store()

    if op_upper == "ADD":
        validate_experience_fields(payload, cfg)
        if not force and is_blacklisted(payload["scope"], payload["slot_key"], payload["action"]):
            raise ValueError("Experience matches a manually removed entry in blacklist. Use force=True to override.")
        conflict = find_active_by_slot(store, payload["scope"], payload["slot_key"])
        if conflict is not None:
            raise ValueError(
                f"Slot conflict in {payload['scope']} for slot_key={payload['slot_key']!r} "
                f"(active: {conflict['id']}). Use MERGE, SUPERSEDE, or SCOPE_SPLIT."
            )
        rec = _build_record(store, payload)
        store["items"].append(rec)
        archived = enforce_capacity(store, rec["scope"], cfg)
        snap = save_store(store, reason=f"add_{rec['id']}")
        return {"op": op_upper, "created_id": rec["id"], "archived_ids": archived, "snapshot_id": snap}

    if op_upper == "MERGE":
        existing = _find_item(store, target_id or "") or find_active_by_slot(
            store, str(payload.get("scope", "")), str(payload.get("slot_key", ""))
        )
        if existing is None or existing.get("status") != "active":
            raise ValueError(f"MERGE requires an active target experience (target_id={target_id!r}).")
        merged = copy.deepcopy(existing)
        for field in ("cue", "action", "anti_pattern", "evidence", "category", "script_name"):
            if field in payload and str(payload[field]).strip():
                merged[field] = str(payload[field]).strip()
        validate_experience_fields(merged, cfg)
        merged["updated_at"] = now_iso()
        existing.update(merged)
        snap = save_store(store, reason=f"merge_{existing['id']}")
        return {"op": op_upper, "updated_id": existing["id"], "snapshot_id": snap}

    if op_upper == "SUPERSEDE":
        validate_experience_fields(payload, cfg)
        if not force and is_blacklisted(payload["scope"], payload["slot_key"], payload["action"]):
            raise ValueError("Experience matches a manually removed entry in blacklist.")
        existing = _find_item(store, target_id or "") or find_active_by_slot(
            store, payload["scope"], payload["slot_key"]
        )
        if existing is None or existing.get("status") != "active":
            raise ValueError(
                f"SUPERSEDE requires an active target in {payload['scope']} / {payload['slot_key']}."
            )
        payload_copy = copy.deepcopy(payload)
        payload_copy["supersedes"] = existing["id"]
        rec = _build_record(store, payload_copy)
        existing["status"] = "superseded"
        existing["superseded_by"] = rec["id"]
        existing["updated_at"] = now_iso()
        store["items"].append(rec)
        archived = enforce_capacity(store, rec["scope"], cfg)
        snap = save_store(store, reason=f"supersede_{existing['id']}")
        return {
            "op": op_upper,
            "created_id": rec["id"],
            "superseded_id": existing["id"],
            "archived_ids": archived,
            "snapshot_id": snap,
        }

    if op_upper == "SCOPE_SPLIT":
        if not target_id or not split_update:
            raise ValueError("SCOPE_SPLIT requires both target_id and split_update.")
        existing = _find_item(store, target_id)
        if existing is None or existing.get("status") != "active":
            raise ValueError(f"SCOPE_SPLIT target not active: {target_id!r}.")

        # Update existing item's cue and optional refined slot_key.
        updated_existing = copy.deepcopy(existing)
        for field in ("cue", "slot_key", "action", "anti_pattern", "evidence"):
            if field in split_update and str(split_update[field]).strip():
                updated_existing[field] = str(split_update[field]).strip()
        validate_experience_fields(updated_existing, cfg)
        validate_experience_fields(payload, cfg)

        if updated_existing["scope"] == payload["scope"] and updated_existing["slot_key"] == payload["slot_key"]:
            raise ValueError("SCOPE_SPLIT must assign distinct slot_key values within the same scope.")
        if updated_existing["cue"].strip().lower() == payload["cue"].strip().lower():
            raise ValueError("SCOPE_SPLIT must tighten cues so they are mutually exclusive.")

        existing.update(updated_existing)
        existing["updated_at"] = now_iso()

        conflict = find_active_by_slot(store, payload["scope"], payload["slot_key"])
        if conflict is not None:
            raise ValueError(f"Split target slot already occupied by {conflict['id']}.")

        rec = _build_record(store, payload)
        store["items"].append(rec)
        archived = enforce_capacity(store, rec["scope"], cfg)
        snap = save_store(store, reason=f"split_{existing['id']}")
        return {
            "op": op_upper,
            "updated_id": existing["id"],
            "created_id": rec["id"],
            "archived_ids": archived,
            "snapshot_id": snap,
        }

    if op_upper == "PROMOTE_SCOPE":
        validate_experience_fields(payload, cfg)
        source_ids: List[str] = list(payload.get("source_ids", []))
        if not source_ids:
            raise ValueError("PROMOTE_SCOPE requires source_ids of repo-level entries to supersede.")
        conflict = find_active_by_slot(store, payload["scope"], payload["slot_key"])
        rec = _build_record(store, payload)
        superseded_ids: List[str] = []
        if conflict is not None:
            conflict["status"] = "superseded"
            conflict["superseded_by"] = rec["id"]
            conflict["updated_at"] = now_iso()
            superseded_ids.append(conflict["id"])
        for sid in source_ids:
            src = _find_item(store, sid)
            if src is not None and src.get("status") == "active":
                src["status"] = "superseded"
                src["superseded_by"] = rec["id"]
                src["updated_at"] = now_iso()
                superseded_ids.append(src["id"])
        store["items"].append(rec)
        archived = enforce_capacity(store, rec["scope"], cfg)
        snap = save_store(store, reason=f"promote_{rec['id']}")
        return {
            "op": op_upper,
            "created_id": rec["id"],
            "superseded_ids": superseded_ids,
            "archived_ids": archived,
            "snapshot_id": snap,
        }

    raise ValueError(f"Unsupported mutation op: {op!r}")


def _disable_exclusive_script(script_name: str, purge: bool) -> Optional[str]:
    if not script_name:
        return None
    reg_path = toolbox_registry_path()
    if not reg_path.exists():
        return None
    try:
        reg = json.loads(reg_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    entry = reg.get("tools", {}).get(script_name)
    if not entry:
        return None
    src_path = Path(entry.get("path", ""))
    action_taken = "disabled"
    if purge:
        if src_path.exists():
            try:
                src_path.unlink()
            except OSError:
                pass
        reg["tools"].pop(script_name, None)
        action_taken = "purged"
    else:
        entry["status"] = "archived"
        if src_path.exists():
            archived_dst = toolbox_dir() / "archived" / src_path.name
            try:
                shutil.move(str(src_path), str(archived_dst))
                entry["path"] = str(archived_dst)
            except OSError:
                pass
    _atomic_write_json(reg_path, reg)
    return action_taken


def remove_experience(exp_id: str, *, purge: bool = False, restore_superseded: bool = False) -> Dict[str, Any]:
    store = load_store()
    item = _find_item(store, exp_id)
    if item is None:
        raise ValueError(f"Experience not found: {exp_id}")

    sig = normalize_signature(item["scope"], item["slot_key"], item["action"])
    bl = load_blacklist()
    bl["signatures"][sig] = {
        "exp_id": exp_id,
        "scope": item["scope"],
        "slot_key": item["slot_key"],
        "removed_at": now_iso(),
    }
    save_blacklist(bl)

    script_action = _disable_exclusive_script(item.get("script_name", ""), purge=purge)
    prev_superseded_id = item.get("supersedes", "")
    restored_prev = None

    if purge:
        store["items"] = [x for x in store["items"] if x.get("id") != exp_id]
    else:
        item["status"] = "removed"
        item["updated_at"] = now_iso()

    if restore_superseded and prev_superseded_id:
        prev = _find_item(store, prev_superseded_id)
        if prev is not None and prev.get("status") == "superseded":
            if find_active_by_slot(store, prev["scope"], prev["slot_key"]) is None:
                prev["status"] = "active"
                prev["superseded_by"] = ""
                prev["updated_at"] = now_iso()
                restored_prev = prev["id"]

    snap = save_store(store, reason=f"remove_{exp_id}")
    return {
        "exp_id": exp_id,
        "mode": "purge" if purge else "soft_remove",
        "blacklisted_signature": sig,
        "script_action": script_action,
        "previously_superseded": prev_superseded_id or None,
        "restored_superseded": restored_prev,
        "snapshot_id": snap,
    }


def restore_experience(exp_id: str) -> Dict[str, Any]:
    store = load_store()
    item = _find_item(store, exp_id)
    if item is None:
        raise ValueError(f"Experience not found: {exp_id}")
    if item.get("status") == "active":
        return {"exp_id": exp_id, "status": "already_active"}

    conflict = find_active_by_slot(store, item["scope"], item["slot_key"])
    if conflict is not None:
        raise ValueError(
            f"Cannot restore {exp_id}: slot {item['scope']} / {item['slot_key']} is occupied by {conflict['id']}."
        )

    item["status"] = "active"
    item["updated_at"] = now_iso()
    stats = item.setdefault("stats", {})
    stats["consecutive_regressions"] = 0
    sig = normalize_signature(item["scope"], item["slot_key"], item["action"])
    bl = load_blacklist()
    if sig in bl.get("signatures", {}):
        bl["signatures"].pop(sig, None)
        save_blacklist(bl)
    snap = save_store(store, reason=f"restore_{exp_id}")
    return {"exp_id": exp_id, "status": "active", "snapshot_id": snap}


def record_injection_outcomes(
    injected_ids: List[str],
    *,
    had_matching_regression: Dict[str, bool],
    cfg: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    if not injected_ids:
        return {"updated": [], "demoted": [], "promoted_from_canary": []}
    cfg = cfg or load_config()
    max_consec = int(cfg["lifecycle"]["max_consecutive_regressions"])
    canary_min_helped = int(cfg["lifecycle"].get("canary_min_helped", 1))
    store = load_store()
    today = today_iso()
    updated: List[str] = []
    demoted: List[str] = []
    promoted_from_canary: List[str] = []

    for exp_id in injected_ids:
        item = _find_item(store, exp_id)
        if item is None or item.get("status") != "active":
            continue
        stats = item.setdefault(
            "stats",
            {"hits": 0, "helped": 0, "regressions": 0, "consecutive_regressions": 0, "last_used": today},
        )
        stats["hits"] = int(stats.get("hits", 0)) + 1
        stats["last_used"] = today
        if had_matching_regression.get(exp_id, False):
            stats["regressions"] = int(stats.get("regressions", 0)) + 1
            stats["consecutive_regressions"] = int(stats.get("consecutive_regressions", 0)) + 1
            if stats["consecutive_regressions"] >= max_consec:
                item["status"] = "needs_review"
                item["updated_at"] = now_iso()
                demoted.append(exp_id)
        else:
            stats["helped"] = int(stats.get("helped", 0)) + 1
            stats["consecutive_regressions"] = 0
            if item.get("rollout_stage") == "canary" and stats["helped"] >= canary_min_helped:
                item["rollout_stage"] = "stable"
                item["updated_at"] = now_iso()
                promoted_from_canary.append(exp_id)
        updated.append(exp_id)

    if updated:
        save_store(store, create_snapshot=False)
    return {"updated": updated, "demoted": demoted, "promoted_from_canary": promoted_from_canary}


def render_markdown(store: Optional[Dict[str, Any]] = None) -> Path:
    data = store if store is not None else load_store()
    items = data.get("items", [])
    active_items = [x for x in items if x.get("status") == "active"]
    grouped: Dict[str, List[Dict[str, Any]]] = {}
    for item in active_items:
        grouped.setdefault(item["scope"], []).append(item)

    lines: List[str] = [
        "# AGY Harness Experience Library",
        "",
        f"Updated: {now_iso()} | Active: {len(active_items)} | Total: {len(items)}",
        "",
    ]

    def scope_sort_key(sc: str) -> Tuple[int, str]:
        return (-SCOPE_PRECEDENCE.get(scope_kind(sc), 0), sc)

    for scope in sorted(grouped.keys(), key=scope_sort_key):
        lines.append(f"## {scope}")
        lines.append("")
        entries = sorted(grouped[scope], key=lambda x: x.get("created_at", ""), reverse=True)
        for e in entries:
            stats = e.get("stats", {})
            date_str = str(e.get("created_at", ""))[:10]
            lines.append(
                f"- {e['id']} [{e['slot_key']}] ({e['category']}, {date_str}, hits={stats.get('hits', 0)}, helped={stats.get('helped', 0)}): "
                f"Cue: {e['cue']} -> Action: {e['action']}"
            )
            if e.get("anti_pattern"):
                lines.append(f"  Avoid: {e['anti_pattern']}")
        lines.append("")

    md_path = experience_md_path()
    md_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = md_path.with_suffix(".md.tmp")
    tmp.write_text("\n".join(lines), encoding="utf-8")
    tmp.replace(md_path)
    return md_path
