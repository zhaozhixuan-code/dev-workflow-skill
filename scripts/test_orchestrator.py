#!/usr/bin/env python3
"""Unit tests for orchestrator.py (no live Codex API calls)."""

from __future__ import annotations

import argparse
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import orchestrator  # noqa: E402


class OrchestratorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.project_root = self.root / "repo"
        self.project_root.mkdir(parents=True)
        self.db_path = self.root / "orchestrator.db"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_parse_and_update_tasks_markdown(self) -> None:
        md = (
            "# Tasks\n\n"
            "## 1. Backend\n"
            "- [ ] 1.1 Create DTO\n"
            "- [x] 1.2 Add mapper\n"
            "## 2. Verification\n"
            "- [ ] Unnumbered check\n"
        )
        parsed = orchestrator.parse_tasks_markdown(md)
        self.assertEqual(len(parsed), 3)
        self.assertEqual(parsed[0]["task_key"], "1.1")
        self.assertEqual(parsed[0]["section"], "1. Backend")
        self.assertEqual(parsed[0]["checked"], 0)
        self.assertEqual(parsed[1]["task_key"], "1.2")
        self.assertEqual(parsed[1]["checked"], 1)
        self.assertEqual(parsed[2]["task_key"], "T1")

        tasks_file = self.project_root / "tasks.md"
        tasks_file.write_text(md, encoding="utf-8")
        toggled = orchestrator.update_tasks_markdown(tasks_file, mark_done={"1.1", "T1"})
        self.assertEqual(toggled, ["1.1", "T1"])
        updated = orchestrator.parse_tasks_markdown(tasks_file.read_text(encoding="utf-8"))
        self.assertTrue(all(item["checked"] == 1 for item in updated))

    def test_parse_structured_reply(self) -> None:
        reply = (
            "Implemented DTO.\n\n"
            "```json\n"
            "{\n"
            '  "status": "BLOCKED",\n'
            '  "summary": "Need invoice status enum confirmation",\n'
            '  "completed_tasks": ["1.1"],\n'
            '  "blocked_tasks": ["1.2"],\n'
            '  "blocker": "Missing enum value in spec",\n'
            '  "changed_files": ["order/Dto.java"],\n'
            '  "verification": "Static check only"\n'
            "}\n"
            "```\n"
        )
        parsed = orchestrator.parse_structured_reply(reply, exit_code=0)
        self.assertEqual(parsed["status"], "BLOCKED")
        self.assertEqual(parsed["completed_tasks"], ["1.1"])
        self.assertEqual(parsed["blocked_tasks"], ["1.2"])
        self.assertEqual(parsed["blocker"], "Missing enum value in spec")

    def test_dispatch_resume_and_blocker_lifecycle(self) -> None:
        orchestrator.cmd_init_change(
            argparse.Namespace(
                db=str(self.db_path),
                project_root=str(self.project_root),
                change_id="feat-export",
                title="Order Export",
                goal="Export orders safely",
                force=False,
            )
        )
        tasks_file = self.project_root / "openspec" / "changes" / "feat-export" / "tasks.md"
        tasks_file.write_text(
            "# Tasks\n\n## 1. Core\n- [ ] 1.1 Build service\n- [ ] 1.2 Add controller\n",
            encoding="utf-8",
        )

        # Turn 1: mocked Codex starts new thread and reports BLOCKED after completing 1.1
        def fake_exec_turn1(**kwargs):
            if kwargs.get("on_thread_started"):
                kwargs["on_thread_started"]("thread-uuid-001")
            return {
                "thread_id": "thread-uuid-001",
                "exit_code": 0,
                "timed_out": False,
                "reply_text": (
                    "```json\n"
                    '{"status":"BLOCKED","summary":"Need endpoint path","completed_tasks":["1.1"],'
                    '"blocked_tasks":["1.2"],"blocker":"Path undecided","changed_files":["S.java"],'
                    '"verification":"ok"}\n```'
                ),
                "usage": {"input_tokens": 100, "cached_input_tokens": 20, "output_tokens": 30, "reasoning_output_tokens": 5},
                "duration_ms": 1200,
                "raw_log_path": "log1.jsonl",
            }

        with (
            mock.patch.object(orchestrator, "find_codex_binary", return_value="codex.exe"),
            mock.patch.object(orchestrator, "execute_codex_cli", side_effect=fake_exec_turn1) as m_exec,
        ):
            res1 = orchestrator.cmd_dispatch(
                argparse.Namespace(
                    db=str(self.db_path),
                    project_root=str(self.project_root),
                    change_id="feat-export",
                    task_scope="1.1,1.2",
                    purpose="Implement export service and controller",
                    instruction="Start 1.1 and 1.2",
                    instruction_file=None,
                    model="example-model",
                    sandbox="workspace-write",
                    approval="never",
                    worktree=False,
                    ephemeral=False,
                    new_session=False,
                    no_auto_sync_tasks=False,
                    timeout=60,
                    codex_bin=None,
                )
            )
            self.assertIsNone(m_exec.call_args.kwargs["resume_thread_id"])

        self.assertEqual(res1["codex_thread_id"], "thread-uuid-001")
        self.assertEqual(res1["binding_status"], "blocked")
        self.assertEqual(res1["toggled_tasks"], ["1.1"])

        # Turn 2: resolve-blocker automatically resumes thread-uuid-001 and finishes 1.2
        def fake_exec_turn2(**kwargs):
            return {
                "thread_id": "thread-uuid-001",
                "exit_code": 0,
                "timed_out": False,
                "reply_text": (
                    "```json\n"
                    '{"status":"DONE","summary":"Finished 1.2","completed_tasks":["1.2"],'
                    '"blocked_tasks":[],"blocker":null,"changed_files":["C.java"],'
                    '"verification":"unit checked"}\n```'
                ),
                "usage": {"input_tokens": 80, "cached_input_tokens": 40, "output_tokens": 20, "reasoning_output_tokens": 0},
                "duration_ms": 900,
                "raw_log_path": "log2.jsonl",
            }

        with (
            mock.patch.object(orchestrator, "find_codex_binary", return_value="codex.exe"),
            mock.patch.object(orchestrator, "execute_codex_cli", side_effect=fake_exec_turn2) as m_exec2,
        ):
            res2 = orchestrator.cmd_resolve_blocker(
                argparse.Namespace(
                    db=str(self.db_path),
                    project_root=str(self.project_root),
                    change_id="feat-export",
                    task_scope="1.1,1.2",
                    resolution="Use /api/export",
                    dispatch=True,
                    model="example-model",
                    sandbox="workspace-write",
                    approval="never",
                    timeout=60,
                    codex_bin=None,
                )
            )
            self.assertEqual(m_exec2.call_args.kwargs["resume_thread_id"], "thread-uuid-001")

        self.assertEqual(res2["run_mode"], "resume")
        self.assertEqual(res2["binding_status"], "completed")
        self.assertEqual(res2["toggled_tasks"], ["1.2"])

        snap = orchestrator.cmd_console_snapshot(argparse.Namespace(db=str(self.db_path), limit=20))
        self.assertEqual(len(snap["bindings"]), 1)
        self.assertEqual(snap["bindings"][0]["total_tasks"], 2)
        self.assertEqual(snap["bindings"][0]["done_tasks"], 2)
        self.assertEqual(snap["bindings"][0]["total_runs"], 2)
        self.assertEqual(len(snap["active_blockers"]), 0)

        status_by_tid = orchestrator.cmd_status(
            argparse.Namespace(
                db=str(self.db_path),
                project_root=None,
                change_id=None,
                thread_id="thread-uuid-001",
            )
        )
        self.assertEqual(status_by_tid["bindings"][0]["purpose"], "Implement export service and controller")
        self.assertEqual(len(status_by_tid["tasks"]), 2)

    def test_resume_passes_sandbox_mode_override(self) -> None:
        recorded_cmds: list[list[str]] = []

        class FakeProc:
            def __init__(self) -> None:
                self.stdout = iter([
                    '{"type":"thread.started","thread_id":"tid-xyz"}\n',
                    '{"type":"item.completed","item":{"type":"agent_message","text":"```json\\n{\\"status\\":\\"DONE\\",\\"summary\\":\\"ok\\"}\\n```"}}\n',
                ])

            def wait(self, timeout=None):
                return 0

        def fake_popen(cmd, **kwargs):
            recorded_cmds.append(cmd)
            return FakeProc()

        with mock.patch.object(orchestrator.subprocess, "Popen", side_effect=fake_popen):
            orchestrator.execute_codex_cli(
                codex_bin="codex.exe",
                project_root=str(self.project_root),
                model="",
                sandbox_mode="workspace-write",
                approval_policy="never",
                prompt="hi",
                resume_thread_id="tid-xyz",
                worktree=False,
                ephemeral=False,
                timeout_sec=30,
                raw_log_path=self.root / "log.jsonl",
            )

        self.assertEqual(len(recorded_cmds), 1)
        cmd = recorded_cmds[0]
        self.assertIn("resume", cmd)
        self.assertNotIn("-m", cmd)
        self.assertIn('sandbox_mode="workspace-write"', cmd)

    def test_cli_db_and_json_flags_before_and_after_subcommand(self) -> None:
        p1 = orchestrator.build_parser().parse_args(["--db", "a.db", "--json", "init-db"])
        self.assertEqual(p1.db_post or p1.db_pre, "a.db")
        self.assertTrue(p1.json_post or p1.json_pre)

        p2 = orchestrator.build_parser().parse_args(["init-db", "--db", "b.db", "--json"])
        self.assertEqual(p2.db_post or p2.db_pre, "b.db")
        self.assertTrue(p2.json_post or p2.json_pre)


if __name__ == "__main__":
    unittest.main()
