#!/usr/bin/env python3
from __future__ import annotations

import argparse
import datetime as dt
import json
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.config import load_config
from scripts.paths import (
    detect_workspace_context,
    pending_slices_dir,
    telemetry_jsonl_path,
)
from scripts.proposals import (
    apply_proposal,
    detect_cross_repo_candidates,
    drop_proposal,
    get_proposal,
    list_proposals,
)
from scripts.retrieve import retrieve_for_pre_invocation
from scripts.skills_opt import inspect_plugin_skills, rollback_skill_snapshot
from scripts.store import (
    SCOPE_PRECEDENCE,
    load_store,
    remove_experience,
    render_markdown,
    restore_experience,
    rollback,
    scope_kind,
    validate_experience_fields,
)
from scripts.toolbox import load_registry
from scripts.transcript_analyzer import analyze_transcript


def _parse_since(raw: Optional[str]) -> Optional[dt.datetime]:
    if not raw:
        return None
    s = raw.strip().lower()
    now = dt.datetime.now(dt.timezone.utc)
    if s.endswith("d") and s[:-1].isdigit():
        return now - dt.timedelta(days=int(s[:-1]))
    if s.endswith("h") and s[:-1].isdigit():
        return now - dt.timedelta(hours=int(s[:-1]))
    try:
        parsed = dt.date.fromisoformat(s[:10])
        return dt.datetime(parsed.year, parsed.month, parsed.day, tzinfo=dt.timezone.utc)
    except ValueError as exc:
        raise ValueError(f"Invalid --since value: {raw!r}. Use e.g. 7d, 24h, or YYYY-MM-DD.") from exc


def _parse_iso_dt(val: str) -> dt.datetime:
    if not val:
        return dt.datetime(1970, 1, 1, tzinfo=dt.timezone.utc)
    try:
        if "T" in val:
            return dt.datetime.strptime(val[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=dt.timezone.utc)
        d = dt.date.fromisoformat(val[:10])
        return dt.datetime(d.year, d.month, d.day, tzinfo=dt.timezone.utc)
    except ValueError:
        return dt.datetime(1970, 1, 1, tzinfo=dt.timezone.utc)


def filter_experiences(
    *,
    repo: Optional[str] = None,
    scope: Optional[str] = None,
    since: Optional[str] = None,
    category: Optional[str] = None,
    status: str = "active",
    slot: Optional[str] = None,
    query: Optional[str] = None,
    sort_by: str = "created",
) -> List[Dict[str, Any]]:
    store = load_store()
    since_dt = _parse_since(since)
    items = list(store.get("items", []))
    out: List[Dict[str, Any]] = []

    for item in items:
        if status != "all" and item.get("status") != status:
            continue
        if repo and item.get("scope", "").lower() != f"repo:{repo.lower()}":
            continue
        if scope:
            sc_lower = scope.lower()
            if ":" in sc_lower or sc_lower == "global":
                if item.get("scope", "").lower() != sc_lower:
                    continue
            else:
                if scope_kind(item["scope"]) != sc_lower:
                    continue
        if category and item.get("category") != category:
            continue
        if slot and item.get("slot_key", "").lower() != slot.lower():
            continue
        if since_dt is not None and _parse_iso_dt(item.get("created_at", "")) < since_dt:
            continue
        if query:
            q = query.lower()
            hay = " ".join(
                str(item.get(f, "")) for f in ("id", "scope", "slot_key", "cue", "action", "anti_pattern", "evidence")
            ).lower()
            if q not in hay:
                continue
        out.append(item)

    if sort_by == "last_used":
        out.sort(key=lambda x: str(x.get("stats", {}).get("last_used", "")), reverse=True)
    elif sort_by == "hits":
        out.sort(key=lambda x: int(x.get("stats", {}).get("hits", 0)), reverse=True)
    else:
        out.sort(key=lambda x: str(x.get("created_at", "")), reverse=True)
    return out


def format_experience_list(items: List[Dict[str, Any]], group_by: Optional[str] = None) -> str:
    if not items:
        return "No matching experiences."

    cfg = load_config()
    caps = cfg["limits"]["max_active_per_scope"]
    lines: List[str] = []

    if group_by in {"scope", "status", "category"}:
        groups: Dict[str, List[Dict[str, Any]]] = {}
        for item in items:
            key = str(item.get(group_by, "unknown"))
            groups.setdefault(key, []).append(item)

        def group_sort_key(k: str) -> Any:
            if group_by == "scope":
                return (-SCOPE_PRECEDENCE.get(scope_kind(k), 0), k)
            return k

        for key in sorted(groups.keys(), key=group_sort_key):
            entries = groups[key]
            header = f"[{key}] ({len(entries)}"
            if group_by == "scope":
                cap = caps.get(scope_kind(key), 15)
                header += f"/{cap}"
            header += ")"
            lines.append(header)
            for e in entries:
                lines.append(_format_row(e, indent="  "))
    else:
        for e in items:
            lines.append(_format_row(e, indent=""))
    return "\n".join(lines)


def _format_row(item: Dict[str, Any], indent: str = "") -> str:
    stats = item.get("stats", {})
    date_str = str(item.get("created_at", ""))[:10]
    tag = item["script_name"] if item.get("script_name") else item["slot_key"]
    return (
        f"{indent}{item['id']} | {date_str} | {item['scope']} | {item['status']} | "
        f"hits={stats.get('hits', 0)} | {tag} | {item['action']}"
    )


def compute_health_report() -> Dict[str, Any]:
    cfg = load_config()
    store = load_store()
    items = store.get("items", [])
    today = dt.date.today()
    stale_days = int(cfg["lifecycle"]["stale_days"])

    active = [x for x in items if x.get("status") == "active"]
    by_scope: Dict[str, int] = {}
    slot_counts: Dict[str, List[str]] = {}
    stale_ids: List[str] = []
    canary_ids: List[str] = []
    needs_review_ids = [x["id"] for x in items if x.get("status") == "needs_review"]

    for item in active:
        by_scope[item["scope"]] = by_scope.get(item["scope"], 0) + 1
        if item.get("rollout_stage") == "canary":
            canary_ids.append(item["id"])
        key = f"{item['scope']}::{item['slot_key']}"
        slot_counts.setdefault(key, []).append(item["id"])
        last_used = str(item.get("stats", {}).get("last_used", "") or item.get("created_at", "")[:10])
        try:
            age = (today - dt.date.fromisoformat(last_used[:10])).days
            if age >= stale_days:
                stale_ids.append(item["id"])
        except ValueError:
            pass

    slot_conflicts = {k: v for k, v in slot_counts.items() if len(v) > 1}
    reg = load_registry()
    broken_scripts = [n for n, m in reg.get("tools", {}).items() if m.get("status") == "broken"]

    # Telemetry summary
    tel_path = telemetry_jsonl_path()
    sessions = 0
    total_turns = 0
    total_errors = 0
    total_bytes = 0
    if tel_path.exists():
        for line in tel_path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
                sessions += 1
                total_turns += int(rec.get("turns", 0))
                total_errors += int(rec.get("tool_errors", 0))
                total_bytes += int(rec.get("tool_return_bytes", 0))
            except json.JSONDecodeError:
                continue

    skill_health = inspect_plugin_skills(run_self_tests=True)

    return {
        "active_experiences": len(active),
        "total_experiences": len(items),
        "by_scope": by_scope,
        "slot_conflicts": slot_conflicts,
        "stale_ids": stale_ids,
        "canary_ids": canary_ids,
        "needs_review_ids": needs_review_ids,
        "broken_scripts": broken_scripts,
        "pending_proposals": len(list_proposals("pending")),
        "cross_repo_promotion_candidates": detect_cross_repo_candidates(),
        "skill_health": {
            "skill_count": skill_health["skill_count"],
            "total_index_chars": skill_health["total_index_chars"],
            "index_budget_advisory": skill_health["index_budget_advisory"],
            "optimization_candidates": skill_health["optimization_candidates"],
            "broken_skill_scripts": skill_health["broken_skill_scripts"],
            "skills": [
                {
                    "name": s["name"],
                    "description_chars": s["description_chars"],
                    "body_lines": s["body_lines"],
                    "invocations": s["invocations"],
                    "deterministic_error_runs": s["deterministic_error_runs"],
                    "transient_error_runs": s["transient_error_runs"],
                    "consecutive_anomalies": s["consecutive_anomalies"],
                    "advisories": s["advisories"],
                    "needs_optimization": s["needs_optimization"],
                }
                for s in skill_health["skills"]
            ],
        },
        "telemetry": {
            "sessions": sessions,
            "avg_turns": round(total_turns / sessions, 2) if sessions else 0.0,
            "avg_tool_errors": round(total_errors / sessions, 2) if sessions else 0.0,
            "avg_tool_return_bytes": int(total_bytes / sessions) if sessions else 0,
        },
        "suggest_compact_conversations": sessions >= 20,
    }


def run_probe_preflight(cwd: Optional[str]) -> Dict[str, Any]:
    ctx = detect_workspace_context(cwd)
    if not ctx["is_git"]:
        return {"ready_for_branch_probe": False, "reason": "Workspace is not a Git repository.", "context": ctx}
    repo_root = str(ctx["repo_root"])
    try:
        proc = subprocess.run(
            ["git", "-C", repo_root, "status", "--porcelain"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        dirty_lines = [l for l in proc.stdout.splitlines() if l.strip()]
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"ready_for_branch_probe": False, "reason": f"git status failed: {exc}", "context": ctx}

    if len(dirty_lines) > 20:
        return {
            "ready_for_branch_probe": False,
            "reason": f"Workspace has {len(dirty_lines)} uncommitted changes; commit or stash before branch Probe.",
            "dirty_count": len(dirty_lines),
            "context": ctx,
        }
    return {
        "ready_for_branch_probe": True,
        "dirty_count": len(dirty_lines),
        "context": ctx,
    }


def run_deterministic_regression(cwd: Optional[str] = None) -> Dict[str, Any]:
    """Zero-token local regression check across store schema, skills, and pending slices."""
    cfg = load_config()
    store = load_store()
    active = [x for x in store.get("items", []) if x.get("status") == "active"]

    schema_errors: List[str] = []
    slot_map: Dict[str, List[str]] = {}
    canary_ids: List[str] = []
    for item in active:
        try:
            validate_experience_fields(item, cfg)
        except ValueError as exc:
            schema_errors.append(f"{item.get('id', '?')}: {exc}")
        key = f"{item.get('scope')}::{item.get('slot_key')}"
        slot_map.setdefault(key, []).append(str(item.get("id", "?")))
        if item.get("rollout_stage") == "canary":
            canary_ids.append(str(item.get("id", "?")))

    slot_conflicts = {k: v for k, v in slot_map.items() if len(v) > 1}
    skill_health = inspect_plugin_skills(run_self_tests=True)
    invalid_skills = [s["name"] for s in skill_health["skills"] if not s["valid_frontmatter"]]

    # Replay pending anomaly slices against retrieval to check rule coverage without LLM tokens.
    slice_files = sorted(pending_slices_dir().glob("*.json"))[-10:]
    slices_checked = 0
    slices_covered = 0
    for sf in slice_files:
        try:
            sdata = json.loads(sf.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        slices_checked += 1
        query_parts: List[str] = list(sdata.get("user_corrections", []))
        for ev in sdata.get("error_slices", [])[:4]:
            if isinstance(ev, dict):
                query_parts.append(str(ev.get("cmd", "")))
                query_parts.append(str(ev.get("error", "")))
        query = " ".join(p for p in query_parts if p).strip()
        if query:
            res = retrieve_for_pre_invocation(cwd, query, cfg=cfg)
            if res["items"] or sdata.get("active_skills"):
                slices_covered += 1

    passed = not schema_errors and not slot_conflicts and not invalid_skills and not skill_health["broken_skill_scripts"]
    return {
        "passed": passed,
        "active_experiences": len(active),
        "canary_ids": canary_ids,
        "schema_errors": schema_errors,
        "slot_conflicts": slot_conflicts,
        "invalid_skills": invalid_skills,
        "broken_skill_scripts": skill_health["broken_skill_scripts"],
        "slices_replayed": slices_checked,
        "slices_covered": slices_covered,
    }


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="exp_cli.py", description="Manage agy-harness experiences and proposals")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_list = sub.add_parser("list", help="List and filter stored experiences")
    p_list.add_argument("--repo")
    p_list.add_argument("--scope")
    p_list.add_argument("--since")
    p_list.add_argument("--category")
    p_list.add_argument("--status", default="active")
    p_list.add_argument("--slot")
    p_list.add_argument("--q", dest="query")
    p_list.add_argument("--sort", choices=["created", "last_used", "hits"], default="created")
    p_list.add_argument("--group-by", choices=["scope", "status", "category"])
    p_list.add_argument("--json", action="store_true", dest="as_json")

    p_show = sub.add_parser("show", help="Show full detail for one experience")
    p_show.add_argument("exp_id")

    p_rem = sub.add_parser("remove", help="Manually remove an experience")
    p_rem.add_argument("exp_id")
    p_rem.add_argument("--purge", action="store_true")
    p_rem.add_argument("--restore-superseded", action="store_true")

    p_res = sub.add_parser("restore", help="Restore a soft-removed experience")
    p_res.add_argument("exp_id")

    p_prop = sub.add_parser("proposals", help="Inspect or process pending proposals")
    prop_sub = p_prop.add_subparsers(dest="prop_cmd", required=True)
    p_pl = prop_sub.add_parser("list")
    p_pl.add_argument("--status", default="pending")
    p_ps = prop_sub.add_parser("show")
    p_ps.add_argument("proposal_id")
    p_pp = prop_sub.add_parser("preview")
    p_pp.add_argument("proposal_id")
    p_pa = prop_sub.add_parser("apply")
    p_pa.add_argument("proposal_id")
    p_pa.add_argument("--force", action="store_true")
    p_pd = prop_sub.add_parser("drop")
    p_pd.add_argument("proposal_id")

    sub.add_parser("health", help="Show store health and telemetry summary")

    p_sk = sub.add_parser("skills", help="Inspect plugin skills health, telemetry, and script self-tests")
    p_sk.add_argument("--no-test", action="store_true", help="Skip running skill script --self-test")
    p_sk.add_argument("--json", action="store_true", dest="as_json")

    p_rb = sub.add_parser("rollback", help="Rollback experience.json or a PATCH_SKILL snapshot")
    p_rb.add_argument("snapshot_id", nargs="?")
    p_rb.add_argument("--skill", action="store_true", help="Rollback latest or named skill directory snapshot")

    p_sl = sub.add_parser("slice", help="Extract compact error slice from transcript or latest pending slice")
    p_sl.add_argument("transcript_path", nargs="?")

    sub.add_parser("render", help="Regenerate EXPERIENCE.md")

    p_pf = sub.add_parser("preflight", help="Check whether workspace is ready for branch Probe")
    p_pf.add_argument("--cwd", default=".")

    p_reg = sub.add_parser("regress", help="Run zero-token deterministic regression checks")
    p_reg.add_argument("--cwd", default=".")

    ns = parser.parse_args(argv)
    try:
        if ns.cmd == "list":
            items = filter_experiences(
                repo=ns.repo,
                scope=ns.scope,
                since=ns.since,
                category=ns.category,
                status=ns.status,
                slot=ns.slot,
                query=ns.query,
                sort_by=ns.sort,
            )
            if ns.as_json:
                print(json.dumps(items, ensure_ascii=False, indent=2))
            else:
                print(format_experience_list(items, group_by=ns.group_by))
            return 0

        if ns.cmd == "show":
            store = load_store()
            found = next((x for x in store.get("items", []) if x.get("id") == ns.exp_id), None)
            if not found:
                print(f"Experience not found: {ns.exp_id}", file=sys.stderr)
                return 1
            print(json.dumps(found, ensure_ascii=False, indent=2))
            return 0

        if ns.cmd == "remove":
            res = remove_experience(ns.exp_id, purge=ns.purge, restore_superseded=ns.restore_superseded)
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0

        if ns.cmd == "restore":
            res = restore_experience(ns.exp_id)
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0

        if ns.cmd == "proposals":
            if ns.prop_cmd == "list":
                print(json.dumps(list_proposals(ns.status), ensure_ascii=False, indent=2))
            elif ns.prop_cmd == "show":
                print(json.dumps(get_proposal(ns.proposal_id), ensure_ascii=False, indent=2))
            elif ns.prop_cmd == "preview":
                prop = get_proposal(ns.proposal_id)
                compact = {
                    "proposal_id": prop.get("proposal_id"),
                    "op": prop.get("op"),
                    "status": prop.get("status"),
                    "rationale": prop.get("rationale"),
                    "security": prop.get("security"),
                    "preview": prop.get("preview", ""),
                }
                if prop.get("op") != "PATCH_SKILL":
                    compact["payload"] = prop.get("payload")
                else:
                    compact["skill_name"] = prop.get("payload", {}).get("skill_name")
                    compact["summary"] = prop.get("payload", {}).get("summary")
                    compact["updated_files"] = sorted(prop.get("payload", {}).get("file_updates", {}).keys())
                print(json.dumps(compact, ensure_ascii=False, indent=2))
            elif ns.prop_cmd == "apply":
                print(json.dumps(apply_proposal(ns.proposal_id, force=ns.force), ensure_ascii=False, indent=2))
            elif ns.prop_cmd == "drop":
                print(json.dumps(drop_proposal(ns.proposal_id), ensure_ascii=False, indent=2))
            return 0

        if ns.cmd == "health":
            print(json.dumps(compute_health_report(), ensure_ascii=False, indent=2))
            return 0

        if ns.cmd == "skills":
            report = inspect_plugin_skills(run_self_tests=not ns.no_test)
            if ns.as_json:
                print(json.dumps(report, ensure_ascii=False, indent=2))
            else:
                print(
                    f"Skills: {report['skill_count']} | Total index chars: {report['total_index_chars']}"
                    + (f" | {report['index_budget_advisory']}" if report["index_budget_advisory"] else "")
                )
                for s in report["skills"]:
                    flag = " [NEEDS_OPT]" if s["needs_optimization"] else ""
                    adv = f" | advisories={len(s['advisories'])}" if s["advisories"] else ""
                    print(
                        f"  {s['name']}{flag} | desc={s['description_chars']}ch | body={s['body_lines']}L | "
                        f"runs={s['invocations']} | det_err={s['deterministic_error_runs']} | trans_err={s['transient_error_runs']}{adv}"
                    )
            return 0

        if ns.cmd == "rollback":
            if ns.skill:
                print(json.dumps(rollback_skill_snapshot(ns.snapshot_id), ensure_ascii=False, indent=2))
            else:
                print(json.dumps(rollback(ns.snapshot_id), ensure_ascii=False, indent=2))
            return 0

        if ns.cmd == "slice":
            if ns.transcript_path:
                print(json.dumps(analyze_transcript(ns.transcript_path), ensure_ascii=False, indent=2))
            else:
                slices = sorted(pending_slices_dir().glob("*.json"), reverse=True)
                if not slices:
                    print(json.dumps({"pending_slices": []}, ensure_ascii=False, indent=2))
                else:
                    print(slices[0].read_text(encoding="utf-8"))
            return 0

        if ns.cmd == "render":
            path = render_markdown()
            print(f"Rendered: {path}")
            return 0

        if ns.cmd == "preflight":
            print(json.dumps(run_probe_preflight(ns.cwd), ensure_ascii=False, indent=2))
            return 0

        if ns.cmd == "regress":
            rep = run_deterministic_regression(ns.cwd)
            print(json.dumps(rep, ensure_ascii=False, indent=2))
            return 0 if rep["passed"] else 1
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
