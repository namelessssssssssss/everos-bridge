"""Write-side quota-saving modes (EVEROS_WRITE_MODE), zero-loss noise filtering,
eco transcript compaction/coalescing, and daily soft-budget auto-downgrade."""
from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import patch

SOURCE = Path(__file__).resolve().parents[1] / "plugin" / "everos"
sys.path.insert(0, str(SOURCE))
import cli
import core
import hook
import quota
from test_core_regressions import IsolatedCore, codex_message, response

REAL_SWEEP = core.sweep


class WriteModeAndNoiseFilterTests(IsolatedCore):
    def test_write_mode_precedence_and_strict_validation(self):
        self.assertEqual(core.write_mode({}), "eco")
        self.assertEqual(core.write_mode({"EVEROS_WRITE_MODE": "FULL"}), "full")
        self.assertEqual(core.write_mode({"EVEROS_WRITE_MODE": "curated"}), "curated")
        self.assertEqual(core.write_mode({"EVEROS_WRITE_MODE": "off"}), "off")
        # Legacy EVEROS_WRITE=0 always wins as hard off.
        self.assertEqual(core.write_mode({"EVEROS_WRITE": "0", "EVEROS_WRITE_MODE": "full"}), "off")
        self.assertEqual(core.write_mode({"EVEROS_WRITE_MODE": "unknown"}), "eco")
        with self.assertRaisesRegex(ValueError, "EVEROS_WRITE_MODE"):
            core.write_mode({"EVEROS_WRITE_MODE": "unknown"}, strict=True)

        with patch.dict(os.environ, {"EVEROS_WRITE_MODE": "off"}):
            for fn in (
                lambda: core.post_messages("s", [{"role": "user", "content": "x"}]),
                lambda: core.remember("codex", "topic", "note"),
                lambda: core.write_turns(self.transcript()),
                lambda: core.sync_local_memory(),
            ):
                with self.assertRaisesRegex(RuntimeError, "EVEROS_WRITE_MODE=off"):
                    fn()
            with patch.object(hook.subprocess, "Popen") as popen, \
                    patch.object(sys, "argv", ["hook.py"]), \
                    patch.object(sys, "stdin", io.StringIO(json.dumps(self.transcript()))):
                self.assertEqual(hook.main(), 0)
                popen.assert_not_called()

    def test_zero_user_subagent_and_heartbeat_sessions_make_zero_api_calls(self):
        # Antigravity SYSTEM_SDK subagent transcript (0 USER_INPUT steps).
        ag_dir = self.root / "brain" / "subagent-conv" / ".system_generated" / "logs"
        ag_dir.mkdir(parents=True)
        ag_path = ag_dir / "transcript_full.jsonl"
        ag_rows = [
            {"step_index": 0, "source": "SYSTEM_SDK", "type": "PLANNER_RESPONSE", "status": "DONE",
             "created_at": "2026-11-13T01:00:00Z", "content": "Subagent finished code search."},
        ]
        ag_path.write_text("".join(json.dumps(r) + "\n" for r in ag_rows), encoding="utf-8")
        for mode in ("eco", "full"):
            with patch.dict(os.environ, {"EVEROS_WRITE_MODE": mode}):
                core.write_turns({
                    "conversationId": "subagent-conv",
                    "transcriptPath": str(ag_path),
                    "hook_event_name": "Stop",
                })
        self.api.assert_not_called()
        self.assertFalse((core.SESS_DIR / "subagent-conv.json").exists())

        # Pure <heartbeat> Codex automation thread (both user heartbeat and assistant reply).
        hb_path = self.root / "rollout-heartbeat.jsonl"
        hb_rows = [
            {"type": "session_meta", "payload": {"id": "hb_only"}},
            codex_message("user", "<heartbeat>\nRun scheduled check\n</heartbeat>"),
            codex_message("assistant", "All systems nominal, 0 issues found.", "final"),
        ]
        hb_path.write_text("".join(json.dumps(r) + "\n" for r in hb_rows), encoding="utf-8")
        core.write_turns({"session_id": "hb_only", "transcript_path": str(hb_path), "hook_event_name": "Stop"})
        self.api.assert_not_called()
        self.assertFalse((core.SESS_DIR / "hb_only.json").exists())

    def test_mixed_thread_filters_heartbeat_turns_and_external_page_dumps_across_hosts(self):
        # Mixed target_thread_id session: real turn 1 -> heartbeat turn -> real turn 2 with external app dump.
        tpath = self.root / "rollout-mixed.jsonl"
        rows = [
            {"type": "session_meta", "payload": {"id": "mixed_thread"}},
            codex_message("user", "先看下配置"),
            codex_message("assistant", "配置正常", "final"),
            codex_message("user", "<heartbeat>\nDaily check\n</heartbeat>"),
            codex_message("assistant", "Routine health check passed; giant report ignored", "final"),
            codex_message("user", "<external_codex_apps_browser>\n" + ("DOM " * 500)
                          + "</external_codex_apps_browser>\n# Response annotations:\n请根据我的批注调整超时"),
            codex_message("assistant", "已按批注调整为 190 秒", "final"),
        ]
        tpath.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")
        core.write_turns({"session_id": "mixed_thread", "transcript_path": str(tpath), "hook_event_name": "Stop"})
        self.api.assert_called_once()
        sent = self.api.call_args.args[1]["messages"]
        self.assertEqual([(m["role"], m["content"]) for m in sent], [
            ("user", "先看下配置"),
            ("assistant", "配置正常"),
            ("user", "# Response annotations:\n请根据我的批注调整超时"),
            ("assistant", "已按批注调整为 190 秒"),
        ])

        # Verify heartbeat pair skipping in Claude, Kimi, MiMo, and Antigravity parsers as well.
        claude_msgs = core.messages_claude([
            {"type": "user", "timestamp": "2026-11-13T00:00:00Z", "message": {"content": "<heartbeat>tick</heartbeat>"}},
            {"type": "assistant", "timestamp": "2026-11-13T00:00:01Z", "message": {"content": [{"type": "text", "text": "hb reply"}]}},
            {"type": "user", "timestamp": "2026-11-13T00:00:02Z", "message": {"content": "真实提问"}},
            {"type": "assistant", "timestamp": "2026-11-13T00:00:03Z", "message": {"content": [{"type": "text", "text": "真实回答"}]}},
        ])
        self.assertEqual([m["content"] for m in claude_msgs], ["真实提问", "真实回答"])

        mimo_msgs = core.messages_mimo([
            {"role": "user", "parts": [{"type": "text", "text": "<heartbeat>tick</heartbeat>"}]},
            {"role": "assistant", "parts": [{"type": "text", "text": "hb reply"}]},
            {"role": "user", "parts": [{"type": "text", "text": "mimo question"}]},
            {"role": "assistant", "parts": [{"type": "text", "text": "mimo answer"}]},
        ])
        self.assertEqual([m["content"] for m in mimo_msgs], ["mimo question", "mimo answer"])

    def test_eco_compaction_preserves_decisions_and_full_mode_keeps_verbatim(self):
        code_block = "```python\n" + "\n".join(f"line_{i} = {i}" for i in range(40)) + "\n```"
        table = "\n".join([
            "| col1 | col2 |",
            "| --- | --- |",
            *[f"| row_{i} | val_{i} |" for i in range(10)],
        ])
        prose = "背景说明。" * 260
        assistant_raw = (
            f"核心决策：默认开启 eco 省额度模式，读侧不变。\n\n"
            f"详见 [core.py](file:///Users/demo/everos/core.py#L244-L360)：\n"
            f"{code_block}\n\n{table}\n\n{prose}\n\n最终结论：验证全部通过。"
        )
        tpath = self.root / "eco-compaction.jsonl"
        tpath.write_text(
            json.dumps(codex_message("user", "请实现省额度模式"), ensure_ascii=False) + "\n"
            + json.dumps(codex_message("assistant", assistant_raw, "final"), ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        core.write_turns({"session_id": "eco_sess", "transcript_path": str(tpath), "hook_event_name": "Stop"})
        eco_sent = self.api.call_args.args[1]["messages"]
        self.assertEqual(eco_sent[0]["content"], "请实现省额度模式")
        eco_reply = eco_sent[1]["content"]
        self.assertIn("核心决策：默认开启 eco 省额度模式", eco_reply)
        self.assertIn("最终结论：验证全部通过。", eco_reply)
        self.assertIn("详见 core.py：", eco_reply)
        self.assertNotIn("file:///", eco_reply)
        self.assertNotIn("line_25 =", eco_reply)
        self.assertLessEqual(len(eco_reply), 1350)

        # Structured remember stays 100% uncompacted even in eco mode.
        self.api.reset_mock()
        verbatim = "精确命令与代码：\n" + code_block + "\n" + ("细节" * 800)
        core.remember("codex", "eco_spec", verbatim, "用户原话")
        rem_sent = self.api.call_args.args[1]["messages"][1]["content"]
        self.assertIn("line_25 = 25", rem_sent)
        self.assertGreater(len(rem_sent), 2000)

        # full mode preserves verbatim assistant reply in background capture.
        self.api.reset_mock()
        with patch.dict(os.environ, {"EVEROS_WRITE_MODE": "full"}):
            core.write_turns({"session_id": "full_sess", "transcript_path": str(tpath), "hook_event_name": "Stop"})
        full_reply = self.api.call_args.args[1]["messages"][1]["content"]
        self.assertIn("line_25 = 25", full_reply)
        self.assertIn("file:///Users/demo/everos/core.py", full_reply)

    def test_reactive_wakeup_coalesces_assistant_continuations_and_fully_idle_false_skips(self):
        tpath = self.root / "wakeup.jsonl"
        turn1 = [
            codex_message("user", "跑一下全量回归"),
            codex_message("assistant", "已启动后台测试任务，等待通知。", "final"),
        ]
        tpath.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in turn1), encoding="utf-8")

        # Stop with fullyIdle=False does not write or spawn worker.
        core.write_turns({"session_id": "wake_sess", "transcript_path": str(tpath),
                          "hook_event_name": "Stop", "fullyIdle": False})
        self.api.assert_not_called()

        # First completed Stop sends [user, assistant].
        core.write_turns({"session_id": "wake_sess", "transcript_path": str(tpath), "hook_event_name": "Stop"})
        self.assertEqual(self.api.call_count, 1)
        offset_after_turn1 = core.load_state(core.SESS_DIR / "wake_sess.json")["offset"]

        # Reactive wakeup #1 and #2 append assistant-only continuations on Stop -> deferred without API calls!
        for part in ("后台任务 1 完成，继续汇总。", "全部 384 个测试通过。"):
            with tpath.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(codex_message("assistant", part, "final"), ensure_ascii=False) + "\n")
            core.write_turns({"session_id": "wake_sess", "transcript_path": str(tpath), "hook_event_name": "Stop"})
        self.assertEqual(self.api.call_count, 1)
        st = core.load_state(core.SESS_DIR / "wake_sess.json")
        self.assertEqual(st["offset"], offset_after_turn1)
        self.assertTrue(st["deferred_wakeup"])

        # Next user prompt flushes the coalesced wakeup slice + new turn in a single add!
        with tpath.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(codex_message("user", "很好，提 PR 吧"), ensure_ascii=False) + "\n")
            handle.write(json.dumps(codex_message("assistant", "PR 已创建。", "final"), ensure_ascii=False) + "\n")
        core.write_turns({"session_id": "wake_sess", "transcript_path": str(tpath), "hook_event_name": "Stop"})
        self.assertEqual(self.api.call_count, 2)
        second_msgs = self.api.call_args.args[1]["messages"]
        self.assertEqual([m["role"] for m in second_msgs], ["assistant", "user", "assistant"])
        self.assertIn("后台任务 1 完成", second_msgs[0]["content"])
        self.assertIn("全部 384 个测试通过", second_msgs[0]["content"])
        self.assertFalse(core.load_state(core.SESS_DIR / "wake_sess.json").get("deferred_wakeup"))

        # Idle sweep also flushes deferred wakeup slices when no next user turn arrives.
        with tpath.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(codex_message("assistant", "CI 绿灯确认。", "final"), ensure_ascii=False) + "\n")
        core.write_turns({"session_id": "wake_sess", "transcript_path": str(tpath), "hook_event_name": "Stop"})
        self.assertEqual(self.api.call_count, 2)
        with patch.object(core, "sync_local_memory"):
            REAL_SWEEP(force=True)
        self.assertEqual(self.api.call_count, 3)
        self.assertEqual(self.api.call_args.args[1]["messages"][0]["content"], "CI 绿灯确认。")
        self.assertFalse(core.load_state(core.SESS_DIR / "wake_sess.json").get("deferred_wakeup"))

    def test_same_turn_remember_deduplicates_trailing_stop_capture(self):
        tpath = self.root / "dedupe.jsonl"
        tpath.write_text(
            json.dumps(codex_message("user", "初始化会话"), ensure_ascii=False) + "\n"
            + json.dumps(codex_message("assistant", "好的", "final"), ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        core.write_turns({"session_id": "dedupe_sess", "transcript_path": str(tpath), "hook_event_name": "Stop"})
        self.assertEqual(self.api.call_count, 1)

        # Turn 2: agent calls memory_remember WITH user_said + conversation_id before Stop fires.
        self.api.reset_mock()
        core.remember("codex", "arch_decision", "采用 eco 模式并保留显式写工具", "把省额度模式设成默认",
                      conversation_id="dedupe_sess")
        self.assertEqual(self.api.call_count, 1)
        with tpath.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(codex_message("user", "把省额度模式设成默认"), ensure_ascii=False) + "\n")
            handle.write(json.dumps(codex_message("assistant", "长篇总结：" + ("细节" * 900), "final"), ensure_ascii=False) + "\n")
        core.write_turns({"session_id": "dedupe_sess", "transcript_path": str(tpath), "hook_event_name": "Stop"})
        # Stop recognizes user_said + conclusion were already written -> 0 extra add calls, offset still advances!
        self.assertEqual(self.api.call_count, 1)
        self.assertEqual(core.load_state(core.SESS_DIR / "dedupe_sess.json")["offset"], tpath.stat().st_size)

        # Turn 3: agent calls memory_remember WITHOUT user_said -> Stop keeps user prompt + brief stub.
        self.api.reset_mock()
        core.remember("codex", "followup", "补充了每日预算软降级", conversation_id="dedupe_sess")
        self.assertEqual(self.api.call_count, 1)
        with tpath.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(codex_message("user", "把每日软上限也加上"), ensure_ascii=False) + "\n")
            handle.write(json.dumps(codex_message("assistant", "已完成实现：" + ("长篇展开" * 800), "final"), ensure_ascii=False) + "\n")
        core.write_turns({"session_id": "dedupe_sess", "transcript_path": str(tpath), "hook_event_name": "Stop"})
        self.assertEqual(self.api.call_count, 2)
        stop_msgs = self.api.call_args.args[1]["messages"]
        self.assertEqual(stop_msgs[0]["content"], "把每日软上限也加上")
        self.assertIn("本轮结论已由 memory_remember 结构化入库", stop_msgs[1]["content"])
        self.assertLess(len(stop_msgs[1]["content"]), 350)

    def test_curated_mode_advances_ledger_without_auto_add_and_allows_explicit_tools(self):
        tpath = self.root / "curated.jsonl"
        tpath.write_text(
            json.dumps(codex_message("user", "排查一下超时"), ensure_ascii=False) + "\n"
            + json.dumps(codex_message("assistant", "定位完成", "final"), ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        with patch.dict(os.environ, {"EVEROS_WRITE_MODE": "curated"}):
            core.write_turns({"session_id": "cur_sess", "transcript_path": str(tpath), "hook_event_name": "Stop"})
            self.api.assert_not_called()
            st = core.load_state(core.SESS_DIR / "cur_sess.json")
            self.assertEqual(st["offset"], tpath.stat().st_size)
            self.assertTrue(st["everos_session_id"].startswith("cx_"))

            # Explicit remember & flush still work seamlessly on cur_sess!
            receipt = core.remember("codex", "timeout_fix", "根因是外层 60s 超时", "排查一下超时",
                                    conversation_id="cur_sess")
            self.assertIn(st["everos_session_id"], receipt)
            self.assertEqual(self.api.call_count, 1)
            flush_out = core.flush_memory("handoff", conversation_id="cur_sess")
            self.assertIn("flush=extracted", flush_out)
            self.assertEqual(self.api.call_count, 2)

    def test_daily_soft_budget_auto_downgrades_to_curated_resets_next_day_and_keeps_secrets_out(self):
        self.assertEqual(quota.DEFAULT_DAILY_BUDGET, 120)
        self.assertEqual(quota.parse_daily_budget({}), 120)
        with patch.dict(os.environ, {"EVEROS_DAILY_WRITE_BUDGET": "2"}):
            for idx in range(3):
                tpath = self.root / f"b_{idx}.jsonl"
                tpath.write_text(
                    json.dumps(codex_message("user", f"turn {idx}"), ensure_ascii=False) + "\n"
                    + json.dumps(codex_message("assistant", f"reply {idx}", "final"), ensure_ascii=False) + "\n",
                    encoding="utf-8",
                )
                core.write_turns({"session_id": f"bs_{idx}", "transcript_path": str(tpath), "hook_event_name": "Stop"})
            # Only the first 2 background sessions called /api/v2/memory/add; the 3rd downgraded to curated!
            self.assertEqual(self.api.call_count, 2)
            self.assertGreater(core.load_state(core.SESS_DIR / "bs_2.json")["offset"], 0)
            log_text = core.LOG.read_text(encoding="utf-8")
            self.assertEqual(log_text.count('"write_budget_downgraded"'), 1)

            # Local-memory sync pauses without marking the note synced when downgraded.
            note = self.local_note()
            core.sync_local_memory()
            self.assertEqual(self.api.call_count, 2)
            self.assertEqual(core.load_state(core.LOCALMEM_LEDGER), {})

            # Explicit curated writes (remember / fix_profile) are NEVER blocked by daily soft budget!
            core.remember("codex", "critical_fact", "显式记忆不受软上限阻断", "记一下这个结论")
            self.assertEqual(self.api.call_count, 3)

            # CLI quota status and doctor surface mode + daily budget without network calls on quota status.
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                self.assertEqual(cli.main(["quota", "status"]), 0)
            status_json = json.loads(buf.getvalue())
            self.assertEqual(status_json[0]["write_mode"], "eco")
            self.assertEqual(status_json[0]["daily_budget"]["auto_adds"], 2)
            self.assertEqual(status_json[0]["daily_budget"]["curated_writes"], 1)
            self.assertTrue(status_json[0]["daily_budget"]["downgraded"])

            # Disabling (0) or raising the soft cap mid-day immediately clears downgraded status and re-enables auto capture.
            with patch.dict(os.environ, {"EVEROS_DAILY_WRITE_BUDGET": "0"}):
                st_zero = quota.DailyBudget(core.STATE, core.cfg()).status()
                self.assertFalse(st_zero["enabled"])
                self.assertFalse(st_zero["downgraded"])
                self.assertTrue(core.allow_auto_write())
            with patch.dict(os.environ, {"EVEROS_DAILY_WRITE_BUDGET": "10"}):
                st_raised = quota.DailyBudget(core.STATE, core.cfg()).status()
                self.assertTrue(st_raised["enabled"])
                self.assertFalse(st_raised["downgraded"])
                self.assertTrue(core.allow_auto_write())

            self.api.return_value = {"data": {"total_count": 5}}
            report, healthy = core.doctor_result()
            self.assertTrue(healthy)
            self.assertIn("mode=eco", report)
            self.assertIn("今日自动采集 2/2 批，已降级 curated", report)

            # Next CST day automatically restores eco capture and syncs deferred local-memory note!
            self.api.reset_mock()
            self.api.return_value = response("accumulated")
            with patch.object(quota.DailyBudget, "today", return_value="2099-01-01"):
                core.sync_local_memory()
                self.assertEqual(self.api.call_count, 1)
                self.assertIn(str(note), core.load_state(core.LOCALMEM_LEDGER))

            # Verify 0600 permissions (on POSIX) and zero private strings in state/quotas.
            quota_files = list((core.STATE / "quotas").iterdir())
            self.assertTrue(quota_files)
            for qf in quota_files:
                if os.name != "nt" and qf.suffix == ".json":
                    self.assertEqual(qf.stat().st_mode & 0o777, 0o600)
                if qf.is_file():
                    raw = qf.read_text(encoding="utf-8")
                    self.assertNotIn("test_owner", raw)
                    self.assertNotIn("test_key", raw)

        # Invalid config values mark doctor unhealthy with explicit diagnostics.
        with patch.dict(os.environ, {"EVEROS_WRITE_MODE": "invalid_mode", "EVEROS_DAILY_WRITE_BUDGET": "-9"}):
            self.api.return_value = {"data": {"total_count": 1}}
            bad_report, bad_healthy = core.doctor_result()
            self.assertFalse(bad_healthy)
            self.assertIn("EVEROS_WRITE_MODE", bad_report)
            self.assertIn("EVEROS_DAILY_WRITE_BUDGET", bad_report)

    def test_turn1_prompt_prebinding_coalesces_remember_and_dedupes_first_stop(self):
        # 1. Turn-1 UserPromptSubmit pre-binds deterministic cx_ ledger with 0 network calls.
        with patch.object(core, "search_items", return_value=[]), \
                contextlib.redirect_stdout(io.StringIO()):
            hook.on_prompt({
                "session_id": "t1_codex_sess",
                "prompt": "决定采用首轮预绑定方案",
                "cwd": str(self.root / "demo_repo"),
                "turn_id": "turn-1",
            })
        self.api.assert_not_called()
        sp = core.SESS_DIR / "t1_codex_sess.json"
        self.assertTrue(sp.is_file())
        pre = core.load_state(sp)
        self.assertTrue(pre.get("prebound"))
        self.assertTrue(pre["everos_session_id"].startswith("cx_"))
        self.assertEqual(pre.get("writes"), 0)
        self.assertEqual(pre.get("messages"), 0)
        self.assertFalse(pre.get("has_user"))
        self.assertFalse(pre.get("pending"))

        # Unwritten pre-bound ledger cannot be flushed before any write occurs.
        with self.assertRaisesRegex(ValueError, "尚未写入"):
            core.flush_memory("too early", conversation_id="t1_codex_sess")
        self.api.assert_not_called()

        # 2. Turn-1 memory_remember(conversation_id=...) BEFORE first Stop lands in the SAME everos_session_id!
        self.api.return_value = response("accumulated")
        receipt = core.remember("codex", "prebind", "采用首轮预绑定避免裂脑", "决定采用首轮预绑定方案",
                                conversation_id="t1_codex_sess")
        self.assertEqual(self.api.call_count, 1)
        self.assertEqual(self.api.call_args.args[1]["session_id"], pre["everos_session_id"])
        self.assertIn("session_id=" + pre["everos_session_id"], receipt)
        after_rem = core.load_state(sp)
        self.assertEqual(after_rem["writes"], 1)
        self.assertEqual(after_rem["messages"], 2)
        self.assertTrue(after_rem["pending"])
        self.assertTrue(after_rem["has_user"])
        self.assertEqual(after_rem["remember_turn"]["offset"], 0)

        # 3. Turn-1 Stop locks onto the SAME everos_session_id, clears prebound, and eco-dedupes the trailing reply!
        tpath = self.root / "t1_codex.jsonl"
        tpath.write_text(
            json.dumps(codex_message("user", "决定采用首轮预绑定方案"), ensure_ascii=False) + "\n"
            + json.dumps(codex_message("assistant", "长篇总结：" + ("细节" * 600), "final"), ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        core.write_turns({
            "session_id": "t1_codex_sess",
            "transcript_path": str(tpath),
            "hook_event_name": "Stop",
            "cwd": str(self.root / "demo_repo"),
        })
        self.assertEqual(self.api.call_count, 1)  # 0 extra /add calls thanks to Turn-1 eco dedup!
        after_stop = core.load_state(sp)
        self.assertEqual(after_stop["everos_session_id"], pre["everos_session_id"])
        self.assertNotIn("prebound", after_stop)
        self.assertEqual(after_stop["transcript_path"], str(tpath))
        self.assertEqual(after_stop["offset"], tpath.stat().st_size)

        # 4. EVEROS_WRITE_MODE=off skips pre-binding completely.
        with patch.dict(os.environ, {"EVEROS_WRITE_MODE": "off"}), \
                patch.object(core, "search_items", return_value=[]), \
                contextlib.redirect_stdout(io.StringIO()):
            hook.on_prompt({"session_id": "off_sess", "prompt": "hello", "turn_id": "t1"})
        self.assertFalse((core.SESS_DIR / "off_sess.json").exists())

        # 5. Pre-bound session WITHOUT Turn-1 remember still skips 0-user transcripts and upgrades historical timestamp.
        self.api.reset_mock()
        with patch.object(core, "search_items", return_value=[]), \
                contextlib.redirect_stdout(io.StringIO()):
            hook.on_prompt({"session_id": "no_rem_sess", "prompt": "check history", "turn_id": "t1"})
        zero_user = self.root / "zero_user.jsonl"
        zero_user.write_text(json.dumps(codex_message("assistant", "system note", "final")) + "\n", encoding="utf-8")
        core.write_turns({"session_id": "no_rem_sess", "transcript_path": str(zero_user), "hook_event_name": "Stop"})
        self.api.assert_not_called()

        dated = self.root / "dated.jsonl"
        dated.write_text(
            json.dumps({**codex_message("user", "历史对话"), "timestamp": "2026-10-10T01:00:00Z"}, ensure_ascii=False) + "\n"
            + json.dumps({**codex_message("assistant", "历史回复", "final"), "timestamp": "2026-10-10T01:00:05Z"}, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        core.write_turns({"session_id": "no_rem_sess", "transcript_path": str(dated), "hook_event_name": "Stop"})
        self.assertEqual(self.api.call_count, 1)
        upgraded = core.load_state(core.SESS_DIR / "no_rem_sess.json")
        self.assertTrue(upgraded["everos_session_id"].startswith("cx_20261010_"))
        self.assertNotIn("prebound", upgraded)

        # 6. Antigravity PreInvocation and MiMo --mimo-recall also pre-bind for Turn-1 remember coalescing.
        self.api.reset_mock()
        ag_sid = "01145a13-411a-40e1-aa3f-92645591a2a4"
        with patch.object(core, "search_items", return_value=[]), \
                patch.object(core, "profile_text", return_value=""), \
                patch.dict(os.environ, {"EVEROS_HOST": "antigravity", "EVEROS_HOOK_EVENT": "PreInvocation"}), \
                patch.object(sys, "argv", ["hook.py"]), \
                patch.object(sys, "stdin", io.StringIO(json.dumps({
                    "conversationId": ag_sid, "invocationNum": 0, "workspacePaths": [str(self.root / "ott_web")],
                    "lastUserInput": "<USER_REQUEST>\n首轮问题\n</USER_REQUEST>",
                }))), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(hook.main(), 0)
        ag_pre = core.load_state(core.SESS_DIR / f"{ag_sid}.json")
        self.assertTrue(ag_pre["everos_session_id"].startswith("ag_"))
        core.remember("antigravity", "ag_t1", "首轮结论", "首轮问题", conversation_id=ag_sid)
        self.assertEqual(self.api.call_args.args[1]["session_id"], ag_pre["everos_session_id"])

        self.api.reset_mock()
        with patch.object(core, "search_items", return_value=[]), \
                patch.object(core, "profile_text", return_value=""), \
                patch.object(sys, "argv", ["hook.py", "--mimo-recall"]), \
                patch.object(sys, "stdin", io.StringIO(json.dumps({
                    "session_id": "mimo_t1_sess", "query": "首轮问题", "first": True,
                }))), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(hook.main(), 0)
        mimo_pre = core.load_state(core.SESS_DIR / "mimo_t1_sess.json")
        self.assertTrue(mimo_pre["everos_session_id"].startswith("mc_"))
        core.remember("mimocode", "mimo_t1", "首轮结论", "首轮问题", conversation_id="mimo_t1_sess")
        self.assertEqual(self.api.call_args.args[1]["session_id"], mimo_pre["everos_session_id"])
        core.write_mimo_turns({
            "session_id": "mimo_t1_sess", "title": "新标题",
            "trajectory": [{"role": "user", "content": "第二轮"}, {"role": "assistant", "content": "回复"}],
        })
        self.assertEqual(self.api.call_args.args[1]["session_id"], mimo_pre["everos_session_id"])

    def test_prompt_blocks_echoes_conversation_id_on_subsequent_memory_injections_only_when_nonempty(self):
        item1 = [{"id": "m1", "ref": "em_" + "1" * 40, "kind": "episode", "text": "第一轮记忆",
                  "date": "2026-12-01", "source": "v2/episode", "truncated": False}]
        item2 = [{"id": "m2", "ref": "em_" + "2" * 40, "kind": "episode", "text": "第十轮记忆",
                  "date": "2026-12-02", "source": "v2/episode", "truncated": False}]
        with patch.object(core, "search_items", side_effect=[item1, item2, item2]):
            turn1 = hook.build_prompt_blocks("long_conv_42", "first question")
            turn2 = hook.build_prompt_blocks("long_conv_42", "tenth question")
            turn3 = hook.build_prompt_blocks("long_conv_42", "tenth question")
        mem1 = next(b for b in turn1 if b.startswith("【EverOS 相关记忆】"))
        self.assertNotIn("[conversation_id=long_conv_42]", mem1)
        self.assertTrue(any("conversation_id=long_conv_42" in b for b in turn1))

        self.assertEqual(len(turn2), 1)
        self.assertTrue(turn2[0].startswith("【EverOS 相关记忆】"))
        self.assertIn("[conversation_id=long_conv_42]", turn2[0].splitlines()[0])
        self.assertIn("第十轮记忆", turn2[0])

        # Empty/duplicate turn emits zero blocks (no spurious standalone conversation_id noise).
        self.assertEqual(turn3, [])


if __name__ == "__main__":
    unittest.main()
