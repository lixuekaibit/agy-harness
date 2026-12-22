from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout

from scripts import exp_cli
from scripts.proposals import create_proposal
from scripts.store import apply_mutation


class ExpCliTests(unittest.TestCase):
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

    def _run_cli(self, args: list[str]) -> tuple[int, str]:
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = exp_cli.main(args)
        return code, buf.getvalue()

    def test_list_filters_show_remove_restore_and_health(self) -> None:
        apply_mutation(
            "ADD",
            {
                "scope": "global",
                "slot_key": "git_diff",
                "cue": "推送或提交前",
                "action": "先展示本地 diff",
            },
        )
        apply_mutation(
            "ADD",
            {
                "scope": "repo:alpha",
                "slot_key": "pkg_manager",
                "cue": "安装依赖",
                "action": "使用 pnpm",
            },
        )

        code, out = self._run_cli(["list", "--group-by", "scope"])
        self.assertEqual(code, 0)
        self.assertIn("[repo:alpha]", out)
        self.assertIn("[global]", out)

        code, out = self._run_cli(["list", "--repo", "alpha", "--since", "7d", "--json"])
        self.assertEqual(code, 0)
        parsed = json.loads(out)
        self.assertEqual(len(parsed), 1)
        self.assertEqual(parsed[0]["id"], "EXP-002")

        code, out = self._run_cli(["show", "EXP-002"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["slot_key"], "pkg_manager")

        code, out = self._run_cli(["remove", "EXP-002"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["mode"], "soft_remove")

        code, out = self._run_cli(["list", "--repo", "alpha", "--json"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out), [])

        code, out = self._run_cli(["restore", "EXP-002"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["status"], "active")

        # Proposals workflow via CLI
        prop = create_proposal(
            "ADD",
            {"scope": "lang:python", "slot_key": "test_cmd", "cue": "运行 Python 测试", "action": "使用 pytest -q"},
        )["proposal"]
        code, out = self._run_cli(["proposals", "list"])
        self.assertEqual(code, 0)
        self.assertEqual(len(json.loads(out)), 1)

        code, out = self._run_cli(["proposals", "apply", prop["proposal_id"]])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["created_id"], "EXP-003")

        code, out = self._run_cli(["health"])
        self.assertEqual(code, 0)
        health = json.loads(out)
        self.assertEqual(health["active_experiences"], 3)
        self.assertEqual(health["slot_conflicts"], {})


if __name__ == "__main__":
    unittest.main()
