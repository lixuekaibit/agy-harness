from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from scripts.config import load_config, save_config
from scripts.paths import experience_md_path
from scripts.proposals import detect_cross_repo_candidates
from scripts.store import (
    apply_mutation,
    load_store,
    record_injection_outcomes,
    remove_experience,
    restore_experience,
    rollback,
)


class StoreAndConflictTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._old_env = os.environ.get("AGY_HARNESS_DATA")
        os.environ["AGY_HARNESS_DATA"] = self._tmp.name

    def tearDown(self) -> None:
        if self._old_env is None:
            os.environ.pop("AGY_HARNESS_DATA", None)
        else:
            os.environ["AGY_HARNESS_DATA"] = self._old_env
        self._tmp.cleanup()

    def test_add_and_slot_uniqueness_conflict(self) -> None:
        r1 = apply_mutation(
            "ADD",
            {
                "scope": "repo:web-app",
                "slot_key": "pkg_manager",
                "cue": "安装依赖或运行测试",
                "action": "统一使用 npm test",
                "category": "tool_guidance",
            },
        )
        self.assertEqual(r1["created_id"], "EXP-001")
        self.assertTrue(experience_md_path().exists())

        with self.assertRaises(ValueError) as ctx:
            apply_mutation(
                "ADD",
                {
                    "scope": "repo:web-app",
                    "slot_key": "pkg_manager",
                    "cue": "运行测试",
                    "action": "统一使用 pnpm test",
                },
            )
        self.assertIn("Slot conflict", str(ctx.exception))

    def test_supersede_merge_and_scope_split(self) -> None:
        apply_mutation(
            "ADD",
            {
                "scope": "repo:web-app",
                "slot_key": "pkg_manager",
                "cue": "运行前端测试",
                "action": "使用 npm test",
            },
        )
        sup = apply_mutation(
            "SUPERSEDE",
            {
                "scope": "repo:web-app",
                "slot_key": "pkg_manager",
                "cue": "运行前端测试或安装依赖",
                "action": "使用 pnpm test",
                "anti_pattern": "使用 npm",
            },
        )
        self.assertEqual(sup["superseded_id"], "EXP-001")
        self.assertEqual(sup["created_id"], "EXP-002")

        merged = apply_mutation(
            "MERGE",
            {"evidence": "conv-201 报错从 3 次降为 0 次"},
            target_id="EXP-002",
        )
        self.assertEqual(merged["updated_id"], "EXP-002")

        split = apply_mutation(
            "SCOPE_SPLIT",
            {
                "scope": "repo:web-app",
                "slot_key": "pkg_manager_ci",
                "cue": "CI 正式构建锁文件校验",
                "action": "使用 pnpm install --frozen-lockfile",
            },
            target_id="EXP-002",
            split_update={"cue": "本地开发日常测试", "slot_key": "pkg_manager_local"},
        )
        self.assertEqual(split["updated_id"], "EXP-002")
        self.assertEqual(split["created_id"], "EXP-003")

        items = {x["id"]: x for x in load_store()["items"]}
        self.assertEqual(items["EXP-001"]["status"], "superseded")
        self.assertEqual(items["EXP-002"]["status"], "active")
        self.assertEqual(items["EXP-003"]["status"], "active")

    def test_length_limit_validation(self) -> None:
        with self.assertRaises(ValueError):
            apply_mutation(
                "ADD",
                {
                    "scope": "global",
                    "slot_key": "too_long",
                    "cue": "x" * 100,
                    "action": "short action",
                },
            )

    def test_remove_blacklist_restore_and_purge(self) -> None:
        apply_mutation(
            "ADD",
            {
                "scope": "repo:demo",
                "slot_key": "pkg_manager",
                "cue": "运行测试",
                "action": "使用 npm test",
            },
        )
        apply_mutation(
            "SUPERSEDE",
            {
                "scope": "repo:demo",
                "slot_key": "pkg_manager",
                "cue": "运行测试",
                "action": "使用 pnpm test",
            },
        )
        rem = remove_experience("EXP-002", restore_superseded=True)
        self.assertEqual(rem["restored_superseded"], "EXP-001")

        # Anti-resurrection blacklist blocks re-adding removed rule.
        with self.assertRaises(ValueError) as ctx:
            apply_mutation(
                "SUPERSEDE",
                {
                    "scope": "repo:demo",
                    "slot_key": "pkg_manager",
                    "cue": "运行测试",
                    "action": "使用 pnpm test",
                },
            )
        self.assertIn("blacklist", str(ctx.exception))

        # Remove EXP-001 so slot opens, then restore EXP-002.
        remove_experience("EXP-001")
        restored = restore_experience("EXP-002")
        self.assertEqual(restored["status"], "active")

        # Hard purge removes record completely.
        remove_experience("EXP-002", purge=True)
        ids = [x["id"] for x in load_store()["items"]]
        self.assertNotIn("EXP-002", ids)

    def test_capacity_eviction_and_rollback(self) -> None:
        cfg = load_config()
        cfg["limits"]["max_active_per_scope"]["global"] = 2
        save_config(cfg)

        apply_mutation("ADD", {"scope": "global", "slot_key": "s1", "cue": "c1", "action": "a1"})
        apply_mutation("ADD", {"scope": "global", "slot_key": "s2", "cue": "c2", "action": "a2"})
        res3 = apply_mutation("ADD", {"scope": "global", "slot_key": "s3", "cue": "c3", "action": "a3"})
        self.assertEqual(len(res3["archived_ids"]), 1)

        rb = rollback()
        self.assertEqual(rb["active_count"], 2)

    def test_cross_repo_promotion(self) -> None:
        apply_mutation("ADD", {"scope": "repo:proj-a", "slot_key": "swift_test", "cue": "swift test", "action": "run swift test"})
        apply_mutation("ADD", {"scope": "repo:proj-b", "slot_key": "swift_test", "cue": "swift test", "action": "run swift test"})
        cands = detect_cross_repo_candidates()
        self.assertEqual(len(cands), 1)
        self.assertEqual(cands[0]["slot_key"], "swift_test")

        res = apply_mutation(
            "PROMOTE_SCOPE",
            {
                "scope": "lang:swift",
                "slot_key": "swift_test",
                "cue": "Swift 项目运行单测",
                "action": "优先在沙箱内跑纯逻辑 swift test",
                "source_ids": cands[0]["source_ids"],
            },
        )
        self.assertEqual(len(res["superseded_ids"]), 2)

    def test_consecutive_regressions_auto_demote(self) -> None:
        apply_mutation("ADD", {"scope": "global", "slot_key": "s_reg", "cue": "c", "action": "a"})
        r1 = record_injection_outcomes(["EXP-001"], had_matching_regression={"EXP-001": True})
        self.assertEqual(r1["demoted"], [])
        r2 = record_injection_outcomes(["EXP-001"], had_matching_regression={"EXP-001": True})
        self.assertEqual(r2["demoted"], ["EXP-001"])
        item = load_store()["items"][0]
        self.assertEqual(item["status"], "needs_review")


if __name__ == "__main__":
    unittest.main()
