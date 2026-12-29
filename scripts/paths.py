from __future__ import annotations

import os
from pathlib import Path
from typing import Dict, List, Optional, Set

HEAVY_DIR_BLACKLIST: Set[str] = {
    ".git",
    "node_modules",
    ".venv",
    "venv",
    "__pycache__",
    "DerivedData",
    ".build",
    "target",
    "dist",
    "build",
    ".next",
    ".gradle",
    "Pods",
}

STACK_MARKERS: Dict[str, List[str]] = {
    "swift": ["Package.swift"],
    "python": ["pyproject.toml", "setup.py", "requirements.txt", "Pipfile"],
    "node": ["package.json"],
    "rust": ["Cargo.toml"],
    "go": ["go.mod"],
    "java": ["pom.xml", "build.gradle", "build.gradle.kts"],
}

STACK_SUFFIX_MARKERS: Dict[str, List[str]] = {
    "swift": [".xcodeproj", ".xcworkspace"],
}


def plugin_root() -> Path:
    env_root = os.environ.get("PLUGIN_ROOT", "").strip()
    if env_root:
        return Path(env_root).expanduser().resolve()
    return Path(__file__).resolve().parent.parent


def data_dir() -> Path:
    for var in ("AGY_HARNESS_DATA", "PLUGIN_DATA"):
        raw = os.environ.get(var, "").strip()
        if raw:
            p = Path(raw).expanduser().resolve()
            p.mkdir(parents=True, exist_ok=True)
            return p
    default_dir = Path.home() / ".gemini" / "antigravity-cli" / "plugin_data" / "agy-harness"
    default_dir.mkdir(parents=True, exist_ok=True)
    return default_dir


def experience_json_path() -> Path:
    return data_dir() / "experience.json"


def experience_md_path() -> Path:
    return data_dir() / "EXPERIENCE.md"


def config_json_path() -> Path:
    return data_dir() / "config.json"


def blacklist_json_path() -> Path:
    return data_dir() / "blacklist.json"


def telemetry_jsonl_path() -> Path:
    return data_dir() / "telemetry.jsonl"


def skill_stats_path() -> Path:
    return data_dir() / "skill_stats.json"


def skill_snapshots_dir() -> Path:
    p = data_dir() / "skill_snapshots"
    p.mkdir(parents=True, exist_ok=True)
    return p


def skills_dir() -> Path:
    return plugin_root() / "skills"


def proposals_dir() -> Path:
    p = data_dir() / "proposals"
    p.mkdir(parents=True, exist_ok=True)
    return p


def proposals_scripts_dir() -> Path:
    p = proposals_dir() / "scripts"
    p.mkdir(parents=True, exist_ok=True)
    return p


def snapshots_dir() -> Path:
    p = data_dir() / "snapshots"
    p.mkdir(parents=True, exist_ok=True)
    return p


def pending_slices_dir() -> Path:
    p = data_dir() / "pending_slices"
    p.mkdir(parents=True, exist_ok=True)
    return p


def toolbox_dir() -> Path:
    p = data_dir() / "toolbox"
    (p / "common").mkdir(parents=True, exist_ok=True)
    (p / "repos").mkdir(parents=True, exist_ok=True)
    (p / "archived").mkdir(parents=True, exist_ok=True)
    return p


def toolbox_registry_path() -> Path:
    return toolbox_dir() / "registry.json"


def worktree_registry_path() -> Path:
    return data_dir() / "worktree_registry.json"


def worktree_backups_dir() -> Path:
    p = data_dir() / "worktree_backups"
    p.mkdir(parents=True, exist_ok=True)
    return p


def workflow_dir(conversation_id: str, artifact_dir: Optional[str] = None) -> Path:
    safe_id = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in (conversation_id or "default"))
    if artifact_dir:
        wf = Path(artifact_dir).expanduser() / "workflow"
        try:
            wf.mkdir(parents=True, exist_ok=True)
            return wf
        except OSError:
            pass
    fallback = data_dir() / "workflows" / safe_id
    fallback.mkdir(parents=True, exist_ok=True)
    return fallback


def workflow_state_path(conversation_id: str, artifact_dir: Optional[str] = None) -> Path:
    return workflow_dir(conversation_id, artifact_dir) / "state.json"


def runtime_state_path(conversation_id: str, artifact_dir: Optional[str] = None) -> Path:
    safe_id = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in (conversation_id or "default"))
    if artifact_dir:
        scratch = Path(artifact_dir).expanduser() / "scratch"
        try:
            scratch.mkdir(parents=True, exist_ok=True)
            return scratch / f".agy_harness_state_{safe_id}.json"
        except OSError:
            pass
    fallback = data_dir() / "runtime_state"
    fallback.mkdir(parents=True, exist_ok=True)
    return fallback / f"state_{safe_id}.json"


def find_repo_root(cwd: Optional[str]) -> Optional[Path]:
    if not cwd:
        return None
    cur = Path(cwd).expanduser().resolve()
    if cur.is_file():
        cur = cur.parent
    for parent in [cur, *cur.parents]:
        if (parent / ".git").exists():
            return parent
    return cur


def detect_workspace_context(cwd: Optional[str]) -> Dict[str, object]:
    root = find_repo_root(cwd)
    if root is None or not root.exists():
        return {
            "repo_root": "",
            "repo_name": "",
            "is_git": False,
            "languages": [],
            "has_agy_fast": has_agy_fast_plugin(None),
        }

    is_git = (root / ".git").exists()
    languages: Set[str] = set()
    try:
        entries = list(root.iterdir())
    except OSError:
        entries = []

    names = {e.name for e in entries if e.name not in HEAVY_DIR_BLACKLIST}
    for lang, markers in STACK_MARKERS.items():
        if any(m in names for m in markers):
            languages.add(lang)
    for lang, suffixes in STACK_SUFFIX_MARKERS.items():
        if any(name.endswith(sfx) for name in names for sfx in suffixes):
            languages.add(lang)

    return {
        "repo_root": str(root),
        "repo_name": root.name,
        "is_git": is_git,
        "languages": sorted(languages),
        "has_agy_fast": has_agy_fast_plugin(root),
    }


def has_agy_fast_plugin(repo_root: Optional[Path]) -> bool:
    candidates = [Path.home() / ".gemini" / "config" / "plugins" / "agy-fast"]
    if repo_root is not None:
        candidates.append(repo_root / ".agents" / "plugins" / "agy-fast")
    return any(c.exists() for c in candidates)
