"""Fault-injection regressions for read recovery; no real API or credentials."""
from __future__ import annotations

import http.client
import hashlib
import io
import json
import os
import threading
import time
import urllib.error
from pathlib import Path
from unittest.mock import patch

from test_core_regressions import IsolatedCore, core


def http_error(status, payload=None, stream=None):
    if stream is None:
        stream = io.BytesIO(json.dumps(payload or {"message": "temporary failure"}).encode())
    return urllib.error.HTTPError("https://memory.invalid/search", status, "test error",
                                  {"x-request-id": "synthetic-request"}, stream)


def episodes(identifier="recovered"):
    return {"data": {"episodes": [{"id": identifier, "summary": "synthetic answer", "score": .9}]}}


class TruncatedErrorBody(io.BytesIO):
    def read(self, size=-1):
        raise http.client.IncompleteRead(b"partial", 10)


class ReadResilienceTests(IsolatedCore):
    def test_malformed_primary_data_recovers_without_consuming_total_deadline(self):
        for malformed in ([{"unexpected": "array"}], {"episodes": [None]},
                          {"episodes": "not a list"}, {"episodes": ["not an object"]}):
            with self.subTest(data=malformed):
                self.api.reset_mock()
                self.api.side_effect = lambda path, body, timeout: (
                    {"data": malformed} if body["method"] == "agentic" else episodes())
                notices = []
                started = time.monotonic()
                items = core.search_items("synthetic question", kind="episodes", method="agentic",
                                          budget=1, notices=notices)
                self.assertEqual([item["id"] for item in items], ["recovered"])
                self.assertEqual([call.args[1]["method"] for call in self.api.call_args_list],
                                 ["agentic", "hybrid"])
                self.assertLess(time.monotonic() - started, .8)
                self.assertFalse(any("总时限" in notice for notice in notices))

    def test_incomplete_http_error_body_keeps_status_and_retries_safe_read(self):
        failure = core.read_failure(http_error(503, stream=TruncatedErrorBody()), {"method": "hybrid"})
        self.assertEqual(failure["status"], 503)
        self.assertTrue(failure["retryable"])
        self.api.side_effect = [http_error(503, stream=TruncatedErrorBody()), episodes()]
        results = core._read_jobs({"v2u": ("/api/v2/memory/search", {
            "query": "synthetic", "method": "hybrid", "user_id": "test_owner"})}, 1)
        self.assertEqual(results["v2u"]["episodes"][0]["id"], "recovered")
        self.assertEqual(self.api.call_count, 2)

    def test_truncated_200_response_retries_through_real_api_for_safe_read(self):
        self.net.side_effect = [TruncatedErrorBody(), io.BytesIO(json.dumps(episodes()).encode())]
        with patch.object(core, "api", self.real_api):
            items = core.search_items("synthetic", kind="episodes", method="hybrid", budget=1, strict=True)
        self.assertEqual([item["id"] for item in items], ["recovered"])
        self.assertEqual(self.net.call_count, 2)
        for call in self.net.call_args_list:
            request = call.args[0]
            self.assertTrue(request.full_url.endswith("/api/v2/memory/search"))
            self.assertEqual(json.loads(request.data)["method"], "hybrid")
        self.assertIn('"exception":"IncompleteRead"', core.LOG.read_text())

    def test_truncated_200_response_does_not_retry_memory_write(self):
        self.net.side_effect = lambda *args, **kwargs: TruncatedErrorBody()
        with patch.object(core, "api", self.real_api), self.assertRaises(http.client.IncompleteRead):
            core.post_messages("synthetic-write", [{"role": "user", "content": "synthetic content"}], ver="v2")
        self.assertEqual(self.net.call_count, 1)
        self.assertTrue(self.net.call_args.args[0].full_url.endswith("/api/v2/memory/add"))

    def test_422_is_not_retried_and_notice_identifies_http_error(self):
        def fake(path, body, timeout):
            if body["method"] == "agentic":
                raise http_error(422, {"detail": [{"type": "value_error", "loc": ["body", "query"],
                                                   "msg": "Invalid query"}]})
            return episodes()

        self.api.side_effect = fake
        notices = []
        items = core.search_items("synthetic", kind="episodes", method="agentic", budget=1, notices=notices)
        self.assertEqual([item["id"] for item in items], ["recovered"])
        self.assertEqual([call.args[1]["method"] for call in self.api.call_args_list], ["agentic", "hybrid"])
        self.assertTrue(any("HTTP 422" in notice and "hybrid" in notice for notice in notices))
        self.assertFalse(any("失败或超时" in notice for notice in notices))

    def test_503_retries_once_and_can_recover_without_changing_method(self):
        self.api.side_effect = [http_error(503), episodes()]
        items = core.search_items("synthetic", kind="episodes", method="hybrid", budget=1)
        self.assertEqual([item["id"] for item in items], ["recovered"])
        self.assertEqual(self.api.call_count, 2)
        self.assertTrue(all(call.args[1]["method"] == "hybrid" for call in self.api.call_args_list))

    def test_repeated_transient_failure_stops_after_one_retry(self):
        def unavailable(*args, **kwargs):
            raise http_error(503)

        self.api.side_effect = unavailable
        with self.assertRaises(core.APIResponseError):
            core.search_items("synthetic", kind="episodes", method="hybrid", budget=1, strict=True)
        self.assertEqual(self.api.call_count, 2)

    def test_failed_track_falls_back_before_slow_sibling_finishes(self):
        fallback_started = threading.Event()
        slow_finished = threading.Event()
        observed = []

        def fake(path, body, timeout):
            if body.get("agent_id"):
                fallback_started.wait(.4)
                slow_finished.set()
                return {"data": {"agent_cases": [{"id": "practice", "task_intent": "synthetic practice"}]}}
            if body["method"] == "agentic":
                raise http_error(422)
            observed.append(not slow_finished.is_set())
            fallback_started.set()
            return episodes()

        self.api.side_effect = fake
        items = core.search_items("synthetic", method="agentic", budget=1)
        self.assertEqual(observed, [True])
        self.assertEqual({item["id"] for item in items}, {"practice", "recovered"})
        self.assertEqual(sum(bool(call.args[1].get("agent_id")) for call in self.api.call_args_list), 1)

    def test_deadline_is_logged_and_request_text_identity_and_key_are_absent(self):
        release = threading.Event()
        late_logged = threading.Event()
        original_log = core.log

        def log(message):
            original_log(message)
            if '"status":"late_result"' in message:
                late_logged.set()

        def slow(path, body, timeout):
            release.wait(1)
            return episodes()

        self.api.side_effect = slow
        self.stack.enter_context(patch.object(core, "log", side_effect=log))
        try:
            results = core._read_jobs({"v2u": ("/api/v2/memory/search", {
                "query": "private_question_needle", "user_id": "test_owner", "method": "agentic"})}, .04)
            self.assertNotIn("v2u", results)
            self.assertEqual(results.failures["v2u"]["kind"], "deadline")
            log = core.LOG.read_text()
            self.assertIn('"status":"deadline"', log)
            self.assertIn('"method":"agentic"', log)
            for private in ("private_question_needle", "test_owner", "test_key"):
                self.assertNotIn(private, log)
        finally:
            release.set()
            self.assertTrue(late_logged.wait(1))
        # Late transport success must not be counted as accepted query success.
        events = [json.loads(line[line.index("{"):]) for line in core.LOG.read_text().splitlines()]
        self.assertEqual({event["status"] for event in events}, {"deadline", "late_result"})
        self.assertEqual(len({event["operation"] for event in events}), 1)

    def test_validation_error_projection_omits_echoed_inputs_and_credentials(self):
        body = {"query": "private_question_needle", "user_id": "test_owner", "method": "hybrid"}
        payload = {"detail": [{"type": "value_error", "loc": ["body", "query"],
                               "msg": "private_question_needle test_owner test_key Bearer fakecredential",
                               "input": {"secret_input": "must_not_be_logged"}}]}
        self.api.side_effect = http_error(422, payload)
        results = core._read_jobs({"v2u": ("/api/v2/memory/search", body)}, 1)
        self.assertEqual(results.failures["v2u"]["status"], 422)
        log = core.LOG.read_text()
        for private in ("private_question_needle", "test_owner", "test_key", "fakecredential",
                        "must_not_be_logged", "secret_input"):
            self.assertNotIn(private, log)
        self.assertIn("value_error", log)

    def test_shared_operation_correlates_both_tracks_and_fallback(self):
        def fake(path, body, timeout):
            if body.get("agent_id"):
                return {"data": {"agent_cases": [{"id": "practice", "task_intent": "synthetic practice"}]}}
            if body["method"] == "agentic":
                raise http_error(422)
            return episodes()

        self.api.side_effect = fake
        core.search_items("synthetic", method="agentic", budget=1)
        events = [json.loads(line[line.index("{"):]) for line in core.LOG.read_text().splitlines()]
        self.assertEqual(len(events), 3)
        self.assertEqual(len({event["operation"] for event in events}), 1)
        self.assertEqual({(event["track"], event["method"]) for event in events},
                         {("v2u", "agentic"), ("v2a", "agentic"), ("v2u", "hybrid")})

    def test_request_id_header_cannot_bypass_known_secret_redaction(self):
        error = http_error(422)
        error.headers["x-request-id"] = "test_key"
        self.api.side_effect = error
        core._read_jobs({"v2u": ("/api/v2/memory/search", {
            "query": "synthetic", "method": "hybrid", "user_id": "test_owner"})}, 1)
        self.assertNotIn("test_key", core.LOG.read_text())

    def test_error_free_text_is_omitted_for_repr_json_escapes_and_overlapping_secrets(self):
        query = "test_owner\nprivate_line_needle\\quoted 'payload'"
        body = {"query": query, "user_id": "test_owner", "method": "hybrid"}
        for echoed in (query, repr(query), json.dumps(query), query.replace("test_owner", "[redacted]")):
            for payload in (
                    {"message": echoed}, {"detail": echoed}, {"error": echoed},
                    {"detail": [{"type": "value_error", "loc": ["body", "query"], "msg": echoed, "input": query}]},
                    {"error": {"code": "InvalidParameter", "param": "query", "message": echoed}}):
                with self.subTest(echo=echoed, payload=payload):
                    failure = core.read_failure(http_error(422, payload), body)
                    stored = json.dumps(failure)
                    for private in ("private_line_needle", "test_owner", "quoted", "payload"):
                        self.assertNotIn(private, stored)
                    self.assertNotIn("message", failure)
                    if isinstance(failure.get("detail"), list):
                        self.assertEqual(failure["detail"], [{"type": "value_error", "loc": ["body", "query"]}])
                    else:
                        self.assertNotIn("detail", failure)

    def test_unknown_diagnostic_symbols_cannot_carry_private_identifier_text(self):
        private = "identifier_shaped_private_payload"
        payload = {"code": private, "type": private, "param": private, "loc": ["body", private],
                   "detail": [{"type": private, "loc": ["body", private], "msg": private}]}
        failure = core.read_failure(http_error(422, payload), {"query": "synthetic"})
        for key in ("code", "type", "param", "loc", "detail"):
            self.assertNotIn(key, failure)
        self.assertNotIn(private, json.dumps(failure))

    def test_known_error_codes_and_structured_validation_fields_remain_useful(self):
        for code in ("InvalidParameter", "PROVIDER_NOT_CONFIGURED", "INVALID_INPUT", "validation_error", 422):
            with self.subTest(code=code):
                payload = {"error": {"code": code, "param": "private_param_needle", "message": "private_message_needle",
                                      "detail": [{"type": "value_error", "loc": ["body", "filters", 123456789],
                                                  "msg": "private_message_needle"}]}}
                failure = core.read_failure(http_error(422, payload), {"query": "synthetic"})
                self.assertEqual(failure["code"], code)
                self.assertNotIn("param", failure)
                self.assertEqual(failure["detail"], [{"type": "value_error", "loc": ["body", "filters", "[index]"]}])
                self.assertNotIn("needle", json.dumps(failure))
                self.assertNotIn("123456789", json.dumps(failure))

    def test_request_id_keeps_only_a_digest_even_for_arbitrary_echoed_text(self):
        echoed = "private_header_needle\n" + repr("test_owner\nprivate query")
        error = http_error(422)
        error.headers["x-request-id"] = echoed
        failure = core.read_failure(error, {"query": "synthetic"})
        self.assertNotIn("request_id", failure)
        self.assertEqual(failure["request_id_sha256"], hashlib.sha256(echoed.encode()).hexdigest())
        for private in ("private_header_needle", "test_owner", "private query"):
            self.assertNotIn(private, json.dumps(failure))

    def test_rotation_denied_still_appends_then_recovers_on_next_write(self):
        core.LOG.parent.mkdir(parents=True, exist_ok=True)
        core.LOG.write_text("old record\n" + "x" * 1_000_001)
        with patch.object(Path, "replace", side_effect=PermissionError("reader denies replacement")):
            core.log("kept during denied rotation")
        self.assertIn("kept during denied rotation", core.LOG.read_text())
        core.log("rotation recovered")
        self.assertIn("rotation recovered", core.LOG.read_text())
        self.assertIn("kept during denied rotation", core.LOG.with_suffix(".log.1").read_text())

    def test_open_log_reader_does_not_lose_current_or_following_event(self):
        core.LOG.parent.mkdir(parents=True, exist_ok=True)
        core.LOG.write_text("old record\n" + "x" * 1_000_001)
        with core.LOG.open("r", encoding="utf-8") as reader:
            core.log("event while reader holds log")
            self.assertIn("event while reader holds log", core.LOG.read_text())
            self.assertEqual(reader.readline(), "old record\n")
        core.log("event after reader closes")
        retained = core.LOG.read_text()
        backup = core.LOG.with_suffix(".log.1")
        if backup.exists():
            retained += backup.read_text()
        self.assertIn("event while reader holds log", retained)
        self.assertIn("event after reader closes", retained)

    def test_long_query_never_sends_a_truncation_suffix_beyond_transport_limit(self):
        self.api.return_value = {"data": {}}
        query = "历史查询" * 200
        core.search_items(query, method="agentic", budget=1)
        self.assertGreaterEqual(self.api.call_count, 2)
        for call in self.api.call_args_list:
            transmitted = call.args[1]["query"]
            self.assertEqual(transmitted, query[:500])
            self.assertLessEqual(len(transmitted), 500)

    def test_context_input_contract_validation_and_dual_track_routing(self):
        for bad in (
            {"query": "q", "method": "vector"},
            {"query": "q", "method": "context", "top_k": 0},
            {"query": "q", "method": "context", "top_k": 101},
            {"query": "q", "method": "context", "top_k": True},
            {"query": "q", "method": "context", "include_profile": 1},
            {"query": "q", "method": "context", "filters": ["bad"]},
            {"query": "q", "method": "context", "app_id": 123},
            {"query": "q", "method": "context", "project_id": 456},
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                core.search_items(**bad)
        self.api.assert_not_called()

        for top_k in (-1, 1, 100):
            self.api.reset_mock()

            def fake_dual(path, body, timeout):
                if path == "/api/v2/memory/context":
                    return {"data": {"episodes": [
                        {"id": "e1", "summary": "ctx", "timestamp": "2026-12-01", "cited": True}]}}
                return {"data": {"agent_cases": [{"id": "c1", "task_intent": "t", "key_insight": "k"}]}}

            self.api.side_effect = fake_dual
            with self.subTest(top_k=top_k):
                items = core.search_items(
                    "  topic shift  ", top_k=top_k, kind="all", include_profile=True,
                    method="context", budget=1, app_id=" app-1 ", project_id="   ",
                    filters={"memory_types": ["episodic_memory"]},
                )
            self.assertTrue(any(it.get("cited") is True for it in items))
            by_path = {call.args[0]: call.args[1] for call in self.api.call_args_list}
            self.assertEqual(set(by_path), {"/api/v2/memory/context", "/api/v2/memory/search"})
            ctx = by_path["/api/v2/memory/context"]
            self.assertEqual(ctx, {
                "user_id": "test_owner",
                "query": "topic shift",
                "method": "context",
                "top_k": top_k,
                "include_profile": True,
                "app_id": "app-1",
                "filters": {"memory_types": ["episodic_memory"]},
            })
            self.assertNotIn("agent_id", ctx)
            self.assertNotIn("min_score", ctx)
            self.assertNotIn("project_id", ctx)
            v2a = by_path["/api/v2/memory/search"]
            self.assertEqual(v2a["method"], "agentic")
            self.assertEqual(v2a["agent_id"], "test_owner_agent")

        # Empty filters dict is omitted.
        self.api.reset_mock()
        self.api.side_effect = None
        self.api.return_value = episodes()
        core.search_items("q", kind="episodes", method="context", budget=1, filters={})
        self.assertNotIn("filters", self.api.call_args.args[1])

    def test_context_practices_and_v1_routing_emit_notices(self):
        self.api.return_value = {"data": {"agent_cases": [{"id": "c1", "task_intent": "t", "key_insight": "k"}]}}
        notices = []
        items = core.search_items("how we did it", kind="practices", method="context", budget=1, notices=notices)
        self.assertEqual([it["id"] for it in items], ["c1"])
        self.assertEqual(self.api.call_count, 1)
        self.assertEqual(self.api.call_args.args[0], "/api/v2/memory/search")
        self.assertEqual(self.api.call_args.args[1]["method"], "agentic")
        self.assertTrue(any("做法记忆不支持 context 检索" in n and "agentic" in n for n in notices))

        self.api.reset_mock()
        self.api.return_value = {"data": {"episodes": [{"id": "v1-1", "summary": "legacy", "score": 0.9}]}}
        notices = []
        with patch.dict(os.environ, {"EVEROS_API_VERSION": "v1"}):
            items = core.search_items("legacy q", kind="episodes", method="context", budget=1, notices=notices)
        self.assertEqual([it["id"] for it in items], ["v1-1"])
        self.assertEqual(self.api.call_args.args[0], "/api/v1/memories/search")
        self.assertEqual(self.api.call_args.args[1]["method"], "hybrid")
        self.assertTrue(any("v1" in n and "context 不可用" in n and "hybrid" in n for n in notices))

    def test_context_hybrid_fallback_targets_search_and_strips_context_only_fields(self):
        def fake(path, body, timeout):
            if path == "/api/v2/memory/context":
                return {"data": {"episodes": []}}
            if path == "/api/v2/memory/search":
                self.assertNotIn("app_id", body)
                self.assertNotIn("project_id", body)
                self.assertEqual(body["method"], "hybrid")
                self.assertEqual(body["min_score"], 0.42)
                self.assertEqual(body["include_profile"], True)
                self.assertEqual(body["filters"], {"tag": "x"})
                return episodes()
            raise AssertionError(f"unexpected path {path}")

        self.api.side_effect = fake
        notices = []
        with patch.dict(os.environ, {"EVEROS_MIN_SCORE": "0.42"}):
            items = core.search_items(
                "synthetic", kind="episodes", include_profile=True, method="context",
                budget=1, notices=notices, app_id="app-1", project_id="proj-1", filters={"tag": "x"},
            )
        self.assertEqual([it["id"] for it in items], ["recovered"])
        self.assertEqual([c.args[0] for c in self.api.call_args_list],
                         ["/api/v2/memory/context", "/api/v2/memory/search"])
        self.assertTrue(any("context" in n and "hybrid" in n for n in notices))

    def test_self_hosted_404_405_501_downgrades_context_to_agentic_then_hybrid(self):
        for status in (404, 405, 501):
            with self.subTest(status=status):
                self.api.reset_mock()

                def fake_agentic_hit(path, body, timeout):
                    if path == "/api/v2/memory/context":
                        raise http_error(status)
                    self.assertEqual(path, "/api/v2/memory/search")
                    self.assertNotIn("app_id", body)
                    self.assertNotIn("project_id", body)
                    self.assertNotIn("min_score", body)
                    return episodes("from-agentic")

                self.api.side_effect = fake_agentic_hit
                notices = []
                items = core.search_items("synthetic", kind="episodes", method="context",
                                          budget=1, notices=notices, app_id="app-1", project_id="proj-1")
                self.assertEqual([it["id"] for it in items], ["from-agentic"])
                self.assertEqual([(c.args[0], c.args[1]["method"]) for c in self.api.call_args_list],
                                 [("/api/v2/memory/context", "context"), ("/api/v2/memory/search", "agentic")])
                self.assertTrue(any(f"HTTP {status}" in n and "已降级 agentic" in n for n in notices))

        # Downgraded agentic returns empty -> falls back to hybrid.
        self.api.reset_mock()

        def fake_empty_then_hybrid(path, body, timeout):
            if path == "/api/v2/memory/context":
                raise http_error(404)
            if body["method"] == "agentic":
                return {"data": {"episodes": []}}
            return episodes("from-hybrid")

        self.api.side_effect = fake_empty_then_hybrid
        notices = []
        items = core.search_items("synthetic", kind="episodes", method="context", budget=1, notices=notices)
        self.assertEqual([it["id"] for it in items], ["from-hybrid"])
        self.assertEqual([(c.args[0], c.args[1]["method"]) for c in self.api.call_args_list],
                         [("/api/v2/memory/context", "context"),
                          ("/api/v2/memory/search", "agentic"),
                          ("/api/v2/memory/search", "hybrid")])
        self.assertTrue(any("context" in n and "HTTP 404" in n and "agentic" in n and "hybrid" in n for n in notices))

        # Downgraded agentic returns valid empty, then hybrid hits quota_exceeded -> preserve valid empty result.
        import quota
        self.api.reset_mock()

        def fake_empty_then_quota(path, body, timeout):
            if path == "/api/v2/memory/context":
                raise http_error(404)
            if body["method"] == "agentic":
                return {"data": {"episodes": []}}
            raise quota.QuotaError("retrieval", 0)

        self.api.side_effect = fake_empty_then_quota
        items = core.search_items("synthetic", kind="episodes", method="context", budget=1, strict=True)
        self.assertEqual(items, [])

        # Downgraded agentic fails (500), then hybrid hits quota_exceeded -> preserve quota_exceeded.
        self.api.reset_mock()

        def fake_fail_then_quota(path, body, timeout):
            if path == "/api/v2/memory/context":
                raise http_error(404)
            if body["method"] == "agentic":
                raise http_error(500)
            raise quota.QuotaError("retrieval", 0)

        self.api.side_effect = fake_fail_then_quota
        with self.assertRaises(quota.QuotaError):
            core.search_items("synthetic", kind="episodes", method="context", budget=1, strict=True)

        # Downgraded agentic itself hits quota_exceeded -> stop without hybrid fallback.
        self.api.reset_mock()

        def fake_agentic_quota(path, body, timeout):
            if path == "/api/v2/memory/context":
                raise http_error(404)
            raise quota.QuotaError("retrieval", 0)

        self.api.side_effect = fake_agentic_quota
        with self.assertRaises(quota.QuotaError):
            core.search_items("synthetic", kind="episodes", method="context", budget=1, strict=True)
        self.assertEqual(self.api.call_count, 2)

    def test_context_quota_exceeded_circuit_breaker_never_falls_back(self):
        from test_quota import refusal
        import quota

        self.net.side_effect = refusal("retrieval")
        with patch.object(core, "api", self.real_api):
            with self.assertRaises(quota.QuotaError) as first:
                core.search_items("synthetic", kind="episodes", method="context", budget=1, strict=True)
            self.assertFalse(first.exception.cached)
            with self.assertRaises(quota.QuotaError) as second:
                core.search_items("synthetic", kind="episodes", method="context", budget=1, strict=True)
            self.assertTrue(second.exception.cached)
        self.assertEqual(self.net.call_count, 1)

    def test_cited_extraction_and_format_items_with_ids_rendering(self):
        self.api.return_value = {"data": {"episodes": [
            {"id": "ep-cited", "summary": "cited fact", "timestamp": "2026-12-01", "cited": True},
            {"id": "ep-plain", "summary": "plain fact", "timestamp": "2026-12-01", "cited": False},
        ]}}
        items = core.search_items("q", kind="episodes", method="context", budget=1)
        by_id = {it["id"]: it for it in items}
        self.assertIs(by_id["ep-cited"].get("cited"), True)
        self.assertNotIn("cited", by_id["ep-plain"])
        rendered, shown = core.format_items_with_ids(items, limit=4000)
        self.assertIn("[2026-12-01] [cited] cited fact", rendered)
        self.assertIn("[2026-12-01] plain fact", rendered)
        self.assertNotIn("[cited] plain fact", rendered)
        self.assertEqual(len(shown), 2)

        # Without date or ref, [cited] sits right after kind label and respects limit.
        no_meta = [{"id": "x", "kind": "episode", "text": "only cited", "cited": True}]
        rendered_no_meta, _ = core.format_items_with_ids(no_meta, limit=4000)
        self.assertEqual(rendered_no_meta, "- [cited] only cited")
        bounded, _ = core.format_items_with_ids(no_meta, limit=10)
        self.assertEqual(bounded, "")

    def test_context_uses_180s_budget_and_deadline_notice_reports_context_slash_hybrid(self):
        fake_results = core.ReadResults()
        fake_results["v2u"] = {}
        with patch.object(core.time, "monotonic", return_value=100.0), \
                patch.object(core, "_agentic_jobs",
                             return_value=(fake_results, {"v2u": "context"})) as agentic_jobs:
            core.search_items("history", kind="episodes", method="context")
        _, deadline, reserve, _ = agentic_jobs.call_args.args
        self.assertEqual(deadline, 280.0)
        self.assertEqual(reserve, core.FALLBACK_TIMEOUT)
        self.assertEqual(agentic_jobs.call_args.kwargs["total_budget"], 180.0)

        release1 = threading.Event()
        release2 = threading.Event()

        def slow(path, body, timeout):
            if body.get("agent_id"):
                return {"data": {"agent_cases": [{"id": "fast-case", "task_intent": "t", "key_insight": "k"}]}}
            if body.get("method") == "hybrid":
                return episodes("from-hybrid")
            release1.wait(1)
            return episodes()

        self.api.side_effect = slow
        notices = []
        try:
            items = core.search_items("history", kind="all", method="context", budget=.3, notices=notices)
            self.assertEqual({it["id"] for it in items}, {"from-hybrid", "fast-case"})
            self.assertTrue(any("context 超过检索时限" in n and "已回退 hybrid" in n for n in notices), notices)

            pending_notices = []
            def blocked_read(*args, **kwargs):
                release2.wait(1)
                return core.ReadResults()

            with patch.object(core, "_read_jobs", side_effect=blocked_read):
                core._agentic_jobs(
                    {"v2u": ("/api/v2/memory/context", {"query": "history", "user_id": "test_owner",
                                                        "method": "context", "top_k": 5})},
                    time.monotonic() + .02, .005, pending_notices, primary_budget=1.0, total_budget=1.0,
                )
            self.assertTrue(any("context / hybrid 检索超过总时限" in n for n in pending_notices), pending_notices)
        finally:
            release1.set()
            release2.set()

    def test_context_cited_episodes_relay_to_practices_hybrid_when_v2a_misses(self):
        seen = []

        def fake_relay_hit(path, body, timeout):
            seen.append((path, dict(body)))
            if path == "/api/v2/memory/context":
                return {"data": {"episodes": [
                    {"id": "e1", "subject": "R7 租约熔断与重试限制",
                     "summary": "组件 A 受 R7 租约限制关闭了自动重试",
                     "timestamp": "2026-12-01", "cited": True},
                    {"id": "e2", "subject": "无关背景", "summary": "非引用背景",
                     "timestamp": "2026-12-01", "cited": False},
                ]}}
            if body.get("agent_id"):
                if "R7 租约熔断与重试限制" in body["query"]:
                    self.assertEqual(body["method"], "hybrid")
                    self.assertLessEqual(len(body["query"]), 500)
                    return {"data": {"agent_cases": [
                        {"id": "c-relay-hi", "task_intent": "排查 R7 租约导致重试失效",
                         "key_insight": "检查租约版本后再决定是否恢复重试", "score": 0.82},
                        {"id": "c-relay-lo", "task_intent": "低分噪声做法",
                         "key_insight": "不应通过 0.55 门槛", "score": 0.30},
                    ]}}
                return {"data": {"agent_cases": []}}
            raise AssertionError(f"unexpected call {path} {body}")

        self.api.side_effect = fake_relay_hit
        notices = []
        items = core.search_items("为什么之前关了自动重试", kind="all", method="context", budget=5, notices=notices)
        ids = [it["id"] for it in items]
        self.assertIn("e1", ids)
        self.assertIn("c-relay-hi", ids)
        self.assertNotIn("c-relay-lo", ids)
        self.assertTrue(any("已结合 context 核心引用线索接力补查做法记忆" in n for n in notices), notices)
        relay_calls = [b for p, b in seen if p == "/api/v2/memory/search" and "R7 租约熔断与重试限制" in b["query"]]
        self.assertEqual(len(relay_calls), 1)

        # Low-score-only relay results (< AGENT_MIN_SCORE) are filtered without emitting a false relay notice.
        self.api.reset_mock()

        def fake_relay_low_only(path, body, timeout):
            if path == "/api/v2/memory/context":
                return {"data": {"episodes": [
                    {"id": "e1", "subject": "R7 租约熔断", "summary": "组件 A 限制",
                     "timestamp": "2026-12-01", "cited": True},
                ]}}
            if body.get("agent_id") and "R7 租约熔断" in body["query"]:
                return {"data": {"agent_cases": [
                    {"id": "c-low", "task_intent": "noise", "key_insight": "low", "score": 0.25},
                ]}}
            return {"data": {"agent_cases": []}}

        self.api.side_effect = fake_relay_low_only
        low_notices = []
        low_items = core.search_items("为什么关重试", kind="all", method="context", budget=5, notices=low_notices)
        self.assertEqual([it["id"] for it in low_items], ["e1"])
        self.assertFalse(any("接力补查做法记忆" in n for n in low_notices), low_notices)

    def test_context_practice_relay_respects_guards_and_never_runs_on_quota_or_existing_hits(self):
        # 1. No cited=True episodes -> no relay.
        seen = []

        def no_cited(path, body, timeout):
            seen.append((path, dict(body)))
            if path == "/api/v2/memory/context":
                return {"data": {"episodes": [
                    {"id": "e1", "subject": "普通背景", "summary": "未标记 cited",
                     "timestamp": "2026-12-01", "cited": False},
                ]}}
            return {"data": {"agent_cases": []}}

        self.api.side_effect = no_cited
        core.search_items("普通问题", kind="all", method="context", budget=5)
        self.assertFalse(any("普通背景" in b["query"] for _, b in seen))

        # 2. v2a failed with quota_exceeded -> NEVER fires relay.
        seen.clear()

        def v2a_quota(path, body, timeout):
            seen.append((path, dict(body)))
            if path == "/api/v2/memory/context":
                return {"data": {"episodes": [
                    {"id": "e1", "subject": "敏感线索", "summary": "带 cited",
                     "timestamp": "2026-12-01", "cited": True},
                ]}}
            raise core.quota.QuotaError("retrieval", 0)

        self.api.side_effect = v2a_quota
        items = core.search_items("配额边界问题", kind="all", method="context", budget=5)
        self.assertEqual([it["id"] for it in items], ["e1"])
        self.assertFalse(any("敏感线索" in b["query"] for _, b in seen))

        # 3. Remaining budget <= 0.5s -> skips relay without overshooting budget.
        seen.clear()

        def tight_budget(path, body, timeout):
            seen.append((path, dict(body)))
            if path == "/api/v2/memory/context":
                return {"data": {"episodes": [
                    {"id": "e1", "subject": "预算边界线索", "summary": "带 cited",
                     "timestamp": "2026-12-01", "cited": True},
                ]}}
            return {"data": {"agent_cases": []}}

        self.api.side_effect = tight_budget
        core.search_items("短预算", kind="all", method="context", budget=0.4)
        self.assertFalse(any("预算边界线索" in b["query"] for _, b in seen))

        # 4. kind="episodes" -> never touches v2a relay.
        seen.clear()
        core.search_items("只查事件", kind="episodes", method="context", budget=5)
        self.assertEqual([p for p, _ in seen], ["/api/v2/memory/context"])


if __name__ == "__main__":
    import unittest
    unittest.main()
