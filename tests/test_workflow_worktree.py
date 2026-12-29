from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from hooks.on_stop import handle_stop
from hooks.pre_invocation import handle_pre_invocation
from hooks.session_start import handle_session_start
from scripts.config import load_config, save_config
from scripts.paths import (
    pending_slices_dir,
    telemetry_jsonl_path,
    worktree_backups_dir,
    worktree_registry_path,
)
from scripts.skills_opt import inspect_plugin_skills
from scripts.transcript_analyzer import analyze_transcript
from scripts.workflow_cli import (
    format_workflow_anchor,
    list_harness_worktrees,
    schedule_work_packages,
    set_workflow_stage,
    wt_create,
    wt_diff,
    wt_finish,
    wt_merge_child,
    wt_prune,
    wt_status,
    wt_verify,
)


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        check=True,
    )


class WorkflowWorktreeTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.data_dir = self.base / "data"
        self.artifact_dir = self.base / "artifact"
        self.repo = self.base / "demo-repo"
        self.repo.mkdir()
        self._prev_env = os.environ.get("AGY_HARNESS_DATA")
        os.environ["AGY_HARNESS_DATA"] = str(self.data_dir)

        _git(self.repo, "init", "-b", "main")
        _git(self.repo, "config", "user.email", "test@example.com")
        _git(self.repo, "config", "user.name", "Test User")
        (self.repo / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
        (self.repo / "README.md").write_text("# Demo\n", encoding="utf-8")
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-m", "initial commit")

    def tearDown(self) -> None:
        if self._prev_env is None:
            os.environ.pop("AGY_HARNESS_DATA", None)
        else:
            os.environ["AGY_HARNESS_DATA"] = self._prev_env
        self._tmp.cleanup()

    def test_wt_create_exclude_baseline_no_nesting_and_cap(self) -> None:
        res = wt_create(
            cwd=str(self.repo),
            task="feat-alpha",
            conv_id="conv-1",
            artifact_dir=str(self.artifact_dir),
            baseline_cmd="python3 -c 'import app; assert app.add(1, 2) == 3'",
        )
        self.assertTrue(res["created"])
        wt_path = Path(res["worktree_path"])
        self.assertTrue(wt_path.is_dir())
        self.assertEqual(wt_path.parent.name, ".worktrees")
        # Tracked .gitignore must remain untouched; .git/info/exclude handles ignore.
        self.assertFalse((self.repo / ".gitignore").exists())
        exclude_txt = (self.repo / ".git" / "info" / "exclude").read_text(encoding="utf-8")
        self.assertIn(".worktrees/", exclude_txt)
        # Main repo stays completely clean.
        self.assertEqual(_git(self.repo, "status", "--porcelain").stdout.strip(), "")

        # Failing baseline auto-rolls back without leaking worktree or branch.
        fail_res = wt_create(
            cwd=str(self.repo),
            task="feat-bad-base",
            conv_id="conv-1",
            artifact_dir=str(self.artifact_dir),
            baseline_cmd="python3 -c 'raise SystemExit(1)'",
        )
        self.assertFalse(fail_res["created"])
        self.assertTrue(fail_res["rolled_back"])
        self.assertFalse((self.repo / ".worktrees" / "feat-bad-base").exists())

        # Running wt-create from INSIDE an existing worktree resolves main root (no nesting!).
        nested_check = wt_create(
            cwd=str(wt_path),
            task="feat-beta",
            conv_id="conv-2",
            artifact_dir=str(self.artifact_dir),
        )
        self.assertTrue(nested_check["created"])
        wt_beta = Path(nested_check["worktree_path"])
        self.assertEqual(wt_beta.parent, (self.repo / ".worktrees").resolve())
        self.assertFalse((wt_path / ".worktrees").exists())

        # Enforce max_active_worktrees cap.
        cfg = load_config()
        cfg["workflow"]["max_active_worktrees"] = 2
        save_config(cfg)
        with self.assertRaises(RuntimeError) as ctx:
            wt_create(cwd=str(self.repo), task="feat-gamma", conv_id="conv-3", artifact_dir=str(self.artifact_dir))
        self.assertIn("limit reached", str(ctx.exception))

    def test_wt_verify_fingerprint_invalidation_and_finish_modes(self) -> None:
        res = wt_create(
            cwd=str(self.repo),
            task="feat-calc",
            conv_id="conv-v",
            artifact_dir=str(self.artifact_dir),
        )
        wt_path = Path(res["worktree_path"])
        (wt_path / "app.py").write_text(
            "def add(a, b):\n    return a + b\n\ndef mul(a, b):\n    return a * b\n",
            encoding="utf-8",
        )
        _git(wt_path, "add", "app.py")
        _git(wt_path, "commit", "-m", "add mul")

        # Finish blocked before verification.
        with self.assertRaises(RuntimeError):
            wt_finish(cwd=str(self.repo), mode="merge", conv_id="conv-v", artifact_dir=str(self.artifact_dir))

        # Run verify inside worktree -> VALID.
        v = wt_verify(
            cwd=str(self.repo),
            cmd="python3 -c 'import app; assert app.mul(3, 4) == 12'",
            conv_id="conv-v",
            artifact_dir=str(self.artifact_dir),
        )
        self.assertTrue(v["passed"])
        st1 = wt_status(cwd=str(self.repo), conv_id="conv-v", artifact_dir=str(self.artifact_dir))
        self.assertEqual(st1["verify_status"], "VALID")

        # Compact diff works and includes mul.
        diff_info = wt_diff(cwd=str(self.repo), conv_id="conv-v", artifact_dir=str(self.artifact_dir))
        self.assertIn("def mul", diff_info["diff"])

        # Uncommitted edit AFTER verify immediately makes status STALE and blocks finish!
        (wt_path / "notes.tmp").write_text("untracked change\n", encoding="utf-8")
        st2 = wt_status(cwd=str(self.repo), conv_id="conv-v", artifact_dir=str(self.artifact_dir))
        self.assertEqual(st2["verify_status"], "STALE")
        with self.assertRaises(RuntimeError):
            wt_finish(cwd=str(self.repo), mode="merge", conv_id="conv-v", artifact_dir=str(self.artifact_dir))
        (wt_path / "notes.tmp").unlink()

        # Re-verify restores VALID.
        v2 = wt_verify(
            cwd=str(self.repo),
            cmd="python3 -c 'import app; assert app.mul(3, 4) == 12'",
            conv_id="conv-v",
            artifact_dir=str(self.artifact_dir),
        )
        self.assertTrue(v2["passed"])

        # PR mode drafts commands only (never pushes).
        pr_res = wt_finish(cwd=str(self.repo), mode="pr", conv_id="conv-v", artifact_dir=str(self.artifact_dir))
        self.assertEqual(pr_res["status"], "pr_draft_ready")
        self.assertTrue(any("git -C" in c and "push" in c for c in pr_res["commands_for_approval"]))

        # Merge preview without --confirm.
        prev = wt_finish(cwd=str(self.repo), mode="merge", conv_id="conv-v", artifact_dir=str(self.artifact_dir))
        self.assertEqual(prev["status"], "preview")
        self.assertTrue(wt_path.exists())

        # Merge with --confirm merges into main and removes worktree & branch.
        merged = wt_finish(
            cwd=str(self.repo),
            mode="merge",
            conv_id="conv-v",
            artifact_dir=str(self.artifact_dir),
            confirm=True,
        )
        self.assertEqual(merged["status"], "merged")
        self.assertFalse(wt_path.exists())
        self.assertIn("def mul", (self.repo / "app.py").read_text(encoding="utf-8"))

    def test_schedule_work_packages_and_tier2_child_merge(self) -> None:
        sched = schedule_work_packages(
            [
                {"id": "wp1", "files": ["auth.py", "config.py"]},
                {"id": "wp2", "files": ["billing.py", "config.py"]},
                {"id": "wp3", "files": ["ui.py"]},
            ]
        )
        # wp1 and wp3 stay parallel in batch 1; only overlapping wp2 serializes to batch 2!
        self.assertEqual(sched["batches"], [["wp1", "wp3"], ["wp2"]])
        self.assertEqual(len(sched["conflicts"]), 1)
        self.assertEqual(sched["conflicts"][0]["files"], ["config.py"])

        # Tier 2 parent + child worktree lifecycle.
        parent = wt_create(cwd=str(self.repo), task="feat-big", conv_id="conv-t2", artifact_dir=str(self.artifact_dir))
        child = wt_create(
            cwd=str(self.repo),
            task="feat-big-wp1",
            parent="feat-big",
            conv_id="conv-t2",
            artifact_dir=str(self.artifact_dir),
        )
        child_path = Path(child["worktree_path"])
        (child_path / "mod1.py").write_text("VALUE = 42\n", encoding="utf-8")
        _git(child_path, "add", "mod1.py")
        _git(child_path, "commit", "-m", "add mod1")

        # Parent cannot finish while unmerged child exists.
        with self.assertRaises(RuntimeError):
            wt_finish(cwd=str(self.repo), mode="merge", conv_id="conv-t2", artifact_dir=str(self.artifact_dir))

        wt_verify(
            cwd=str(self.repo),
            slug="feat-big-wp1",
            cmd="python3 -c 'import mod1; assert mod1.VALUE == 42'",
            conv_id="conv-t2",
            artifact_dir=str(self.artifact_dir),
        )
        m = wt_merge_child(
            cwd=str(self.repo),
            child_slug="feat-big-wp1",
            conv_id="conv-t2",
            artifact_dir=str(self.artifact_dir),
        )
        self.assertTrue(m["merged"])
        self.assertFalse(child_path.exists())
        self.assertTrue((Path(parent["worktree_path"]) / "mod1.py").exists())

    def test_leak_guard_never_deletes_fresh_or_dirty_and_saves_recovery_patch(self) -> None:
        # 1. Brand-new 0-commit worktree owned by conv-live MUST NOT be auto-deleted by conv-other!
        fresh = wt_create(cwd=str(self.repo), task="fresh-task", conv_id="conv-live", artifact_dir=str(self.artifact_dir))
        fresh_path = Path(fresh["worktree_path"])

        ss_out = handle_session_start(
            {"conversationId": "conv-other", "cwd": str(self.repo), "artifactDirectoryPath": str(self.artifact_dir)}
        )
        self.assertTrue(fresh_path.exists())
        self.assertEqual(ss_out, {})

        # 2. Dirty worktree is NEVER auto-deleted and triggers zero-token user_markdown warning.
        (fresh_path / "app.py").write_text("def add(a, b):\n    return a + b + 1\n", encoding="utf-8")
        ss_dirty = handle_session_start(
            {"conversationId": "conv-other-2", "cwd": str(self.repo), "artifactDirectoryPath": str(self.artifact_dir)}
        )
        self.assertTrue(fresh_path.exists())
        md = ss_dirty["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"]
        self.assertIn("遗留 worktree", md)
        self.assertIn("未提交改动", md)

        # 3. Expired + clean + merged worktree IS safely auto-cleaned on SessionStart.
        stale = wt_create(cwd=str(self.repo), task="stale-clean", conv_id="conv-old", artifact_dir=str(self.artifact_dir))
        stale_path = Path(stale["worktree_path"])
        reg = json.loads(worktree_registry_path().read_text(encoding="utf-8"))
        for k, v in reg["entries"].items():
            if v.get("slug") == "stale-clean":
                v["last_heartbeat_at"] = "2020-01-01T00:00:00Z"
        worktree_registry_path().write_text(json.dumps(reg, indent=2), encoding="utf-8")

        ss_clean = handle_session_start(
            {"conversationId": "conv-other-3", "cwd": str(self.repo), "artifactDirectoryPath": str(self.artifact_dir)}
        )
        self.assertFalse(stale_path.exists())
        self.assertTrue(fresh_path.exists())
        md2 = ss_clean["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"]
        self.assertIn("已安全回收 1 个过期 worktree", md2)

        # 4. Force prune saves recovery patch before deleting dirty worktree.
        with self.assertRaises(ValueError):
            wt_prune(cwd=str(self.repo), force=True, confirm=False)
        pr = wt_prune(cwd=str(self.repo), slug="fresh-task", force=True, confirm=True)
        self.assertIn("fresh-task", pr["removed"])
        self.assertFalse(fresh_path.exists())
        self.assertEqual(len(pr["backups"]), 1)
        patch_path = Path(pr["backups"][0])
        self.assertTrue(patch_path.is_file())
        self.assertIn("return a + b + 1", patch_path.read_text(encoding="utf-8"))
        self.assertTrue(patch_path.is_relative_to(worktree_backups_dir()))

    def test_pre_invocation_anchor_budget_and_stop_unverified_code_edit(self) -> None:
        # IDLE -> zero anchor bytes.
        idle = format_workflow_anchor("conv-a", str(self.artifact_dir))
        self.assertEqual(idle["text"], "")

        # Active worktree -> PreInvocation injects <=300B anchor.
        wt_create(cwd=str(self.repo), task="feat-anchor", conv_id="conv-a", artifact_dir=str(self.artifact_dir))
        pre_out = handle_pre_invocation(
            {
                "conversationId": "conv-a",
                "cwd": str(self.repo),
                "artifactDirectoryPath": str(self.artifact_dir),
                "invocationNum": 0,
                "initialNumSteps": 1,
                "lastUserInput": "继续实现",
            }
        )
        msg = pre_out["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("[harness-dev] stage=EXEC", msg)
        self.assertLessEqual(len(msg.encode("utf-8")), 300)

        # Stage DONE -> anchor disappears.
        set_workflow_stage(conv_id="conv-a", stage="DONE", artifact_dir=str(self.artifact_dir))
        self.assertEqual(format_workflow_anchor("conv-a", str(self.artifact_dir))["text"], "")

        # Unverified code edit detection: .py edit without test -> flagged; .md edit -> NOT flagged.
        t_code = self.base / "t_code.jsonl"
        t_code.write_text(
            "\n".join(
                json.dumps(x)
                for x in [
                    {"index": 0, "type": "USER_INPUT", "text": "fix bug"},
                    {"index": 1, "type": "GENERIC", "tool": "edit_file", "args": {"Path": "/repo/app.py"}, "status": "DONE", "output": "ok"},
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        m_code = analyze_transcript(str(t_code))
        self.assertTrue(m_code["trajectory"]["unverified_code_edit"])
        self.assertIn("unverified_code_edit", m_code["trajectory"]["flags"])

        # Stop logs unverified_code_edit in telemetry without flooding pending_slices.
        handle_stop(
            {
                "conversationId": "conv-stop",
                "cwd": str(self.repo),
                "artifactDirectoryPath": str(self.artifact_dir),
                "transcriptPath": str(t_code),
                "terminationReason": "NO_TOOL_CALL",
            }
        )
        tel_lines = telemetry_jsonl_path().read_text(encoding="utf-8").splitlines()
        last_rec = json.loads(tel_lines[-1])
        self.assertTrue(last_rec["unverified_code_edit"])
        self.assertEqual(list(pending_slices_dir().glob("*.json")), [])

        # Passing unittest after .py edit clears unverified_code_edit.
        t_ok = self.base / "t_ok.jsonl"
        t_ok.write_text(
            "\n".join(
                json.dumps(x)
                for x in [
                    {"index": 0, "type": "USER_INPUT", "text": "fix bug"},
                    {"index": 1, "type": "GENERIC", "tool": "edit_file", "args": {"Path": "/repo/app.py"}, "status": "DONE", "output": "ok"},
                    {"index": 2, "type": "GENERIC", "tool": "run_command", "args": {"CommandLine": "python3 -m unittest"}, "status": "DONE", "output": "OK"},
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        self.assertFalse(analyze_transcript(str(t_ok))["trajectory"]["unverified_code_edit"])

        # Pure README.md edit does NOT trigger unverified_code_edit.
        t_doc = self.base / "t_doc.jsonl"
        t_doc.write_text(
            "\n".join(
                json.dumps(x)
                for x in [
                    {"index": 0, "type": "USER_INPUT", "text": "update readme"},
                    {"index": 1, "type": "GENERIC", "tool": "edit_file", "args": {"Path": "/repo/README.md"}, "status": "DONE", "output": "ok"},
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        self.assertFalse(analyze_transcript(str(t_doc))["trajectory"]["unverified_code_edit"])

    def test_harness_dev_skill_frontmatter_and_index_budget(self) -> None:
        report = inspect_plugin_skills(run_self_tests=False)
        by_name = {s["name"]: s for s in report["skills"]}
        self.assertIn("harness-dev", by_name)
        hd = by_name["harness-dev"]
        self.assertTrue(hd["valid_frontmatter"])
        self.assertEqual(hd["advisories"], [])
        self.assertEqual(report["index_budget_advisory"], "")


if __name__ == "__main__":
    unittest.main()
