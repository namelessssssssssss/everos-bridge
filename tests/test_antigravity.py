"""Google Antigravity transcript, incremental collection and lifecycle regressions."""
import contextlib
import io
import json
import os
from pathlib import Path
from unittest.mock import patch

from test_core_regressions import IsolatedCore, response, core, hook
import mcp_server


def user_step(step_index, text, wrapped=True, created_at="2026-11-10T02:00:00Z", status="DONE"):
    content = (
        f"<USER_REQUEST>\n{text}\n</USER_REQUEST>\n"
        "<ADDITIONAL_METADATA>\nThe current local time is: 2026-11-10\n</ADDITIONAL_METADATA>\n"
        "<USER_SETTINGS_CHANGE>\nThe user has changed the model\n</USER_SETTINGS_CHANGE>"
        if wrapped else text
    )
    return {
        "step_index": step_index,
        "source": "USER_EXPLICIT",
        "type": "USER_INPUT",
        "status": status,
        "created_at": created_at,
        "content": content,
    }


def planner_step(step_index, content="", tool_calls=None, created_at="2026-11-10T02:00:05Z", status="DONE"):
    step = {
        "step_index": step_index,
        "source": "MODEL",
        "type": "PLANNER_RESPONSE",
        "status": status,
        "created_at": created_at,
        "thinking": "internal reasoning",
    }
    if content:
        step["content"] = content
    if tool_calls is not None:
        step["tool_calls"] = tool_calls
    return step


class AntigravityTests(IsolatedCore):
    def setUp(self):
        super().setUp()
        self.home = self.root.resolve() / "home"
        self.logs = (
            self.home / ".gemini/antigravity/brain/01145a13-411a-40e1-aa3f-92645591a2a4/.system_generated/logs"
        )
        self.logs.mkdir(parents=True, exist_ok=True)
        self.stack.enter_context(patch.dict(os.environ, {
            "EVEROS_INSTALL_HOME": str(self.home),
            "EVEROS_HOST": "antigravity",
        }))
        self.stack.enter_context(patch.object(hook, "HOST_OVERRIDE", "antigravity"))

    def write_transcripts(self, compact_entries, full_entries=None):
        compact = self.logs / "transcript.jsonl"
        compact.write_text("".join(json.dumps(e, ensure_ascii=False) + "\n" for e in compact_entries))
        if full_entries is not None:
            full = self.logs / "transcript_full.jsonl"
            full.write_text("".join(json.dumps(e, ensure_ascii=False) + "\n" for e in full_entries))
        return compact

    def lifecycle(self, event, **kwargs):
        payload = {
            "conversationId": "01145a13-411a-40e1-aa3f-92645591a2a4",
            "transcriptPath": str(self.logs / "transcript.jsonl"),
            "workspacePaths": [str(self.root / "novel_ug")],
            **kwargs,
        }
        out = io.StringIO()
        with patch.dict(os.environ, {"EVEROS_HOOK_EVENT": event}), \
                patch("sys.argv", ["hook.py"]), \
                patch("sys.stdin", io.StringIO(json.dumps(payload))), \
                contextlib.redirect_stdout(out):
            self.assertEqual(hook.main(), 0)
        return json.loads(out.getvalue())

    def test_dialogue_parses_user_request_planner_responses_and_botmux(self):
        rows = [
            user_step(0, "被重试覆盖的提问", created_at="2026-11-10T01:59:00Z"),
            user_step(0, "接入 everos-bridge 并提 PR"),
            planner_step(1, tool_calls=[{"name": "run_command", "args": {"CommandLine": "git status"}}]),
            {"step_index": 2, "source": "MODEL", "type": "GENERIC", "status": "DONE",
             "created_at": "2026-11-10T02:00:06Z", "content": "On branch main"},
            planner_step(3, content="已完成调查", tool_calls=[
                {"name": "run_command", "args": {"CommandLine": "botmux send --chat oc_1 '进度正常'"}}
            ]),
            planner_step(4, content="错误步骤", status="ERROR"),
            planner_step(5, content="最终结论"),
        ]
        msgs = core.messages_antigravity(rows)
        self.assertEqual([m["role"] for m in msgs], ["user", "assistant"])
        self.assertEqual(msgs[0]["content"], "接入 everos-bridge 并提 PR")
        self.assertEqual(msgs[1]["content"], "已完成调查\n\n（经 botmux 发到飞书）进度正常\n\n最终结论")
        self.assertEqual(msgs[1]["sender_id"], "antigravity")
        self.assertLess(msgs[0]["timestamp"], msgs[1]["timestamp"])

    def test_prefers_untruncated_transcript_full_and_supports_dry_run(self):
        compact = self.write_transcripts(
            [
                user_step(0, "截断问题"),
                {**planner_step(1, content="short...[truncated]"), "truncated_fields": ["content"]},
            ],
            [
                user_step(0, "截断问题"),
                planner_step(1, content="完整未截断的助手长回复内容"),
            ],
        )
        self.assertEqual(core.detect_host([], str(compact)), "antigravity")
        core.write_turns({
            "conversationId": "01145a13-411a-40e1-aa3f-92645591a2a4",
            "transcriptPath": str(compact),
            "workspacePaths": ["/workspace/everos-bridge"],
        })
        ledger = core.load_state(core.SESS_DIR / "01145a13-411a-40e1-aa3f-92645591a2a4.json")
        self.assertEqual(ledger["host"], "antigravity")
        self.assertEqual(ledger["everos_session_id"], "ag_20261110_everos_bridge_01145a13")
        self.assertTrue(ledger["transcript_path"].endswith("transcript_full.jsonl"))
        sent = self.api.call_args.args[1]["messages"]
        self.assertEqual([m["content"] for m in sent], ["截断问题", "完整未截断的助手长回复内容"])

        out = io.StringIO()
        with patch("sys.argv", ["hook.py", "--dry-run", str(compact)]), contextlib.redirect_stdout(out):
            self.assertEqual(hook.main(), 0)
        self.assertIn("ag_20261110_x_01145a13", out.getvalue())
        self.assertIn("完整未截断的助手长回复内容", out.getvalue())

    def test_session_start_pre_invocation_dedup_post_tool_reminder_and_checkpoint_recovery(self):
        self.write_transcripts([user_step(0, "首轮问题")])
        with patch.object(core, "profile_text", return_value="偏好简洁"):
            start = self.lifecycle("SessionStart")
            self.assertIn("偏好简洁", start["injectSteps"][0]["systemMessage"]["systemMessage"])
            duplicate_start = self.lifecycle("SessionStart")
            self.assertEqual(duplicate_start, {})

        items = [{"id": "m1", "ref": "em_" + "a" * 40, "kind": "episode", "text": "历史记忆一",
                  "date": "2026-11-09", "source": "v2/episode", "truncated": False}]
        with patch.object(core, "search_items", return_value=items) as search_mock, \
                patch.object(core, "profile_text", return_value="偏好简洁"):
            first = self.lifecycle(
                "PreInvocation",
                invocationNum=1,
                initialNumSteps=2,
                lastUserInput="<USER_REQUEST>\n首轮问题\n</USER_REQUEST>",
            )
            ephemeral = first["injectSteps"][0]["ephemeralMessage"]
            self.assertIn("历史记忆一", ephemeral)
            self.assertIn("conversation_id=01145a13-411a-40e1-aa3f-92645591a2a4", ephemeral)
            self.assertEqual(search_mock.call_count, 1)

            # Tool-loop continuation in the same turn does not re-run network search.
            cont = self.lifecycle(
                "PreInvocation",
                invocationNum=2,
                initialNumSteps=2,
                lastUserInput="<USER_REQUEST>\n首轮问题\n</USER_REQUEST>",
            )
            self.assertEqual(cont, {})
            self.assertEqual(search_mock.call_count, 1)

            # PostToolUse queues a local error reminder and returns {} without overwriting tool output.
            post_tool = self.lifecycle(
                "PostToolUse",
                toolCall={"name": "run_command", "args": {"CommandLine": "pytest"}},
                error="exit status 1",
                result="Traceback: AssertionError: failed",
            )
            self.assertEqual(post_tool, {})

            after_error = self.lifecycle(
                "PreInvocation",
                invocationNum=3,
                initialNumSteps=2,
                lastUserInput="<USER_REQUEST>\n首轮问题\n</USER_REQUEST>",
            )
            self.assertIn("【EverOS 任务中检索提醒】", after_error["injectSteps"][0]["ephemeralMessage"])
            self.assertEqual(search_mock.call_count, 1)

            # Compaction checkpoint in transcript triggers profile + policy restoration on next turn.
            self.write_transcripts([
                user_step(0, "首轮问题"),
                {"step_index": 10, "source": "SYSTEM", "type": "CHECKPOINT", "status": "DONE",
                 "created_at": "2026-11-10T02:10:00Z", "content": "summary"},
            ])
            recovered = self.lifecycle(
                "PreInvocation",
                invocationNum=1,
                initialNumSteps=12,
                lastUserInput="<USER_REQUEST>\n压缩后继续\n</USER_REQUEST>",
            )
            recovered_msg = recovered["injectSteps"][0]["ephemeralMessage"]
            self.assertIn("【EverOS 用户画像】", recovered_msg)
            self.assertIn("【EverOS 检索用法】", recovered_msg)
            self.assertIn('memory_search(method="agentic")', recovered_msg)
            self.assertIn("[cited]", recovered_msg)
            self.assertEqual(search_mock.call_count, 2)
            self.assertEqual([c.kwargs["method"] for c in search_mock.call_args_list], ["context", "context"])
            # Stale PostToolUse error clue from turn 1 must not pollute turn 2's prompt query.
            self.assertEqual(search_mock.call_args_list[1].args[0], "压缩后继续")

    def test_zero_indexed_invocation_and_changing_steps_do_not_repeat_search_within_turn(self):
        self.write_transcripts([user_step(0, "排查重复注入")])
        items = [{"id": "m1", "ref": "em_" + "b" * 40, "kind": "episode", "text": "历史排查记录",
                  "date": "2026-11-30", "source": "v2/episode", "truncated": False}]
        with patch.object(core, "search_items", return_value=items) as search_mock, \
                patch.object(core, "profile_text", return_value="偏好简洁"):
            self.lifecycle("SessionStart")
            # Real Antigravity uses 0-indexed invocationNum and increments initialNumSteps after tool calls.
            first = self.lifecycle(
                "PreInvocation",
                invocationNum=0,
                initialNumSteps=1,
                lastUserInput="<USER_REQUEST>\n排查重复注入\n</USER_REQUEST>",
            )
            self.assertIn("历史排查记录", first["injectSteps"][0]["ephemeralMessage"])
            self.assertEqual(search_mock.call_count, 1)

            # Successful PostToolUse with empty error/result must not queue a false error reminder or pollute clues.
            ok_tool = self.lifecycle(
                "PostToolUse",
                toolCall={"name": "read_file", "args": {"Path": "/tmp/a.py"}},
                error="",
                result="",
            )
            self.assertEqual(ok_tool, {})

            second = self.lifecycle(
                "PreInvocation",
                invocationNum=1,
                initialNumSteps=11,
                lastUserInput="<USER_REQUEST>\n排查重复注入\n</USER_REQUEST>",
            )
            self.assertEqual(second, {})
            self.assertEqual(search_mock.call_count, 1)

            third = self.lifecycle(
                "PreInvocation",
                invocationNum=2,
                initialNumSteps=15,
                lastUserInput="<USER_REQUEST>\n排查重复注入\n</USER_REQUEST>",
            )
            self.assertEqual(third, {})
            self.assertEqual(search_mock.call_count, 1)

            # Closing the turn on Stop allows an identical prompt on the next turn to search normally.
            with patch.dict(os.environ, {"EVEROS_WRITE": "0"}):
                self.lifecycle("Stop", fullyIdle=True, terminationReason="NO_TOOL_CALL")
            next_turn = self.lifecycle(
                "PreInvocation",
                invocationNum=0,
                initialNumSteps=18,
                lastUserInput="<USER_REQUEST>\n排查重复注入\n</USER_REQUEST>",
            )
            self.assertEqual(search_mock.call_count, 2)
            self.assertEqual(next_turn, {})  # Already covered for same question in this session

    def test_mcp_host_label_recognizes_antigravity_and_agy(self):
        self.assertEqual(mcp_server.host_label("antigravity-cli"), "antigravity")
        self.assertEqual(mcp_server.host_label("Google Antigravity"), "antigravity")
        self.assertEqual(mcp_server.host_label("agy"), "antigravity")

    def test_stop_practice_reminder_continues_once_and_defers_worker_until_final_stop(self):
        self.write_transcripts([user_step(0, "排查线上鉴权失败")])
        with patch.object(core, "search_items", return_value=[]) as search_mock, \
                patch.object(core, "profile_text", return_value="偏好简洁"), \
                patch.object(hook.subprocess, "Popen") as popen_mock:
            self.lifecycle("SessionStart")
            self.lifecycle(
                "PreInvocation",
                invocationNum=0,
                initialNumSteps=1,
                lastUserInput="<USER_REQUEST>\n排查线上鉴权失败\n</USER_REQUEST>",
            )
            self.assertEqual(search_mock.call_count, 1)

            # read_file returning source code with "error" must NOT count as a tool failure.
            self.lifecycle(
                "PostToolUse",
                toolCall={"name": "read_file", "args": {"Path": "/tmp/auth.py"}},
                error="",
                result="def handle_error():\n    raise RuntimeError('failed')",
            )
            # Shell command with exit code 0 printing "error" must NOT count as a failure.
            self.lifecycle(
                "PostToolUse",
                toolCall={"name": "run_command", "args": {"CommandLine": "grep -n error auth.py"}},
                error="",
                result="Command exited with code 0.\n\nCommand output:\n1: error handler",
            )
            # Real failing shell command increments errors to 1.
            self.lifecycle(
                "PostToolUse",
                toolCall={"name": "run_command", "args": {"CommandLine": "pytest tests/test_auth.py"}},
                error="",
                result="Command exited with code 1.\n\nCommand output:\nAssertionError: 401 != 200",
            )

            first_stop = self.lifecycle("Stop", fullyIdle=True, terminationReason="NO_TOOL_CALL", executionNum=1)
            self.assertEqual(first_stop.get("decision"), "continue")
            self.assertIn("【EverOS 做法沉淀提醒】", first_stop.get("reason", ""))
            self.assertIn("3 次调用、1 次异常", first_stop.get("reason", ""))
            popen_mock.assert_not_called()

            # Resumed PreInvocation (even with invocationNum reset to 0) stays in the same open turn.
            resumed = self.lifecycle(
                "PreInvocation",
                invocationNum=0,
                initialNumSteps=8,
                lastUserInput="<USER_REQUEST>\n排查线上鉴权失败\n</USER_REQUEST>",
            )
            self.assertEqual(search_mock.call_count, 1)
            self.assertNotIn("【EverOS 相关记忆】", json.dumps(resumed, ensure_ascii=False))

            # Calling memory_record_practice via Antigravity call_mcp_tool succeeds and does not self-remind.
            practice_post = self.lifecycle(
                "PostToolUse",
                toolCall={
                    "name": "call_mcp_tool",
                    "args": {"ServerName": "everos", "ToolName": "memory_record_practice", "Arguments": {}},
                },
                error="",
                result="已写入 agent_20261229_auth: v2 accumulated/deferred",
            )
            self.assertEqual(practice_post, {})

            final_stop = self.lifecycle("Stop", fullyIdle=True, terminationReason="NO_TOOL_CALL", executionNum=2)
            self.assertEqual(final_stop, {})
            self.assertEqual(popen_mock.call_count, 1)

    def test_stop_practice_reminder_skips_smooth_recorded_disabled_and_aborted_turns(self):
        self.write_transcripts([user_step(0, "常规改代码")])
        with patch.object(core, "search_items", return_value=[]), \
                patch.object(core, "profile_text", return_value=""), \
                patch.object(hook.subprocess, "Popen") as popen_mock:
            self.lifecycle("SessionStart")
            # 1) Smooth turn with 3 calls (read_file with "error" + exit 0 grep + edit) -> never continues.
            self.lifecycle("PreInvocation", invocationNum=0, lastUserInput="<USER_REQUEST>\n常规改代码\n</USER_REQUEST>")
            self.lifecycle("PostToolUse", toolCall={"name": "read_file", "args": {"Path": "a.py"}},
                           error="", result="error failed exception traceback")
            self.lifecycle("PostToolUse", toolCall={"name": "run_command", "args": {"CommandLine": "git diff"}},
                           error="", result="Command exited with code 0.\nerror text")
            self.lifecycle("PostToolUse", toolCall={"name": "edit_file", "args": {"Path": "a.py"}},
                           error="", result="ok")
            self.assertEqual(self.lifecycle("Stop", fullyIdle=True, terminationReason="NO_TOOL_CALL", executionNum=1), {})
            self.assertEqual(popen_mock.call_count, 1)

            # 2) Debugging turn that ALREADY called memory_record_practice -> never continues.
            self.lifecycle("PreInvocation", invocationNum=0, lastUserInput="<USER_REQUEST>\n排障已记做法\n</USER_REQUEST>")
            for idx in range(3):
                self.lifecycle("PostToolUse", toolCall={"name": "run_command", "args": {"CommandLine": f"cmd{idx}"}},
                               error="", result="Command exited with code 1.\nfailed")
            self.lifecycle("PostToolUse",
                           toolCall={"name": "call_mcp_tool", "args": {"ServerName": "everos", "ToolName": "memory_record_practice"}},
                           error="", result="已写入 agent_20261229_fix: v2 accumulated/deferred")
            self.assertEqual(self.lifecycle("Stop", fullyIdle=True, terminationReason="NO_TOOL_CALL", executionNum=1), {})

            # 3) Non-normal terminationReason / fullyIdle=False / EVEROS_PRACTICE_REMINDER=0 never continues.
            self.lifecycle("PreInvocation", invocationNum=0, lastUserInput="<USER_REQUEST>\n中断排查\n</USER_REQUEST>")
            for idx in range(3):
                self.lifecycle("PostToolUse", toolCall={"name": "run_command", "args": {"CommandLine": f"fail{idx}"}},
                               error="", result="Command exited with code 1.")
            self.assertEqual(self.lifecycle("Stop", fullyIdle=False, terminationReason="NO_TOOL_CALL", executionNum=1), {})
            self.assertEqual(self.lifecycle("Stop", fullyIdle=True, terminationReason="USER_CANCELLED", executionNum=1), {})

            self.lifecycle("PreInvocation", invocationNum=0, lastUserInput="<USER_REQUEST>\n关闭提醒开关\n</USER_REQUEST>")
            for idx in range(3):
                self.lifecycle("PostToolUse", toolCall={"name": "run_command", "args": {"CommandLine": f"off{idx}"}},
                               error="", result="Command exited with code 1.")
            with patch.dict(os.environ, {"EVEROS_PRACTICE_REMINDER": "0"}):
                self.assertEqual(self.lifecycle("Stop", fullyIdle=True, terminationReason="NO_TOOL_CALL", executionNum=1), {})
