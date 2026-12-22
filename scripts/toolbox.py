#!/usr/bin/env python3
from __future__ import annotations

import argparse
import ast
import datetime as dt
import json
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.config import load_config
from scripts.paths import toolbox_dir, toolbox_registry_path


def _extract_meta_from_script(path: Path) -> Dict[str, Any]:
    meta: Dict[str, Any] = {
        "name": path.stem,
        "scope": "global",
        "slot_key": path.stem,
        "description": "",
        "read_only": True,
        "supports_mode": False,
        "path": str(path),
        "status": "active",
        "hits": 0,
        "failures": 0,
        "consecutive_failures": 0,
        "last_used": "",
    }
    try:
        src = path.read_text(encoding="utf-8")
        tree = ast.parse(src)
        doc = ast.get_docstring(tree) or ""
        if doc:
            meta["description"] = doc.strip().splitlines()[0][:140]
        for node in tree.body:
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name) and target.id == "TOOL_META":
                        parsed = ast.literal_eval(node.value)
                        if isinstance(parsed, dict):
                            meta.update({k: v for k, v in parsed.items() if k in meta})
                            meta["path"] = str(path)
    except (OSError, SyntaxError, ValueError):
        pass
    return meta


def load_registry() -> Dict[str, Any]:
    reg_path = toolbox_registry_path()
    if not reg_path.exists():
        return {"schema_version": 1, "tools": {}}
    try:
        raw = json.loads(reg_path.read_text(encoding="utf-8"))
        if isinstance(raw, dict) and isinstance(raw.get("tools"), dict):
            return raw
    except (OSError, json.JSONDecodeError):
        pass
    return {"schema_version": 1, "tools": {}}


def save_registry(reg: Dict[str, Any]) -> None:
    reg_path = toolbox_registry_path()
    tmp = reg_path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(reg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(reg_path)


def sync_registry() -> Dict[str, Any]:
    existing = load_registry().get("tools", {})
    tools: Dict[str, Any] = {}
    tdir = toolbox_dir()

    for script in sorted(tdir.glob("common/*.py")):
        meta = _extract_meta_from_script(script)
        prev = existing.get(meta["name"], {})
        for stat_key in ("hits", "failures", "consecutive_failures", "last_used", "status"):
            if stat_key in prev and prev[stat_key]:
                meta[stat_key] = prev[stat_key]
        tools[meta["name"]] = meta

    for repo_dir in sorted((tdir / "repos").glob("*")):
        if not repo_dir.is_dir():
            continue
        for script in sorted(repo_dir.glob("*.py")):
            meta = _extract_meta_from_script(script)
            if meta["scope"] == "global":
                meta["scope"] = f"repo:{repo_dir.name}"
            prev = existing.get(meta["name"], {})
            for stat_key in ("hits", "failures", "consecutive_failures", "last_used", "status"):
                if stat_key in prev and prev[stat_key]:
                    meta[stat_key] = prev[stat_key]
            tools[meta["name"]] = meta

    reg = {"schema_version": 1, "tools": tools}
    save_registry(reg)
    return reg


def _truncate_compact(output: str, max_lines: int, max_chars: int, tool_name: str) -> str:
    lines = output.splitlines()
    if len(lines) <= max_lines and len(output) <= max_chars:
        return output
    log_dir = Path(tempfile.gettempdir()) / "agy_harness_logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    ts = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%S")
    log_file = log_dir / f"{tool_name}_{ts}.log"
    log_file.write_text(output, encoding="utf-8")
    kept = "\n".join(lines[:max_lines])[:max_chars]
    return f"{kept}\n[agy-harness truncated output; full log: {log_file}]"


def exec_tool(name: str, extra_args: List[str], mode: str = "compact") -> Dict[str, Any]:
    cfg = load_config()
    reg = load_registry()
    entry = reg.get("tools", {}).get(name)
    if entry is None:
        reg = sync_registry()
        entry = reg.get("tools", {}).get(name)
    if entry is None:
        raise ValueError(f"Tool not found in toolbox: {name}")
    if entry.get("status") != "active":
        raise ValueError(f"Tool {name} is not active (status={entry.get('status')}).")

    script_path = Path(entry["path"])
    if not script_path.exists():
        raise ValueError(f"Tool script file missing: {script_path}")

    cmd = [sys.executable, str(script_path)]
    if entry.get("supports_mode"):
        cmd.extend(["--mode", mode])
    cmd.extend(extra_args)

    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    today = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d")
    entry["hits"] = int(entry.get("hits", 0)) + 1
    entry["last_used"] = today

    max_fail = int(cfg["lifecycle"]["script_max_consecutive_failures"])
    if proc.returncode != 0:
        entry["failures"] = int(entry.get("failures", 0)) + 1
        entry["consecutive_failures"] = int(entry.get("consecutive_failures", 0)) + 1
        if entry["consecutive_failures"] >= max_fail:
            entry["status"] = "broken"
    else:
        entry["consecutive_failures"] = 0
    save_registry(reg)

    stdout = proc.stdout
    stderr = proc.stderr
    if mode == "compact":
        max_lines = int(cfg["toolbox"]["compact_max_lines"])
        max_chars = int(cfg["toolbox"]["compact_max_chars"])
        stdout = _truncate_compact(stdout, max_lines, max_chars, name)
        stderr = _truncate_compact(stderr, max_lines // 2, max_chars // 2, f"{name}_err")

    return {
        "name": name,
        "returncode": proc.returncode,
        "status": entry["status"],
        "stdout": stdout,
        "stderr": stderr,
    }


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="toolbox.py", description="Single-entry router for agy-harness scripts")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("list", help="List active scripts in toolbox")
    sub.add_parser("sync", help="Rebuild registry.json from scripts")

    p_desc = sub.add_parser("describe", help="Show metadata for one script")
    p_desc.add_argument("name")

    p_exec = sub.add_parser("exec", help="Execute a registered script")
    p_exec.add_argument("name")
    p_exec.add_argument("--mode", choices=["compact", "full"], default="compact")
    p_exec.add_argument("args", nargs=argparse.REMAINDER)

    ns = parser.parse_args(argv)
    if ns.command == "sync":
        reg = sync_registry()
        print(json.dumps(reg, ensure_ascii=False, indent=2))
        return 0
    if ns.command == "list":
        reg = load_registry()
        if not reg.get("tools"):
            reg = sync_registry()
        for name, meta in sorted(reg["tools"].items()):
            print(
                f"{name} | {meta.get('scope')} | {meta.get('status')} | "
                f"ro={meta.get('read_only')} | {meta.get('description', '')}"
            )
        return 0
    if ns.command == "describe":
        reg = load_registry()
        meta = reg.get("tools", {}).get(ns.name)
        if not meta:
            print(f"Tool not found: {ns.name}", file=sys.stderr)
            return 1
        print(json.dumps(meta, ensure_ascii=False, indent=2))
        return 0
    if ns.command == "exec":
        extra = list(ns.args)
        if extra and extra[0] == "--":
            extra = extra[1:]
        try:
            res = exec_tool(ns.name, extra, mode=ns.mode)
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        if res["stdout"]:
            print(res["stdout"], end="" if res["stdout"].endswith("\n") else "\n")
        if res["stderr"]:
            print(res["stderr"], file=sys.stderr, end="" if res["stderr"].endswith("\n") else "\n")
        return int(res["returncode"])
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
