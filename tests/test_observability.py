import os
import tempfile
import unittest
import warnings

from observability import ProxyObservability
from router import Attempt
from routing_trace import RoutingTrace


def make_attempt(
    request_id,
    *,
    provider="alpha",
    key_index=0,
    provider_model="alpha-model",
    upstream_format="chat_completions",
):
    return Attempt(
        request_id=request_id,
        attempt_no=1,
        provider=provider,
        key_index=key_index,
        key="secret-key",
        url="https://alpha.example/v1/chat/completions",
        headers={"Authorization": "Bearer secret-key"},
        provider_model=provider_model,
        upstream_format=upstream_format,
    )


class ObservabilityTests(unittest.TestCase):
    def test_inflight_request_after_hot_swap_persists_to_new_history(self):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        path = os.path.join(tmp.name, "history.sqlite3")
        cfg = {
            "observability": {
                "history": {
                    "enabled": True,
                    "path": path,
                    "sync_mode": True,
                    "retention_days": 30,
                },
                "usage_statistics": {
                    "enabled": True,
                    "reporting_timezone": "UTC",
                },
            }
        }
        old = ProxyObservability(cfg)
        old.record_request_start(
            "req-hot-swap",
            client_format="chat_completions",
            endpoint="chat_completions",
            model="client-model",
            stream=False,
            path="/v1/chat/completions",
        )
        old.record_attempt(
            "req-hot-swap",
            make_attempt("req-hot-swap"),
            outcome="success",
            usage={"input_tokens": 4, "output_tokens": 6, "total_tokens": 10},
        )
        new = ProxyObservability(cfg)

        new.migrate_counters_from(old)
        old.record_request_end("req-hot-swap", status_code=200)

        self.assertIsNotNone(new.get_request("req-hot-swap"))
        self.assertEqual(
            new.usage_statistics_summary(range_name="all")["summary"]["requests"],
            1,
        )

    def test_request_routing_trace_is_snapshotted_and_redacts_secrets(self):
        obs = ProxyObservability({"observability": {"history": {"enabled": False}}})
        trace = RoutingTrace()
        obs.record_request_start(
            "req-trace",
            client_format="anthropic_messages",
            endpoint="messages",
            model="client-model",
            stream=True,
            path="/v1/messages",
            routing_trace=trace,
        )
        trace.record(
            "selected",
            stage="routing",
            provider="requesty",
            key="raw-secret-key",
            key_id="safe-id",
            provider_model="deepseek/deepseek-v4-flash",
        )
        obs.record_request_end("req-trace", status_code=200)

        item = obs.snapshot()["recent_requests"][0]
        self.assertEqual(item["routing_trace"][0]["code"], "selected")
        self.assertEqual(item["routing_trace"][0]["key"], "***")
        self.assertNotIn("raw-secret-key", str(item))

    def test_records_request_attempt_and_recent_snapshot(self):
        obs = ProxyObservability(
            {
                "observability": {"recent_requests_limit": 2},
                "providers": {"alpha": {"pricing": {"input_per_million": 1.0, "output_per_million": 2.0}}},
            }
        )
        attempt = Attempt(
            request_id="req-1",
            attempt_no=1,
            provider="alpha",
            key_index=0,
            key="secret-key",
            url="https://alpha.example/v1/chat/completions",
            headers={"Authorization": "Bearer secret-key"},
            provider_model="alpha-model",
            upstream_format="chat_completions",
        )

        obs.record_request_start(
            "req-1",
            client_format="chat_completions",
            endpoint="chat_completions",
            model="client-model",
            stream=False,
            path="/v1/chat/completions",
        )
        obs.record_first_byte("req-1", 123)
        obs.record_attempt("req-1", attempt, outcome="success", usage={"prompt_tokens": 4, "completion_tokens": 6})
        obs.record_request_end("req-1", status_code=200)

        snap = obs.snapshot()

        self.assertEqual(snap["counters"]["requests_total"], 1)
        self.assertEqual(snap["counters"]["requests_success"], 1)
        self.assertEqual(snap["counters"]["attempts_success"], 1)
        self.assertEqual(snap["counters"]["by_provider"]["alpha"]["success"], 1)
        self.assertEqual(snap["counters"]["usage"]["input_tokens"], 4)
        self.assertEqual(snap["counters"]["usage"]["output_tokens"], 6)
        self.assertEqual(snap["counters"]["usage"]["total_tokens"], 10)
        self.assertAlmostEqual(snap["counters"]["usage"]["cost_usd"], 0.000016)
        self.assertEqual(snap["counters"]["by_provider"]["alpha"]["usage"]["total_tokens"], 10)
        self.assertEqual(snap["counters"]["by_model_usage"]["client-model"]["output_tokens"], 6)
        self.assertEqual(
            snap["recent_requests"][0]["usage"],
            {
                "input_tokens": 4,
                "uncached_input_tokens": 4,
                "cached_input_tokens": 0,
                "cache_write_tokens": 0,
                "output_tokens": 6,
                "reasoning_tokens": 0,
                "total_tokens": 10,
            },
        )
        self.assertEqual(snap["recent_requests"][0]["first_byte_ms"], 123)
        self.assertAlmostEqual(snap["recent_requests"][0]["cost_usd"], 0.000016)
        self.assertEqual(snap["recent_requests"][0]["attempts"][0]["provider"], "alpha")
        self.assertEqual(snap["recent_requests"][0]["attempts"][0]["provider_model"], "alpha-model")
        self.assertEqual(snap["recent_requests"][0]["attempts"][0]["usage"], snap["recent_requests"][0]["usage"])
        self.assertEqual(snap["recent_requests"][0]["attempts"][0]["key_masked"], "se**ey")
        self.assertEqual(len(snap["recent_requests"][0]["attempts"][0]["key_id"]), 10)
        self.assertNotIn("secret-key", str(snap))

    def test_first_event_latency_stats_include_recent_timeout_floor(self):
        obs = ProxyObservability(
            {"observability": {"recent_requests_limit": 20, "history": {"enabled": False}}}
        )
        for index, latency_ms in enumerate((4309, 10516, 23302, 24540)):
            request_id = f"req-success-{index}"
            obs.record_request_start(
                request_id,
                client_format="responses",
                endpoint="responses",
                model="gpt-5.6-sol",
                stream=True,
                path="/v1/responses",
                request_profile="reasoning+structured_output",
            )
            obs.record_attempt(
                request_id,
                make_attempt(request_id, provider="tken", provider_model="gpt-5.6-sol", upstream_format="responses"),
                outcome="success",
                duration_ms=latency_ms + 1000,
                first_event_ms=latency_ms,
            )
            obs.record_request_end(request_id, status_code=200)

        initial_stats = obs.first_event_latency_stats(
            "tken", "gpt-5.6-sol", "reasoning+structured_output"
        )
        self.assertEqual(initial_stats["recent_timeout_count"], 0)

        for index, duration_ms in enumerate((35000, 35120)):
            request_id = f"req-timeout-{index}"
            obs.record_request_start(
                request_id,
                client_format="responses",
                endpoint="responses",
                model="gpt-5.6-sol",
                stream=True,
                path="/v1/responses",
                request_profile="reasoning+structured_output",
            )
            obs.record_attempt(
                request_id,
                make_attempt(request_id, provider="tken", provider_model="gpt-5.6-sol", upstream_format="responses"),
                outcome="failed",
                error_type="first_event_timeout",
                reason="first_event_timeout",
                duration_ms=duration_ms,
            )
            obs.record_request_end(request_id, status_code=504)

        stats = obs.first_event_latency_stats(
            "tken", "gpt-5.6-sol", "reasoning+structured_output"
        )

        self.assertEqual(stats["count"], 4)
        self.assertEqual(stats["p95_ms"], 24540)
        self.assertEqual(stats["recent_timeout_count"], 2)
        self.assertEqual(stats["timeout_floor_ms"], 35120)

    def test_sqlite_history_restores_recent_requests_on_restart(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            cfg = {
                "observability": {
                    "recent_requests_limit": 5,
                    "history": {"enabled": True, "path": os.path.join(tmp, "history.sqlite3"), "sync_mode": True},
                },
            }
            obs = ProxyObservability(cfg)
            obs.record_request_start(
                "req-restore",
                client_format="chat_completions",
                endpoint="chat_completions",
                model="client-model",
                stream=False,
                path="/v1/chat/completions",
            )
            obs.record_first_byte("req-restore", 77)
            obs.record_attempt("req-restore", make_attempt("req-restore", provider="alpha"), outcome="success")
            obs.record_request_end("req-restore", status_code=200)

            restored = ProxyObservability(cfg)
            snap = restored.snapshot()

            self.assertEqual(snap["counters"]["requests_total"], 1)
            self.assertEqual([item["request_id"] for item in snap["recent_requests"]], ["req-restore"])
            self.assertEqual(snap["recent_requests"][0]["first_byte_ms"], 77)
            self.assertEqual(snap["recent_requests"][0]["attempts"][0]["provider"], "alpha")

    def test_sqlite_history_queries_close_connections(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            cfg = {
                "observability": {
                    "recent_requests_limit": 5,
                    "history": {"enabled": True, "path": os.path.join(tmp, "history.sqlite3"), "sync_mode": True},
                },
            }
            obs = ProxyObservability(cfg)
            obs.record_request_start(
                "req-close",
                client_format="chat_completions",
                endpoint="chat_completions",
                model="client-model",
                stream=False,
                path="/v1/chat/completions",
            )
            obs.record_attempt("req-close", make_attempt("req-close"), outcome="success")
            obs.record_request_end("req-close", status_code=200)

            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always", ResourceWarning)
                restored = ProxyObservability(cfg)
                restored.snapshot()
                restored.list_requests()
                restored.timeseries(bucket_s=60, buckets=1)
                restored.get_request("req-close")

            resource_warnings = [
                item for item in caught
                if issubclass(item.category, ResourceWarning) and "unclosed database" in str(item.message)
            ]
            self.assertEqual(resource_warnings, [])

    def test_records_failure_reason_breakdowns(self):
        obs = ProxyObservability({"observability": {"recent_requests_limit": 2}})
        trace = RoutingTrace()
        attempt = Attempt(
            request_id="req-1",
            attempt_no=1,
            provider="alpha",
            key_index=0,
            key="secret-key",
            url="https://alpha.example/v1/chat/completions",
            headers={},
            provider_model="alpha-model",
            upstream_format="chat_completions",
        )

        obs.record_request_start(
            "req-1",
            client_format="chat_completions",
            endpoint="chat_completions",
            model="client-model",
            stream=False,
            path="/v1/chat/completions",
            routing_trace=trace,
        )
        obs.record_attempt(
            "req-1",
            attempt,
            outcome="failed",
            error_type="server_error",
            reason="provider_mismatch",
            http_status=400,
            diagnostic_stage="upstream_http_error",
            upstream_error_summary="The content thinking block must be passed back.",
            upstream_error_type="invalid_request_error",
            upstream_error_code="invalid_request_error",
            upstream_error_param="content[].thinking",
            failure_owner="upstream",
            state_action={"scope": "key", "action": "cooldown", "cooldown_s": 10},
        )
        obs.record_request_end("req-1", status_code=502)

        snap = obs.snapshot()
        failed_attempt = snap["recent_requests"][0]["attempts"][0]

        self.assertEqual(snap["counters"]["by_error_type"]["server_error"], 1)
        self.assertEqual(snap["counters"]["by_failure_reason"]["provider_mismatch"], 1)
        self.assertEqual(snap["counters"]["by_attempt_http_status"]["400"], 1)
        self.assertEqual(snap["counters"]["request_failure_rate"], 1.0)
        self.assertEqual(snap["counters"]["attempt_failure_rate"], 1.0)
        self.assertEqual(snap["counters"]["by_provider"]["alpha"]["failure_rate"], 1.0)
        self.assertEqual(snap["failure_summary"]["failed_requests"], 1)
        self.assertEqual(snap["failure_summary"]["requests_with_failed_attempts"], 1)
        self.assertEqual(snap["failure_summary"]["failed_attempts"], 1)
        self.assertEqual(snap["failure_summary"]["by_provider"]["alpha"], 1)
        self.assertEqual(snap["failure_summary"]["by_upstream_format"]["chat_completions"], 1)
        self.assertEqual(snap["failure_summary"]["by_http_status"]["400"], 1)
        self.assertEqual(failed_attempt["reason"], "provider_mismatch")
        self.assertEqual(failed_attempt["diagnostic_stage"], "upstream_http_error")
        self.assertEqual(failed_attempt["upstream_error_summary"], "The content thinking block must be passed back.")
        self.assertEqual(failed_attempt["upstream_error_type"], "invalid_request_error")
        self.assertEqual(failed_attempt["upstream_error_code"], "invalid_request_error")
        self.assertEqual(failed_attempt["upstream_error_param"], "content[].thinking")
        self.assertEqual(failed_attempt["failure_owner"], "upstream")
        self.assertEqual(failed_attempt["state_action"]["cooldown_s"], 10)
        self.assertTrue(
            any(event["code"] == "attempt_failed" for event in snap["recent_requests"][0]["routing_trace"])
        )

    def test_recent_requests_limit_is_enforced(self):
        obs = ProxyObservability({"observability": {"recent_requests_limit": 1}})
        for i in range(2):
            rid = f"req-{i}"
            obs.record_request_start(
                rid,
                client_format="responses",
                endpoint="responses",
                model=f"model-{i}",
                stream=False,
                path="/openai/v1/responses",
            )
            obs.record_request_end(rid, status_code=502, error="failed")

        snap = obs.snapshot()

        self.assertEqual(len(snap["recent_requests"]), 1)
        self.assertEqual(snap["recent_requests"][0]["request_id"], "req-1")
        self.assertEqual(snap["counters"]["requests_failed"], 2)

    def test_list_requests_filters_and_summarizes_recent_requests(self):
        obs = ProxyObservability({"observability": {"recent_requests_limit": 10}})

        obs.record_request_start(
            "req-ok",
            client_format="chat_completions",
            endpoint="chat_completions",
            model="model-ok",
            stream=False,
            path="/v1/chat/completions",
        )
        obs.record_attempt("req-ok", make_attempt("req-ok", provider="alpha"), outcome="success")
        obs.record_request_end("req-ok", status_code=200)

        obs.record_request_start(
            "req-fail",
            client_format="responses",
            endpoint="responses",
            model="model-fail",
            stream=False,
            path="/openai/v1/responses",
        )
        obs.record_attempt(
            "req-fail",
            make_attempt("req-fail", provider="beta", upstream_format="responses"),
            outcome="failed",
            error_type="server_error",
            reason="provider_mismatch",
            http_status=500,
        )
        obs.record_request_end("req-fail", status_code=502, error="upstream failed")

        listed = obs.list_requests(filters={"provider": "beta", "status": "failed"})

        self.assertEqual(listed["total"], 1)
        self.assertEqual(listed["filters"], {"provider": "beta", "status": "failed"})
        self.assertEqual(listed["items"][0]["request_id"], "req-fail")
        self.assertEqual(listed["items"][0]["providers"], ["beta"])
        self.assertEqual(listed["items"][0]["attempts_count"], 1)
        self.assertEqual(listed["items"][0]["error_types"], ["server_error"])
        self.assertEqual(listed["items"][0]["failure_reasons"], ["provider_mismatch"])
        self.assertEqual(listed["items"][0]["attempt_http_statuses"], ["500"])
        self.assertEqual(listed["items"][0]["attempt_outcomes"], ["failed"])
        self.assertEqual(listed["items"][0]["routing_summary"]["outcome"], "failed")
        self.assertIn("final reason", listed["items"][0]["routing_summary"]["headline"])
        self.assertEqual(
            obs.list_requests(filters={"upstream_format": "responses", "failure_reason": "provider_mismatch"})["total"],
            1,
        )
        self.assertEqual(obs.list_requests(filters={"http_status": "500"})["total"], 1)
        self.assertEqual(obs.list_requests(filters={"status_code": "502"})["total"], 1)
        self.assertEqual(obs.list_requests(filters={"upstream_format": "anthropic_messages"})["total"], 0)
        self.assertNotIn("secret-key", str(listed))

    def test_clear_history_resets_memory_counters_and_recent_requests(self):
        obs = ProxyObservability({"observability": {"recent_requests_limit": 10}})
        obs.record_request_start(
            "req-ok",
            client_format="chat_completions",
            endpoint="chat_completions",
            model="model-ok",
            stream=False,
            path="/v1/chat/completions",
        )
        obs.record_attempt("req-ok", make_attempt("req-ok", provider="alpha"), outcome="success")
        obs.record_request_end("req-ok", status_code=200)

        result = obs.clear_history()
        snap = obs.snapshot()

        self.assertTrue(result["memory"]["recent_requests_cleared"])
        self.assertTrue(result["memory"]["counters_reset"])
        self.assertEqual(snap["recent_requests"], [])
        self.assertEqual(snap["counters"]["requests_total"], 0)
        self.assertEqual(obs.list_requests()["total"], 0)

    def test_delete_requests_removes_selected_recent_requests(self):
        obs = ProxyObservability({"observability": {"recent_requests_limit": 10}})
        for rid in ("req-ok", "req-fail"):
            obs.record_request_start(
                rid,
                client_format="chat_completions",
                endpoint="chat_completions",
                model=rid,
                stream=False,
                path="/v1/chat/completions",
            )
            obs.record_attempt(rid, make_attempt(rid), outcome="success")
            obs.record_request_end(rid, status_code=200)

        result = obs.delete_requests(["req-ok"])
        snap = obs.snapshot()

        self.assertEqual(result["memory"]["recent_requests_deleted"], 1)
        self.assertEqual([item["request_id"] for item in snap["recent_requests"]], ["req-fail"])
        self.assertEqual(obs.list_requests()["total"], 1)

    def test_delete_matching_requests_removes_recent_without_resetting_counters(self):
        obs = ProxyObservability({"observability": {"recent_requests_limit": 10}})
        for rid, provider, status_code in (
            ("req-ok", "alpha", 200),
            ("req-fail", "beta", 502),
            ("req-other", "beta", 200),
        ):
            obs.record_request_start(
                rid,
                client_format="chat_completions",
                endpoint="chat_completions",
                model=rid,
                stream=False,
                path="/v1/chat/completions",
            )
            obs.record_attempt(
                rid,
                make_attempt(rid, provider=provider),
                outcome="success" if status_code < 400 else "failed",
                error_type="" if status_code < 400 else "server_error",
                http_status=None if status_code < 400 else 502,
            )
            obs.record_request_end(rid, status_code=status_code)
        before = obs.snapshot()["counters"].copy()

        result = obs.delete_matching_requests({"provider": "beta", "status": "failed"})
        snap = obs.snapshot()

        self.assertEqual(result["memory"]["recent_requests_deleted"], 1)
        self.assertEqual([item["request_id"] for item in snap["recent_requests"]], ["req-other", "req-ok"])
        self.assertEqual(snap["counters"]["requests_total"], before["requests_total"])
        self.assertEqual(snap["counters"]["requests_failed"], before["requests_failed"])
        self.assertEqual(snap["counters"]["attempts_failed"], before["attempts_failed"])

    def test_get_request_finds_recent_and_active_requests(self):
        obs = ProxyObservability({"observability": {"recent_requests_limit": 10}})

        obs.record_request_start(
            "req-active",
            client_format="anthropic_messages",
            endpoint="messages",
            model="model-active",
            stream=True,
            path="/anthropic/v1/messages",
        )
        active = obs.get_request("req-active")
        self.assertEqual(active["state"], "active")
        self.assertEqual(active["request_id"], "req-active")

        obs.record_attempt("req-active", make_attempt("req-active"), outcome="success")
        obs.record_request_end("req-active", status_code=200)
        finished = obs.get_request("req-active")

        self.assertEqual(finished["state"], "finished")
        self.assertEqual(finished["status_code"], 200)
        self.assertEqual(finished["attempts"][0]["provider"], "alpha")
        self.assertEqual(finished["routing_summary"]["outcome"], "direct_success")
        self.assertIn("routing_explanation", finished["attempts"][0])
        self.assertIn("First eligible candidate", finished["attempts"][0]["routing_explanation"]["selected"])
        self.assertIsNone(obs.get_request("missing"))

    def test_request_end_without_start_is_marked_synthetic(self):
        # A close with no matching start (reset during flight, lifecycle
        # mismatch) must not masquerade as a normal "0ms / 0 attempts" record:
        # that is what made a real provider error look like a routing failure.
        obs = ProxyObservability({"observability": {"recent_requests_limit": 10}})

        obs.record_request_end(
            "req-orphan",
            status_code=502,
            error="硅基流动:unknown_exception:UnicodeEncodeError",
        )
        detail = obs.get_request("req-orphan")

        self.assertTrue(detail["synthetic"])
        self.assertEqual(detail["attempts"], [])
        self.assertEqual(detail["duration_ms"], 0)

    def test_synthetic_flag_survives_history_round_trip(self):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        path = os.path.join(tmp.name, "history.sqlite3")
        cfg = {
            "observability": {
                "history": {
                    "enabled": True,
                    "path": path,
                    "sync_mode": True,
                    "retention_days": 30,
                },
                "recent_requests_limit": 10,
            }
        }
        obs = ProxyObservability(cfg)

        obs.record_request_end("req-orphan-db", status_code=502, error="orphan")
        detail = obs.get_request("req-orphan-db")

        self.assertTrue(detail["synthetic"])
        self.assertEqual(detail["attempts"], [])

    def test_routing_summary_explains_recovered_request(self):
        obs = ProxyObservability({"observability": {"recent_requests_limit": 10}})
        obs.record_request_start(
            "req-recovered",
            client_format="chat_completions",
            endpoint="chat_completions",
            model="client-model",
            stream=False,
            path="/v1/chat/completions",
        )
        obs.record_attempt(
            "req-recovered",
            make_attempt("req-recovered", provider="opencode"),
            outcome="failed",
            error_type="empty_visible_output",
            reason="empty_visible_output_retry",
            http_status=200,
        )
        obs.record_attempt(
            "req-recovered",
            make_attempt("req-recovered", provider="deepseek", upstream_format="anthropic_messages"),
            outcome="success",
        )
        obs.record_request_end("req-recovered", status_code=200)

        detail = obs.get_request("req-recovered")

        self.assertEqual(detail["routing_summary"]["outcome"], "recovered")
        self.assertEqual(detail["routing_summary"]["failed_attempts"], 1)
        self.assertIn("Recovered on attempt", detail["routing_summary"]["headline"])
        self.assertIn("switched to the next distinct", detail["attempts"][0]["routing_explanation"]["next_step"])
        self.assertEqual(detail["attempts"][1]["routing_explanation"]["tone"], "success")
        self.assertNotIn("secret-key", str(detail))

    def test_timeseries_groups_recent_requests_for_charts(self):
        obs = ProxyObservability({"observability": {"recent_requests_limit": 10}})
        for rid, status in (("req-ok", 200), ("req-fail", 502)):
            obs.record_request_start(
                rid,
                client_format="chat_completions",
                endpoint="chat_completions",
                model="chart-model",
                stream=False,
                path="/v1/chat/completions",
            )
            outcome = "success" if status < 400 else "failed"
            obs.record_first_byte(rid, 100 if status < 400 else 250)
            obs.record_attempt(
                rid,
                make_attempt(rid, provider="alpha"),
                outcome=outcome,
                usage={"input_tokens": 2, "output_tokens": 3} if status < 400 else None,
            )
            obs.record_request_end(rid, status_code=status)

        series = obs.timeseries(bucket_s=60, buckets=1)

        self.assertEqual(series["source"], "memory")
        self.assertEqual(len(series["buckets"]), 1)
        self.assertEqual(series["buckets"][0]["requests"], 2)
        self.assertEqual(series["buckets"][0]["success"], 1)
        self.assertEqual(series["buckets"][0]["failed"], 1)
        self.assertEqual(series["buckets"][0]["by_client_format"]["chat_completions"], 2)
        self.assertEqual(series["buckets"][0]["by_provider_attempts"]["alpha"], 2)
        self.assertEqual(series["buckets"][0]["by_status"]["200"], 1)
        self.assertEqual(series["buckets"][0]["by_status"]["502"], 1)
        self.assertEqual(series["buckets"][0]["by_provider"]["alpha"]["attempts"], 2)
        self.assertEqual(series["buckets"][0]["by_provider"]["alpha"]["success"], 1)
        self.assertEqual(series["buckets"][0]["by_provider"]["alpha"]["failed"], 1)
        self.assertEqual(series["buckets"][0]["usage"]["input_tokens"], 2)
        self.assertEqual(series["buckets"][0]["usage"]["output_tokens"], 3)
        self.assertEqual(series["buckets"][0]["by_provider"]["alpha"]["usage"]["total_tokens"], 5)
        self.assertEqual(series["buckets"][0]["by_model_usage"]["chart-model"]["total_tokens"], 5)
        self.assertEqual(series["buckets"][0]["duration_ms_count"], 2)
        self.assertGreaterEqual(series["buckets"][0]["duration_ms_total"], 0)
        self.assertGreaterEqual(series["buckets"][0]["duration_ms_avg"], 0)
        self.assertGreaterEqual(series["buckets"][0]["duration_ms_max"], 0)
        self.assertGreaterEqual(series["buckets"][0]["duration_ms_min"], 0)
        self.assertEqual(series["buckets"][0]["first_byte_ms_count"], 2)
        self.assertEqual(series["buckets"][0]["first_byte_ms_total"], 350)
        self.assertEqual(series["buckets"][0]["first_byte_ms_avg"], 175)
        self.assertEqual(series["buckets"][0]["first_byte_ms_max"], 250)
        self.assertEqual(series["buckets"][0]["first_byte_ms_min"], 100)


class BackgroundNetworkClearTests(unittest.TestCase):
    """background_network_clear() gates background upstream fetches (QoS)."""

    def _obs(self, background=None):
        cfg = {"observability": {"history": {"enabled": False}}}
        if background is not None:
            cfg["background"] = background
        return ProxyObservability(cfg)

    def _start(self, obs, req_id):
        obs.record_request_start(
            req_id,
            client_format="chat_completions",
            endpoint="/v1/chat/completions",
            model="m",
            stream=False,
            path="/v1/chat/completions",
        )

    def test_clear_when_never_used(self):
        self.assertTrue(self._obs().background_network_clear())

    def test_busy_while_request_in_flight(self):
        obs = self._obs()
        self._start(obs, "r1")
        self.assertFalse(obs.background_network_clear())
        obs.record_request_end("r1", status_code=200)
        # Within the quiet window after the request finishes: still busy.
        self.assertFalse(obs.background_network_clear())

    def test_clear_after_quiet_window(self):
        obs = self._obs(background={"quiet_window_s": 0})
        self._start(obs, "r1")
        obs.record_request_end("r1", status_code=200)
        self.assertTrue(obs.background_network_clear())

    def test_bad_quiet_window_falls_back_to_default(self):
        obs = self._obs(background={"quiet_window_s": "not-a-number"})
        self.assertIsInstance(obs.background_network_clear(), bool)


class FirstEventStatsCacheTests(unittest.TestCase):
    def _start(self, obs, request_id, model):
        obs.record_request_start(
            request_id,
            client_format="chat_completions",
            endpoint="/v1/chat/completions",
            model=model,
            stream=True,
            path="/v1/chat/completions",
            request_profile="plain",
        )

    def test_request_end_invalidates_only_its_own_keys(self):
        # The old code called .clear() on every request end, so under steady
        # traffic the 60s TTL never applied and low-sample models hit the
        # SQLite aggregate query on every stream open.
        obs = ProxyObservability({"observability": {"history": {"enabled": False}}})
        obs.first_event_latency_stats("provA", "modelA", "plain")
        obs.first_event_latency_stats("provB", "modelB", "plain")
        self.assertIn(("provA", "modelA", "plain"), obs._first_event_stats_cache)
        self.assertIn(("provB", "modelB", "plain"), obs._first_event_stats_cache)

        self._start(obs, "r1", "modelA")
        obs.record_attempt(
            "r1",
            make_attempt("r1", provider="provA"),
            outcome="success",
            first_event_ms=120,
            duration_ms=500,
        )
        obs.record_request_end("r1", status_code=200)

        self.assertNotIn(("provA", "modelA", "plain"), obs._first_event_stats_cache)
        # Unrelated keys survive this request's completion.
        self.assertIn(("provB", "modelB", "plain"), obs._first_event_stats_cache)

    def test_matching_key_is_recached_on_next_read(self):
        obs = ProxyObservability({"observability": {"history": {"enabled": False}}})
        self._start(obs, "r2", "modelA")
        obs.record_attempt(
            "r2",
            make_attempt("r2", provider="provA"),
            outcome="success",
            first_event_ms=120,
            duration_ms=500,
        )
        obs.record_request_end("r2", status_code=200)

        stats = obs.first_event_latency_stats("provA", "modelA", "plain")
        self.assertEqual(stats["count"], 1)
        self.assertEqual(stats["p95_ms"], 120)
        self.assertIn(("provA", "modelA", "plain"), obs._first_event_stats_cache)


if __name__ == "__main__":
    unittest.main()
