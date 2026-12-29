"""Observable retrieval, expansion, context recovery, and hook behavior with isolated fake memories."""
import io
import json
import os
from pathlib import Path
import subprocess
import sys
from unittest.mock import patch

from test_core_regressions import IsolatedCore, core, hook
import mcp_server
import recall


class RetrievalWorkflowTests(IsolatedCore):
    def item(self, tail="Do not repeat the old migration."):
        return recall.snapshot({"id": "row", "kind": "episode", "text": "summary"}, {
            "id": "row", "summary": "summary", "episode": "long details " * 60 + tail,
            "timestamp": "2026-01-01", "embedding": [99], "api_key": "must not be copied"}, "v2/episode")

    def test_snapshot_expands_hidden_details_with_explicit_pagination(self):
        item = self.item()
        first = json.loads(recall.open_memory(item["ref"], limit=260))
        second = json.loads(recall.open_memory(item["ref"], offset=first["next_offset"], limit=12000))
        self.assertTrue(first["truncated"])
        self.assertIn("Do not repeat", second["text"])
        self.assertIsNone(second["next_offset"])
        self.assertNotIn("must not be copied", first["text"] + second["text"])
        self.assertEqual(first["source"], "v2/episode")
        self.assertEqual((core.STATE / "reads" / f"{item['ref']}.json").stat().st_mode & 0o777, 0o600)
        self.api.assert_not_called()

    def test_handles_cannot_read_paths_or_cross_identity_boundaries(self):
        ref = self.item()["ref"]
        with self.assertRaises(ValueError):
            recall.open_memory("../../config.env")
        with patch.dict(os.environ, {"EVEROS_USER_ID": "different-owner"}):
            with self.assertRaisesRegex(ValueError, "身份不匹配"):
                recall.open_memory(ref)
        with self.assertRaises(ValueError):
            recall.open_memory(ref, offset=999999)

    def test_snapshot_content_versions_survive_restarts_and_differ_on_change(self):
        first = self.item()["ref"]
        self.assertEqual(self.item()["ref"], first)
        self.assertNotEqual(self.item("changed decision")["ref"], first)
        # The handle reads from disk rather than an in-memory server map.
        self.assertIn("Do not repeat", recall.open_memory(first))

    def test_snapshot_whitelist_preserves_cited_without_changing_uncited_handles(self):
        base_record = {"id": "row", "summary": "summary", "episode": "details", "timestamp": "2026-01-01"}
        uncited = recall.snapshot({"id": "row", "kind": "episode", "text": "summary"}, base_record, "v2/episode")
        cited = recall.snapshot({"id": "row", "kind": "episode", "text": "summary", "cited": True},
                                dict(base_record, cited=True), "v2/episode")
        self.assertNotEqual(uncited["ref"], cited["ref"])
        self.assertNotIn('"cited"', recall.open_memory(uncited["ref"]))
        opened_cited = json.loads(recall.open_memory(cited["ref"]))
        self.assertIs(json.loads(opened_cited["text"])["cited"], True)

    def test_startup_guide_and_policy_explain_context_triggers_and_memory_open(self):
        for doc in (recall.STARTUP_GUIDE, recall.POLICY):
            self.assertIn('memory_search(method="context")', doc)
            self.assertIn('memory_search(method="agentic")', doc)
            self.assertIn("memory_open", doc)
            self.assertIn("[cited]", doc)
        self.assertNotIn("已自动走 context", recall.STARTUP_GUIDE)
        self.assertIn("默认按 context 尝试检索", recall.STARTUP_GUIDE)
        self.assertIn("不证明检索已执行或成功", recall.STARTUP_GUIDE)

    def test_search_reports_expandable_id_date_source_and_truncation(self):
        self.api.side_effect = lambda path, body, timeout: {"data": {"episodes": [{
            "id": "episode", "summary": "short finding", "episode": "details " * 70,
            "timestamp": "2026-01-01"}]}}
        text = core.search_text("question", kind="episodes", method="agentic")
        self.assertIn("id=em_", text)
        self.assertIn("source=v2/episode", text)
        self.assertIn("truncated=true", text)
        self.assertIn("2026-01-01", text)

    def test_same_question_reuses_but_new_question_and_new_version_are_shown(self):
        item = self.item()
        with patch.object(core, "search_items", return_value=[item]):
            self.assertTrue(any("summary" in b for b in hook.build_prompt_blocks("context", "question A")))
            self.assertFalse(any("summary" in b for b in hook.build_prompt_blocks("context", "question A")))
            self.assertTrue(any("summary" in b for b in hook.build_prompt_blocks("context", "question B")))
        with patch.object(core, "search_items", return_value=[self.item("changed")]):
            self.assertTrue(any("summary" in b for b in hook.build_prompt_blocks("context", "question A")))

    def test_context_keeps_new_clues_in_query_even_with_long_goal(self):
        recall.update_context("context", goal="goal " * 100, stage="new_evidence", clues="E_FIXTURE_42")
        with patch.object(core, "search_items", return_value=[]) as search:
            core.search_text("What happened?", session_id="context", method="agentic")
        self.assertIn("E_FIXTURE_42", search.call_args.args[0])
        self.assertLessEqual(len(search.call_args.args[0]), 500)

    def test_recovery_and_goal_change_invalidate_only_local_coverage(self):
        with recall.locked("context") as state:
            state.update(goal="old", coverage={"question": {"refs": ["old"]}}, ids=["old"])
        data = json.loads(recall.update_context("context", stage="recover"))
        self.assertEqual(data["covered_questions"], [])
        self.assertEqual(data["generation"], 1)
        recall.update_context("context", goal="new")
        self.assertEqual(core.load_state(recall.state_path("context"))["generation"], 2)
        self.api.assert_not_called()

    def test_compaction_invalidates_coverage_even_when_writes_are_disabled(self):
        with recall.locked("compact") as state:
            state.update(coverage={"question": {}}, ids=["old"])
        payload = json.dumps({"session_id": "compact", "hook_event_name": "PreCompact"})
        with patch.dict(os.environ, {"EVEROS_WRITE": "0"}), patch.object(hook.sys, "argv", ["hook.py"]), \
                patch.object(hook.sys, "stdin", io.StringIO(payload)):
            self.assertEqual(hook.main(), 0)
        self.assertEqual(core.load_state(recall.state_path("compact"))["coverage"], {})

    def test_recovery_refreshes_profile_on_next_prompt_for_kimi_and_mimo_too(self):
        for host in ("kimi", "kimi_desktop", "mimocode"):
            recall.update_context(host, stage="recover")
            with patch.object(hook, "HOST_OVERRIDE", host), \
                    patch.object(core, "search_items", return_value=[]), \
                    patch.object(core, "profile_text", return_value="refreshed profile") as profile:
                blocks = hook.build_prompt_blocks(host, "continue")
            self.assertEqual(profile.call_count, 1)
            self.assertTrue(any("refreshed profile" in block for block in blocks))

    def test_tool_reminders_are_local_bounded_and_do_not_recurse(self):
        payload = {"session_id": "tools", "hook_event_name": "PreToolUse", "tool_name": "apply_patch",
                   "tool_input": {"command": "update component"}}
        self.assertIn("历史决策", recall.tool_reminder(payload))
        self.assertEqual(recall.tool_reminder(payload), "")
        payload.update(hook_event_name="PostToolUse", tool_name="Bash", tool_response={"error": "", "result": ""})
        self.assertEqual(recall.tool_reminder(payload), "")
        payload["tool_response"] = {"error": None, "is_error": False, "output": "all good"}
        self.assertEqual(recall.tool_reminder(payload), "")
        payload["tool_response"] = {"error": "exit status 1", "result": ""}
        self.assertIn("失败", recall.tool_reminder(payload))
        payload["tool_response"] = {"output": "x" * 1000 + " error E_FIXTURE_42"}
        self.assertIn("失败", recall.tool_reminder(payload))
        tool_state = core.load_state(recall.state_path("tools"))
        self.assertIn("E_FIXTURE_42", tool_state["clues"])
        self.assertEqual(tool_state["clues_source"], "tool_reminder")
        # Same-turn explicit search can still reuse the tool error clue via session_id.
        with patch.object(core, "search_items", return_value=[]) as same_turn_search:
            core.search_text("why did this fail", session_id="tools", method="context")
        self.assertIn("E_FIXTURE_42", same_turn_search.call_args.args[0])
        # Next user prompt automatically drops stale tool_reminder clues so unrelated errors never pollute recall.
        with patch.object(core, "search_items", return_value=[]) as next_prompt_search, \
                patch.object(core, "profile_text", return_value=""):
            hook.build_prompt_blocks("tools", "brand new topic question")
        self.assertEqual(next_prompt_search.call_args.args[0], "brand new topic question")
        self.assertNotIn("clues", core.load_state(recall.state_path("tools")))
        # Explicit memory_context clues are preserved across prompts.
        recall.update_context("tools", clues="EXPLICIT_TASK_CLUE")
        with patch.object(core, "search_items", return_value=[]) as explicit_search, \
                patch.object(core, "profile_text", return_value=""):
            hook.build_prompt_blocks("tools", "follow up with explicit clue")
        self.assertIn("EXPLICIT_TASK_CLUE", explicit_search.call_args.args[0])
        payload["tool_name"] = "mcp__everos__memory_search"
        self.assertEqual(recall.tool_reminder(payload), "")
        self.api.assert_not_called()

    def test_mcp_expansion_and_context_validation_work_across_server_instances(self):
        ref = self.item()["ref"]
        result = mcp_server.Server().call("memory_open", {"memory_id": ref, "offset": 260})
        self.assertIn("Do not repeat", result)
        data = json.loads(mcp_server.Server().call("memory_context", {
            "session_id": "context", "goal": "task", "stage": "new_evidence", "clues": "E_FIXTURE_42"}))
        self.assertIn("E_FIXTURE_42", data["context"])
        self.assertEqual(recall.state_path("context").stat().st_mode & 0o777, 0o600)
        with self.assertRaises(mcp_server.RpcError):
            mcp_server.Server().call("memory_open", {"memory_id": ref, "offset": -1})
        with self.assertRaises(mcp_server.RpcError):
            mcp_server.Server().call("memory_context", {"session_id": "context", "clues": "x" * 501})

    def test_real_hook_process_emits_only_a_local_reminder_and_honors_inject_switch(self):
        payload = {"session_id": "process", "hook_event_name": "PostToolUse", "tool_name": "Bash",
                   "tool_response": {"output": "error E_FIXTURE_42"}}
        command = [sys.executable, str(Path(hook.__file__).resolve())]
        env = dict(os.environ, EVEROS_API_BASE="http://127.0.0.1:9", EVEROS_INJECT="1")
        first = subprocess.run(command, input=json.dumps(payload), env=env, text=True,
                               capture_output=True, timeout=2)
        result = json.loads(first.stdout)
        self.assertIn("任务中检索提醒", result["hookSpecificOutput"]["additionalContext"])
        self.assertNotIn("permissionDecision", result["hookSpecificOutput"])
        payload["session_id"] = "disabled"
        second = subprocess.run(command, input=json.dumps(payload), env=dict(env, EVEROS_INJECT="0"),
                                text=True, capture_output=True, timeout=2)
        self.assertEqual(second.stdout, "")
        self.assertFalse(recall.state_path("disabled").exists())

    def test_practice_stop_reminder_blocks_once_for_claude_codex_and_honors_guards(self):
        def run_hook(payload, **env_overrides):
            out = io.StringIO()
            with patch.dict(os.environ, env_overrides), \
                    patch.object(hook.sys, "argv", ["hook.py"]), \
                    patch.object(hook.sys, "stdin", io.StringIO(json.dumps(payload))), \
                    patch("sys.stdout", out):
                self.assertEqual(hook.main(), 0)
            return out.getvalue()

        with patch.object(core, "search_items", return_value=[]), \
                patch.object(core, "profile_text", return_value=""), \
                patch.object(hook.subprocess, "Popen") as popen_mock:
            # 1) Claude/Codex turn with 3 tool calls + 1 failure and no practice write blocks once.
            run_hook({"session_id": "cc_debug", "hook_event_name": "UserPromptSubmit",
                      "transcript_path": "/tmp/.claude/s.jsonl", "prompt": "排查打包失败"})
            run_hook({"session_id": "cc_debug", "hook_event_name": "PostToolUse", "tool_name": "Read",
                      "tool_response": {"output": "error failed exception"}})
            run_hook({"session_id": "cc_debug", "hook_event_name": "PostToolUse", "tool_name": "Bash",
                      "tool_response": {"exit_code": 1, "output": "pytest failed"}})
            run_hook({"session_id": "cc_debug", "hook_event_name": "PostToolUse", "tool_name": "Bash",
                      "tool_response": {"exit_code": 0, "output": "ok"}})
            # Failed practice call (Invalid params) must NOT suppress the Stop reminder.
            run_hook({"session_id": "cc_debug", "hook_event_name": "PostToolUse",
                      "tool_name": "mcp__everos__memory_record_practice",
                      "tool_response": {"output": "Invalid params: arguments.steps 做法轨迹至少需要 3 个真实步骤"}})

            first = json.loads(run_hook({"session_id": "cc_debug", "hook_event_name": "Stop",
                                         "transcript_path": "/tmp/.claude/s.jsonl"}))
            self.assertEqual(first["decision"], "block")
            self.assertIn("【EverOS 做法沉淀提醒】", first["reason"])
            self.assertIn("3 次调用、1 次异常", first["reason"])
            popen_mock.assert_not_called()

            # Second Stop with stop_hook_active=True finishes cleanly and spawns background worker.
            second = run_hook({"session_id": "cc_debug", "hook_event_name": "Stop",
                               "transcript_path": "/tmp/.claude/s.jsonl", "stop_hook_active": True})
            self.assertEqual(second, "")
            self.assertEqual(popen_mock.call_count, 1)

            # 2) CLI everos-mcp memory_record_practice call suppresses the Stop reminder.
            run_hook({"session_id": "cc_cli", "hook_event_name": "UserPromptSubmit",
                      "transcript_path": "/tmp/.codex/s.jsonl", "prompt": "调试脚本"})
            for idx in range(3):
                run_hook({"session_id": "cc_cli", "hook_event_name": "PostToolUse", "tool_name": "Bash",
                          "tool_input": {"command": f"step{idx}"}, "tool_response": {"exit_code": 1, "output": "err"}})
            run_hook({"session_id": "cc_cli", "hook_event_name": "PostToolUse", "tool_name": "Bash",
                      "tool_input": {"command": "everos-mcp memory_record_practice @/tmp/args.json"},
                      "tool_response": {"exit_code": 0, "output": "已写入 agent_20261229_cli"}})
            self.assertEqual(run_hook({"session_id": "cc_cli", "hook_event_name": "Stop",
                                       "transcript_path": "/tmp/.codex/s.jsonl"}), "")

            # 3) Subagent stops and Kimi stops never emit block decisions.
            run_hook({"session_id": "cc_sub", "hook_event_name": "UserPromptSubmit", "prompt": "主任务"})
            for idx in range(3):
                run_hook({"session_id": "cc_sub", "hook_event_name": "PostToolUse", "tool_name": "Bash",
                          "tool_response": {"exit_code": 1, "output": "err"}})
            for sub_extra in ({"parent_session_id": "main_session"},
                              {"agent_transcript_path": "/tmp/sub.jsonl"},
                              {"hook_event_name": "SubagentStop"}):
                self.assertEqual(run_hook({"session_id": "cc_sub", "hook_event_name": "Stop", **sub_extra}), "")
            with patch.object(hook, "HOST_OVERRIDE", "kimi"):
                self.assertEqual(run_hook({"session_id": "cc_sub", "hook_event_name": "Stop",
                                           "client_type": "kimi"}), "")
            # EverOS call_mcp_tool is ignored by tool_reminder too.
            self.assertEqual(recall.tool_reminder({
                "session_id": "cc_sub", "hook_event_name": "PostToolUse",
                "tool_name": "call_mcp_tool",
                "tool_input": {"ServerName": "everos", "ToolName": "memory_search"},
                "tool_response": {"result": "error message from old memory"},
            }), "")
