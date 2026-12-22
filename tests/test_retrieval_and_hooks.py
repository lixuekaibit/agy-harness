from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path

from hooks.on_stop import handle_stop
from hooks.pre_invocation import handle_pre_invocation
from hooks.pre_tool_circuit_breaker import handle_pre_tool_use
from hooks.session_start import handle_session_start
from scripts.paths import pending_slices_dir, telemetry_jsonl_path
from scripts.store import apply_mutation, load_store


class RetrievalAndHooksTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._old_env = os.environ.get("AGY_HARNESS_DATA")
        os.environ["AGY_HARNESS_DATA"] = str(Path(self._tmp.name) / "data")
        self.workspace = Path(self._tmp.name) / "my-swift-app"
        self.workspace.mkdir(parents=True)
        (self.workspace / "Package.swift").write_text("// swift-tools-version:5.9\n", encoding="utf-8")
        self.artifact_dir = Path(self._tmp.name) / "artifacts"
        self.artifact_dir.mkdir(parents=True)

    def tearDown(self) -> None:
        if self._old_env is None:
            os.environ.pop("AGY_HARNESS_DATA", None)
        else:
            os.environ["AGY_HARNESS_DATA"] = self._old_env
        self._tmp.cleanup()

    def test_session_start_and_pre_invocation_scope_precedence(self) -> None:
        # Global and repo share the same slot_key: repo must win, never inject both!
        apply_mutation(
            "ADD",
            {
                "scope": "global",
                "slot_key": "pkg_manager",
                "cue": "安装依赖或运行测试",
                "action": "优先使用 pnpm",
            },
        )
        apply_mutation(
            "ADD",
            {
                "scope": "repo:my-swift-app",
                "slot_key": "pkg_manager",
                "cue": "安装依赖或运行测试",
                "action": "本仓库使用 yarn",
                "category": "invariant",
            },
        )
        apply_mutation(
            "ADD",
            {
                "scope": "lang:swift",
                "slot_key": "swift_build_diag",
                "cue": "Swift 编译或单测报错",
                "action": "先跑 swift test --filter 定位单个失败用例",
            },
        )

        # 1. SessionStart injects repo-level invariant only (cache-friendly) with user_markdown badge.
        ss_out = handle_session_start(
            {
                "conversationId": "conv-1",
                "cwd": str(self.workspace),
                "artifactDirectoryPath": str(self.artifact_dir),
            }
        )
        self.assertIn("injectSteps", ss_out)
        sys_msg = ss_out["injectSteps"][0]["systemMessage"]
        self.assertIn("EXP-002", sys_msg["systemMessage"])
        self.assertNotIn("EXP-001", sys_msg["systemMessage"])
        self.assertIn("EXP-002", sys_msg["metadata"]["user_markdown"])

        # 2. PreInvocation skips when invocationNum > 0.
        skip_out = handle_pre_invocation(
            {
                "conversationId": "conv-1",
                "cwd": str(self.workspace),
                "artifactDirectoryPath": str(self.artifact_dir),
                "invocationNum": 1,
                "initialNumSteps": 2,
                "lastUserInput": "Swift 编译报错了",
            }
        )
        self.assertEqual(skip_out, {})

        # 3. PreInvocation at invocationNum == 0 injects lang:swift match without repeating EXP-002.
        pi_out = handle_pre_invocation(
            {
                "conversationId": "conv-1",
                "cwd": str(self.workspace),
                "artifactDirectoryPath": str(self.artifact_dir),
                "invocationNum": 0,
                "initialNumSteps": 0,
                "lastUserInput": "不要再用全量编译了，Swift 编译报错请帮我修",
            }
        )
        self.assertIn("injectSteps", pi_out)
        pi_text = pi_out["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("EXP-003", pi_text)
        self.assertNotIn("EXP-002", pi_text)

        # 4. Same turn bucket deduplicates repeated invocationNum == 0 calls.
        dup_out = handle_pre_invocation(
            {
                "conversationId": "conv-1",
                "cwd": str(self.workspace),
                "artifactDirectoryPath": str(self.artifact_dir),
                "invocationNum": 0,
                "initialNumSteps": 0,
                "lastUserInput": "Swift 编译报错请帮我修",
            }
        )
        self.assertEqual(dup_out, {})

    def test_circuit_breaker_and_stop_telemetry(self) -> None:
        apply_mutation(
            "ADD",
            {
                "scope": "repo:my-swift-app",
                "slot_key": "build_cmd",
                "cue": "构建失败",
                "action": "改用 swift test",
                "anti_pattern": "xcodebuild",
                "category": "invariant",
            },
        )
        handle_session_start(
            {
                "conversationId": "conv-2",
                "cwd": str(self.workspace),
                "artifactDirectoryPath": str(self.artifact_dir),
            }
        )

        transcript = Path(self._tmp.name) / "transcript.jsonl"
        lines = [
            {"index": 0, "type": "USER_INPUT", "text": "run build"},
            {"index": 1, "type": "GENERIC", "tool": "run_command", "args": {"CommandLine": "xcodebuild test"}, "status": "ERROR", "error": "exit 65"},
            {"index": 2, "type": "GENERIC", "tool": "run_command", "args": {"CommandLine": "xcodebuild test"}, "status": "ERROR", "error": "exit 65"},
            {"index": 3, "type": "GENERIC", "tool": "run_command", "args": {"CommandLine": "xcodebuild test"}, "status": "ERROR", "error": "exit 65"},
        ]
        transcript.write_text("\n".join(json.dumps(l) for l in lines) + "\n", encoding="utf-8")

        # Circuit breaker trips on 3rd identical consecutive failure.
        cb = handle_pre_tool_use(
            {
                "toolCall": {"name": "run_command", "args": {"CommandLine": "xcodebuild test"}},
                "transcriptPath": str(transcript),
            }
        )
        self.assertEqual(cb["decision"], "ask")
        self.assertIn("已连续失败 3 次", cb["reason"])

        # Different command passes freely.
        cb_ok = handle_pre_tool_use(
            {
                "toolCall": {"name": "run_command", "args": {"CommandLine": "swift test"}},
                "transcriptPath": str(transcript),
            }
        )
        self.assertEqual(cb_ok["decision"], "allow")

        # Stop writes telemetry, records regression on EXP-001, and saves compact anomaly slice.
        stop_out = handle_stop(
            {
                "conversationId": "conv-2",
                "cwd": str(self.workspace),
                "artifactDirectoryPath": str(self.artifact_dir),
                "transcriptPath": str(transcript),
                "terminationReason": "NO_TOOL_CALL",
            }
        )
        self.assertEqual(stop_out, {"decision": "stop"})
        self.assertTrue(telemetry_jsonl_path().exists())
        slices = list(pending_slices_dir().glob("*.json"))
        self.assertEqual(len(slices), 1)
        exp1 = load_store()["items"][0]
        self.assertEqual(exp1["stats"]["regressions"], 1)

    def test_real_agy_cli_transcript_format_parsing_and_circuit_breaker(self) -> None:
        from scripts.transcript_analyzer import analyze_transcript

        transcript = Path(self._tmp.name) / "real_transcript.jsonl"
        lines = [
            {"step_index": "0", "type": "USER_INPUT", "status": "DONE", "content": "run tests"},
            {
                "step_index": "1",
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "tool_calls": [
                    {"name": "read_file", "args": {"Path": '"/tmp/foo.swift"'}},
                    {"name": "run_command", "args": {"CommandLine": '"swift test"'}},
                ],
            },
            {
                "step_index": "2",
                "type": "GENERIC",
                "status": "DONE",
                "content": "Created At: 2026-12-23T04:00:00+08:00\nCompleted At: 2026-12-23T04:00:01+08:00\nShowing lines 1-5 of 5\nimport Foundation",
            },
            {
                "step_index": "3",
                "type": "GENERIC",
                "status": "DONE",
                "exit_code": 2,
                "content": "Created At: 2026-12-23T04:00:01+08:00\nCompleted At: 2026-12-23T04:00:02+08:00\nCommand exited with code 2.\nOperation not permitted",
            },
            {
                "step_index": "4",
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "tool_calls": [{"name": "run_command", "args": {"CommandLine": '"swift test"'}}],
            },
            {
                "step_index": "5",
                "type": "GENERIC",
                "status": "DONE",
                "exit_code": "2",
                "content": "Created At: 2026-12-23T04:00:03+08:00\nCompleted At: 2026-12-23T04:00:04+08:00\nCommand exited with code 2.\nOperation not permitted",
            },
            {
                "step_index": "6",
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "tool_calls": [{"name": "run_command", "args": {"CommandLine": '"swift test"'}}],
            },
            {
                "step_index": "7",
                "type": "GENERIC",
                "status": "DONE",
                "exit_code": 1,
                "content": "Created At: 2026-12-23T04:00:05+08:00\nCompleted At: 2026-12-23T04:00:06+08:00\nCommand exited with code 1.\nBuild failed",
            },
        ]
        transcript.write_text("\n".join(json.dumps(l) for l in lines) + "\n", encoding="utf-8")

        metrics = analyze_transcript(str(transcript))
        self.assertEqual(metrics["tool_calls"], 4)
        self.assertEqual(metrics["tool_errors"], 3)
        self.assertGreater(metrics["tool_return_bytes"], 0)
        self.assertEqual(metrics["error_tools"], ["run_command"])
        self.assertTrue(any("Operation not permitted" in s["error"] for s in metrics["error_slices"]))

        cb = handle_pre_tool_use(
            {
                "toolCall": {"name": "run_command", "args": {"CommandLine": "swift test"}},
                "transcriptPath": str(transcript),
            }
        )
        self.assertEqual(cb["decision"], "ask")
        self.assertIn("已连续失败 3 次", cb["reason"])

        # Appending a successful run_command resets consecutive failure streak.
        lines.extend(
            [
                {
                    "step_index": "8",
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "tool_calls": [{"name": "run_command", "args": {"CommandLine": '"swift test"'}}],
                },
                {
                    "step_index": "9",
                    "type": "GENERIC",
                    "status": "DONE",
                    "exit_code": 0,
                    "content": "Command exited with code 0.\nAll tests passed",
                },
            ]
        )
        transcript.write_text("\n".join(json.dumps(l) for l in lines) + "\n", encoding="utf-8")
        cb_reset = handle_pre_tool_use(
            {
                "toolCall": {"name": "run_command", "args": {"CommandLine": "swift test"}},
                "transcriptPath": str(transcript),
            }
        )
        self.assertEqual(cb_reset["decision"], "allow")

        stop_out = handle_stop(
            {
                "conversationId": "conv-real",
                "cwd": str(self.workspace),
                "artifactDirectoryPath": str(self.artifact_dir),
                "transcriptPath": str(transcript),
                "terminationReason": "NO_TOOL_CALL",
            }
        )
        self.assertEqual(stop_out, {"decision": "stop"})
        slices = list(pending_slices_dir().glob("*conv-real*.json"))
        self.assertEqual(len(slices), 1)

    def test_hook_scripts_subprocess_stdio(self) -> None:
        import subprocess
        import sys

        plugin_root = Path(__file__).resolve().parent.parent
        env = dict(os.environ)
        env["AGY_HARNESS_DATA"] = os.environ["AGY_HARNESS_DATA"]

        cases = [
            ("./hooks/session_start.py", {"conversationId": "c-sub", "cwd": str(self.workspace)}),
            (
                "./hooks/pre_invocation.py",
                {"conversationId": "c-sub", "cwd": str(self.workspace), "invocationNum": 0, "initialNumSteps": 0, "lastUserInput": "hello"},
            ),
            (
                "./hooks/pre_tool_circuit_breaker.py",
                {"toolCall": {"name": "run_command", "args": {"CommandLine": "echo hi"}}},
            ),
            (
                "./hooks/on_stop.py",
                {"conversationId": "c-sub", "cwd": str(self.workspace), "terminationReason": "NO_TOOL_CALL"},
            ),
        ]
        for rel_script, payload in cases:
            proc = subprocess.run(
                [sys.executable, rel_script],
                cwd=str(plugin_root),
                input=json.dumps(payload),
                capture_output=True,
                text=True,
                env=env,
                timeout=5,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=f"{rel_script} stderr={proc.stderr}")
            parsed = json.loads(proc.stdout)
            self.assertIsInstance(parsed, dict)


if __name__ == "__main__":
    unittest.main()
