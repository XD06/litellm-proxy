import gc
import os
import sqlite3
import sys
import tempfile
import time
import unittest
import warnings
from contextlib import contextmanager
from unittest.mock import patch

from history_store import RequestHistoryStore


def sample_request(request_id="req-1", *, status_code=200, provider="alpha", finished_at=None):
    if finished_at is None:
        finished_at = int(time.time())
    return {
        "request_id": request_id,
        "client_format": "chat_completions",
        "endpoint": "chat_completions",
        "model": "client-model",
        "stream": False,
        "path": "/v1/chat/completions",
        "status_code": status_code,
        "duration_ms": 1234,
        "first_byte_ms": 321,
        "usage": {"input_tokens": 4, "output_tokens": 6, "total_tokens": 10},
        "cost_usd": 0.000016,
        "started_at": finished_at - 1,
        "finished_at": finished_at,
        "attempts": [
            {
                "attempt_no": 1,
                "provider": provider,
                "key_index": 0,
                "key_masked": "sk-abc**xyz",
                "key_id": "kid123",
                "provider_model": "provider-model",
                "upstream_format": "chat_completions",
                "outcome": "success" if status_code < 400 else "failed",
                "error_type": "" if status_code < 400 else "server_error",
                "reason": "" if status_code < 400 else "upstream_5xx",
                "failure_owner": "" if status_code < 400 else "upstream",
                "state_action": {} if status_code < 400 else {
                    "scope": "key",
                    "action": "cooldown",
                    "cooldown_s": 10,
                },
                "http_status": None if status_code < 400 else 502,
                "diagnostic_stage": "" if status_code < 400 else "upstream_http_error",
                "upstream_error_summary": "" if status_code < 400 else "The content thinking block must be passed back.",
                "upstream_error_type": "" if status_code < 400 else "invalid_request_error",
                "upstream_error_code": "" if status_code < 400 else "invalid_request_error",
                "upstream_error_param": "" if status_code < 400 else "content[].thinking",
                "usage": {"input_tokens": 4, "output_tokens": 6, "total_tokens": 10},
                "cost_usd": 0.000016,
            }
        ],
        "routing_trace": [
            {
                "stage": "format_compatibility",
                "code": "format_blocked_by_parameter",
                "owner": "proxy_conversion",
                "target_format": "chat_completions",
                "field": "context_management",
            },
            {
                "stage": "routing",
                "code": "no_candidate",
                "owner": "proxy_routing",
            },
        ],
    }


class RequestHistoryStoreTests(unittest.TestCase):
    def temp_db(self):
        fd, path = tempfile.mkstemp(suffix=".sqlite3")
        os.close(fd)
        os.unlink(path)

        def cleanup():
            for candidate in (path, f"{path}-wal", f"{path}-shm"):
                try:
                    if os.path.exists(candidate):
                        os.unlink(candidate)
                except PermissionError:
                    pass

        self.addCleanup(cleanup)
        return path

    def store(self):
        return RequestHistoryStore(
            {
                "observability": {
                    "history": {
                        "enabled": True,
                        "path": self.temp_db(),
                        "retention_days": 30,
                        "sync_mode": True,
                    }
                }
            }
        )

    def test_records_lists_and_filters_requests_without_raw_keys(self):
        store = self.store()
        store.record_request(sample_request("req-ok", provider="alpha"))
        store.record_request(sample_request("req-fail", status_code=502, provider="beta"))

        listed = store.list_requests(filters={"provider": "beta", "status": "failed"})

        self.assertEqual(listed["source"], "sqlite")
        self.assertEqual(listed["total"], 1)
        self.assertEqual(listed["items"][0]["request_id"], "req-fail")
        self.assertEqual(listed["items"][0]["first_byte_ms"], 321)
        self.assertEqual(listed["items"][0]["providers"], ["beta"])
        self.assertEqual(
            listed["items"][0]["usage"],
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
        self.assertAlmostEqual(listed["items"][0]["cost_usd"], 0.000016)
        self.assertEqual(listed["items"][0]["error_types"], ["server_error"])
        self.assertEqual(listed["items"][0]["failure_reasons"], ["upstream_5xx"])
        self.assertEqual(listed["items"][0]["attempt_http_statuses"], ["502"])
        self.assertEqual(listed["items"][0]["routing_summary"]["outcome"], "failed")
        self.assertNotIn("secret", str(listed))

        detail = store.get_request("req-fail")
        self.assertEqual(detail["routing_trace"], sample_request("expected")["routing_trace"])
        self.assertEqual(detail["attempts"][0]["failure_owner"], "upstream")
        self.assertEqual(
            detail["attempts"][0]["state_action"],
            {"scope": "key", "action": "cooldown", "cooldown_s": 10},
        )

    def test_fuzzy_filtering_on_requests(self):
        store = self.store()
        req_ok = sample_request("req-ok", provider="alpha-provider")
        req_ok["model"] = "gpt-4o"
        store.record_request(req_ok)

        req_fail = sample_request("req-fail", status_code=502, provider="beta-provider")
        req_fail["model"] = "claude-3-opus"
        store.record_request(req_fail)

        # Test model fuzzy match
        listed = store.list_requests(filters={"model": "gpt"})
        self.assertEqual(listed["total"], 1)
        self.assertEqual(listed["items"][0]["request_id"], "req-ok")

        listed = store.list_requests(filters={"model": "claude"})
        self.assertEqual(listed["total"], 1)
        self.assertEqual(listed["items"][0]["request_id"], "req-fail")

        # Test provider fuzzy match
        listed = store.list_requests(filters={"provider": "alpha"})
        self.assertEqual(listed["total"], 1)
        self.assertEqual(listed["items"][0]["request_id"], "req-ok")

        listed = store.list_requests(filters={"provider": "beta"})
        self.assertEqual(listed["total"], 1)
        self.assertEqual(listed["items"][0]["request_id"], "req-fail")

        # Test error_type / failure_reason / http_status fuzzy match
        listed = store.list_requests(filters={"error_type": "server"})
        self.assertEqual(listed["total"], 1)
        self.assertEqual(listed["items"][0]["request_id"], "req-fail")

        listed = store.list_requests(filters={"failure_reason": "5xx"})
        self.assertEqual(listed["total"], 1)
        self.assertEqual(listed["items"][0]["request_id"], "req-fail")

        listed = store.list_requests(filters={"http_status": "50"})
        self.assertEqual(listed["total"], 1)
        self.assertEqual(listed["items"][0]["request_id"], "req-fail")

    def test_nh4_like_wildcards_are_escaped(self):
        """NH4: ``%`` and ``_`` in filter values must be literal, not wildcards.

        Previously ``model="100%"`` matched every model (trailing ``%`` is a
        SQL LIKE wildcard) and ``provider="model_1"`` matched ``modelA1``.
        """
        store = self.store()
        r1 = sample_request("req-1", provider="alpha")
        r1["model"] = "100%"
        store.record_request(r1)
        r2 = sample_request("req-2", provider="beta")
        r2["model"] = "100X"
        store.record_request(r2)
        r3 = sample_request("req-3", provider="gamma")
        r3["model"] = "model_1"
        store.record_request(r3)
        r4 = sample_request("req-4", provider="delta")
        r4["model"] = "modelA1"
        store.record_request(r4)

        # "100%" must match only the literal "100%", not "100X".
        listed = store.list_requests(filters={"model": "100%"})
        self.assertEqual(listed["total"], 1)
        self.assertEqual(listed["items"][0]["request_id"], "req-1")

        # "model_1" must match only the literal "model_1", not "modelA1".
        listed = store.list_requests(filters={"model": "model_1"})
        self.assertEqual(listed["total"], 1)
        self.assertEqual(listed["items"][0]["request_id"], "req-3")

    def test_get_request_returns_attempt_detail_with_masked_key(self):
        store = self.store()
        store.record_request(sample_request("req-detail"))

        detail = store.get_request("req-detail")

        self.assertEqual(detail["state"], "finished")
        self.assertEqual(detail["request_id"], "req-detail")
        self.assertEqual(detail["first_byte_ms"], 321)
        self.assertEqual(
            detail["usage"],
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
        self.assertAlmostEqual(detail["cost_usd"], 0.000016)
        self.assertEqual(detail["attempts"][0]["key_masked"], "sk-abc**xyz")
        self.assertEqual(detail["attempts"][0]["key_id"], "kid123")
        self.assertEqual(detail["attempts"][0]["usage"], detail["usage"])
        self.assertEqual(detail["routing_summary"]["outcome"], "direct_success")
        self.assertIn("routing_explanation", detail["attempts"][0])
        self.assertIsNone(store.get_request("missing"))

    def test_client_key_snapshot_round_trips_through_history(self):
        store = self.store()
        item = sample_request("req-keyed")
        item["client_key_id"] = 7
        item["client_key_name"] = "cherry-studio"
        item["client_key_masked"] = "sk-proxy-MnNZ1J***Tkaq"
        store.record_request(item)

        listed = store.list_requests()["items"]
        keyed = next(row for row in listed if row["request_id"] == "req-keyed")
        self.assertEqual(keyed["client_key_id"], 7)
        self.assertEqual(keyed["client_key_name"], "cherry-studio")
        self.assertEqual(keyed["client_key_masked"], "sk-proxy-MnNZ1J***Tkaq")

        detail = store.get_request("req-keyed")
        self.assertEqual(detail["client_key_id"], 7)
        self.assertEqual(detail["client_key_name"], "cherry-studio")
        self.assertEqual(detail["client_key_masked"], "sk-proxy-MnNZ1J***Tkaq")

        # Requests without a client key (admin bypass / open mode) stay
        # unattributed instead of growing empty key fields.
        store.record_request(sample_request("req-anon"))
        anon_detail = store.get_request("req-anon")
        self.assertNotIn("client_key_id", anon_detail)
        self.assertNotIn("client_key_name", anon_detail)
        self.assertNotIn("client_key_masked", anon_detail)

    def test_get_request_returns_attempt_diagnostics(self):
        store = self.store()
        store.record_request(sample_request("req-diagnostic", status_code=502, provider="deepseek"))

        attempt = store.get_request("req-diagnostic")["attempts"][0]

        self.assertEqual(attempt["diagnostic_stage"], "upstream_http_error")
        self.assertEqual(attempt["upstream_error_summary"], "The content thinking block must be passed back.")
        self.assertEqual(attempt["upstream_error_type"], "invalid_request_error")
        self.assertEqual(attempt["upstream_error_code"], "invalid_request_error")
        self.assertEqual(attempt["upstream_error_param"], "content[].thinking")

    def test_timeseries_preserves_totals_across_batches(self):
        store = self.store()
        store._ensure_ready()
        now = int(time.time())
        with store._connection() as conn:
            for index in range(501):
                item = sample_request(str(index), finished_at=now, status_code=502 if index == 500 else 200)
                item["usage"] = {"input_tokens": 5, "cached_input_tokens": 2, "output_tokens": 4}
                store._insert_request(conn, item)
        with patch("history_store.time.time", return_value=now), patch.object(
            store, "_timeseries_attempts_batch", wraps=store._timeseries_attempts_batch
        ) as batches:
            bucket = store.timeseries(bucket_s=60, buckets=1)["buckets"][0]
        self.assertEqual([len(call.args[1]) for call in batches.call_args_list], [500, 1])
        self.assertEqual(bucket["success"], 500)
        self.assertEqual(bucket["failed"], 1)
        self.assertEqual(bucket["usage"]["cached_input_tokens"], 1002)
        self.assertEqual(bucket["usage"]["total_tokens"], 4509)
        self.assertEqual(bucket["usage"]["cost_usd"], 0.008016)
        self.assertEqual(bucket["by_model_usage"]["client-model"], bucket["usage"])
        self.assertEqual(bucket["by_provider"]["alpha"], bucket["by_upstream_format"]["chat_completions"])
        self.assertEqual(bucket["by_provider"]["alpha"]["usage"]["total_tokens"], 5010)
        self.assertEqual(bucket["by_error_type"], {"server_error": 1})

    def test_timeseries_aggregates_persisted_history(self):
        store = self.store()
        now = int(time.time())
        store.record_request(sample_request("req-ok", finished_at=now))
        store.record_request(sample_request("req-fail", status_code=502, provider="beta", finished_at=now))

        with patch.object(store, "_request_from_row", side_effect=AssertionError("full request row materialized")), \
             patch.object(store, "_attempt_from_row", side_effect=AssertionError("full attempt row materialized")):
            series = store.timeseries(bucket_s=60, buckets=1)

        self.assertEqual(series["source"], "sqlite")
        self.assertEqual(len(series["buckets"]), 1)
        self.assertEqual(series["buckets"][0]["requests"], 2)
        self.assertEqual(series["buckets"][0]["success"], 1)
        self.assertEqual(series["buckets"][0]["failed"], 1)
        self.assertEqual(series["buckets"][0]["by_provider_attempts"]["alpha"], 1)
        self.assertEqual(series["buckets"][0]["by_provider_attempts"]["beta"], 1)
        self.assertEqual(series["buckets"][0]["usage"]["input_tokens"], 8)
        self.assertEqual(series["buckets"][0]["usage"]["output_tokens"], 12)
        self.assertEqual(series["buckets"][0]["usage"]["total_tokens"], 20)
        self.assertEqual(series["buckets"][0]["by_provider"]["alpha"]["usage"]["total_tokens"], 10)
        self.assertEqual(series["buckets"][0]["by_provider"]["beta"]["usage"]["total_tokens"], 10)
        self.assertEqual(series["buckets"][0]["by_model_usage"]["client-model"]["total_tokens"], 20)
        self.assertEqual(series["buckets"][0]["by_error_type"]["server_error"], 1)
        self.assertEqual(series["buckets"][0]["by_attempt_http_status"]["502"], 1)
        self.assertEqual(series["buckets"][0]["first_byte_ms_count"], 2)
        self.assertEqual(series["buckets"][0]["first_byte_ms_total"], 642)
        self.assertEqual(series["buckets"][0]["first_byte_ms_avg"], 321)
        self.assertEqual(series["buckets"][0]["first_byte_ms_max"], 321)
        self.assertEqual(series["buckets"][0]["first_byte_ms_min"], 321)

    def test_rebuild_counters_uses_sql_aggregates_without_materializing_history_rows(self):
        store = self.store()
        store.record_request(sample_request("req-rebuild-ok", provider="alpha"))
        store.record_request(sample_request("req-rebuild-fail", status_code=502, provider="beta"))

        with patch.object(store, "_request_from_row", side_effect=AssertionError("request rows materialized")), \
             patch.object(store, "_attempt_from_row", side_effect=AssertionError("attempt rows materialized")):
            counters = store.rebuild_counters()

        self.assertEqual(counters["requests_total"], 2)
        self.assertEqual(counters["requests_success"], 1)
        self.assertEqual(counters["requests_failed"], 1)
        self.assertEqual(counters["attempts_total"], 2)
        self.assertEqual(counters["attempts_success"], 1)
        self.assertEqual(counters["attempts_failed"], 1)
        self.assertEqual(counters["by_provider"]["alpha"]["success"], 1)
        self.assertEqual(counters["by_provider"]["beta"]["failed"], 1)
        self.assertEqual(counters["by_error_type"]["server_error"], 1)
        self.assertEqual(counters["usage"]["total_tokens"], 20)
        self.assertEqual(counters["by_model_usage"]["client-model"]["total_tokens"], 20)

    def test_model_usage_aggregates_cache_cost_latency_and_providers(self):
        store = self.store()
        first = sample_request("req-usage-a", provider="alpha")
        first["model"] = "shared-model"
        first["usage"] = {
            "input_tokens": 100,
            "uncached_input_tokens": 40,
            "cached_input_tokens": 60,
            "cache_write_tokens": 0,
            "output_tokens": 25,
            "reasoning_tokens": 5,
            "total_tokens": 125,
        }
        first["attempts"][0]["usage"] = dict(first["usage"])
        first["cost_status"] = "priced"
        first["attempts"][0]["cost_status"] = "priced"
        second = sample_request("req-usage-b", status_code=502, provider="beta")
        second["model"] = "shared-model"
        store.record_request(first)
        store.record_request(second)

        payload = store.model_usage(range_name="7d", sort="tokens")
        detail = store.model_usage_detail("shared-model", range_name="7d")

        self.assertEqual(payload["total"], 1)
        self.assertEqual(payload["items"][0]["calls"], 2)
        self.assertEqual(payload["items"][0]["success"], 1)
        self.assertEqual(payload["items"][0]["usage"]["cached_input_tokens"], 60)
        self.assertEqual(payload["items"][0]["historical_success_providers"], ["alpha"])
        self.assertAlmostEqual(payload["items"][0]["cache_rate"], 60 / 104, places=4)
        self.assertEqual({item["provider"] for item in detail["providers"]}, {"alpha", "beta"})
        self.assertTrue(detail["timeseries"])

    def test_model_usage_paginates_aggregated_client_models(self):
        store = self.store()
        for index, model in enumerate(("alpha-model", "beta-model", "gamma-model")):
            item = sample_request(f"req-model-page-{index}", provider=f"provider-{index}")
            item["model"] = model
            store.record_request(item)

        payload = store.model_usage(range_name="7d", sort="calls", limit=1, offset=1)

        self.assertEqual(payload["total"], 3)
        self.assertEqual(payload["limit"], 1)
        self.assertEqual(payload["offset"], 1)
        self.assertEqual(len(payload["items"]), 1)
        self.assertEqual(payload["items"][0]["client_model"], "beta-model")
        self.assertEqual(payload["summary"]["calls"], 3)

    def test_model_usage_window_matches_the_statistics_range_vocabulary(self):
        now = int(time.time())

        # The model-data view used to resolve only 24h/7d/30d and treated every
        # other name as "no time filter", so a 90d request silently returned all
        # history. The vocabulary must match usage_statistics._range.
        self.assertEqual(
            RequestHistoryStore._usage_window("90d", now=now), (now - 90 * 86400, 0)
        )
        self.assertEqual(
            RequestHistoryStore._usage_window("1y", now=now), (now - 365 * 86400, 0)
        )
        self.assertEqual(RequestHistoryStore._usage_window("all", now=now), (0, 0))
        self.assertEqual(RequestHistoryStore._usage_window("7d", now=now), (now - 7 * 86400, 0))
        self.assertEqual(
            RequestHistoryStore._usage_window("custom", now - 3600, now - 60, now=now),
            (now - 3600, now - 60),
        )
        # An explicit end is honoured (and never runs past "now").
        self.assertEqual(
            RequestHistoryStore._usage_window("7d", None, now + 600, now=now),
            (now - 7 * 86400, now),
        )
        for bad in (("custom", None, None), ("custom", now, now - 10), ("custom", "x", "y")):
            with self.assertRaises(ValueError):
                RequestHistoryStore._usage_window(bad[0], bad[1], bad[2], now=now)

    def test_model_usage_applies_custom_windows_and_source_filters(self):
        store = self.store()
        now = int(time.time())
        served = sample_request("req-filter-alpha", provider="alpha", finished_at=now - 60)
        served["model"] = "alpha-model"
        other = sample_request("req-filter-beta", provider="beta", finished_at=now - 30)
        other["model"] = "beta-model"
        other["client_format"] = "responses"
        other["attempts"][0]["upstream_format"] = "responses"
        failed_only = sample_request(
            "req-filter-gamma", status_code=502, provider="gamma", finished_at=now - 30
        )
        failed_only["model"] = "gamma-model"
        for item in (served, other, failed_only):
            store.record_request(item)

        by_provider = store.model_usage(range_name="24h", provider="alpha")
        by_format = store.model_usage(range_name="24h", client_format="responses")
        crossed = store.model_usage(range_name="24h", provider="beta", client_format="chat_completions")
        # A provider that only produced failed attempts did not "serve" the model.
        failed_provider = store.model_usage(range_name="24h", provider="gamma")
        # An earlier window that ends before these rows: nothing matches.
        stale_window = store.model_usage(
            range_name="custom", start=now - 100000, end=now - 90000
        )
        recent = store.model_usage(
            range_name="custom", start=now - 3600, end=now - 1
        )

        self.assertEqual([item["client_model"] for item in by_provider["items"]], ["alpha-model"])
        self.assertEqual(by_provider["provider"], "alpha")
        self.assertEqual([item["client_model"] for item in by_format["items"]], ["beta-model"])
        self.assertEqual(by_format["client_format"], "responses")
        self.assertEqual(crossed["total"], 0)
        self.assertEqual(failed_provider["total"], 0)
        self.assertEqual(stale_window["total"], 0)
        self.assertEqual(recent["total"], 3)
        self.assertEqual(recent["start"], now - 3600)
        self.assertEqual(recent["end"], now - 1)

        detail = store.model_usage_detail("alpha-model", range_name="24h", provider="alpha")
        self.assertEqual([entry["provider"] for entry in detail["providers"]], ["alpha"])
        self.assertIsNone(store.model_usage_detail("alpha-model", range_name="24h", provider="beta"))

    def test_model_usage_rejects_an_incomplete_custom_range(self):
        store = self.store()
        with self.assertRaises(ValueError):
            store.model_usage(range_name="custom")
        with self.assertRaises(ValueError):
            store.model_usage_detail("client-model", range_name="custom", start=int(time.time()))

    def test_pending_price_backfill_is_fixed_and_request_total_is_recomputed(self):
        store = self.store()
        item = sample_request("req-pending", provider="alpha")
        item["cost_usd"] = 0
        item["cost_status"] = "pending"
        item["attempts"][0].update({"cost_usd": 0, "cost_status": "pending"})
        store.record_request(item)
        snapshot = {
            "input_per_million": 1,
            "cache_read_per_million": 0.1,
            "cache_write_per_million": 1,
            "output_per_million": 2,
            "source": "aa_cache",
            "resolved_model": "provider-model",
            "resolved_at": int(time.time()),
            "complete": True,
        }

        result = store.backfill_pending_pricing("alpha", "provider-model", snapshot)
        detail = store.get_request("req-pending")

        self.assertEqual(result, {"attempts_updated": 1, "requests_updated": 1})
        self.assertEqual(detail["cost_status"], "priced")
        self.assertEqual(detail["pricing_source"], "aa_cache")
        self.assertAlmostEqual(detail["cost_usd"], 0.000016)
        self.assertEqual(detail["attempts"][0]["cost_status"], "priced")

    def test_clear_removes_persisted_requests_and_attempts(self):
        store = self.store()
        store.record_request(sample_request("req-1"))
        store.record_request(sample_request("req-2", provider="beta"))
        store.record_request(sample_request("req-3"))

        result = store.clear()

        self.assertTrue(result["enabled"])
        self.assertEqual(result["requests_deleted"], 3)
        self.assertEqual(result["attempts_deleted"], 3)

    def test_attempts_batch_returns_grouped_attempts_in_one_query(self):
        store = self.store()
        store.record_request(sample_request("req-a"))
        store.record_request(sample_request("req-b", provider="beta"))
        store.record_request(sample_request("req-c"))
        store.initialize()

        import sqlite3
        with store._connect() as conn:
            grouped = store._attempts_batch(conn, ["req-a", "req-b", "req-c", "missing"])
        # Each existing request has exactly one attempt; missing yields no key.
        self.assertEqual(set(grouped.keys()), {"req-a", "req-b", "req-c"})
        self.assertEqual(len(grouped["req-a"]), 1)
        self.assertEqual(grouped["req-a"][0]["provider"], "alpha")
        self.assertEqual(grouped["req-b"][0]["provider"], "beta")
        # Empty input returns an empty dict without querying.
        with store._connect() as conn:
            self.assertEqual(store._attempts_batch(conn, []), {})

    def test_attempts_batch_chunks_large_id_lists(self):
        # More than the 500-id chunk size: verify all are still returned.
        store = self.store()
        ids = []
        for i in range(520):
            rid = f"req-{i:04d}"
            ids.append(rid)
            store.record_request(sample_request(rid, provider="alpha" if i % 2 == 0 else "beta"))
        store.initialize()

        with store._connect() as conn:
            grouped = store._attempts_batch(conn, ids)
        self.assertEqual(len(grouped), 520)
        # i=0 -> alpha, i=501 -> beta (odd), confirms chunk >500 boundary works.
        self.assertEqual(grouped["req-0000"][0]["provider"], "alpha")
        self.assertEqual(grouped["req-0501"][0]["provider"], "beta")
        store = self.store()
        store.record_request(sample_request("req-ok", provider="alpha"))
        store.record_request(sample_request("req-fail", status_code=502, provider="beta"))

        result = store.clear()

        self.assertEqual(result["requests_deleted"], 2)
        self.assertEqual(result["attempts_deleted"], 2)
        self.assertEqual(store.list_requests()["total"], 0)
        self.assertIsNone(store.get_request("req-ok"))
        self.assertEqual(store.timeseries(bucket_s=60, buckets=1)["buckets"][0]["requests"], 0)

    def test_delete_requests_removes_only_selected_records(self):
        store = self.store()
        store.record_request(sample_request("req-ok", provider="alpha"))
        store.record_request(sample_request("req-fail", status_code=502, provider="beta"))

        result = store.delete_requests(["req-ok", "req-ok", "missing"])

        self.assertEqual(result["requested"], 2)
        self.assertEqual(result["requests_deleted"], 1)
        self.assertEqual(result["attempts_deleted"], 1)
        self.assertIsNone(store.get_request("req-ok"))
        self.assertIsNotNone(store.get_request("req-fail"))
        listed = store.list_requests()
        self.assertEqual(listed["total"], 1)
        self.assertEqual(listed["items"][0]["request_id"], "req-fail")

    def test_delete_matching_requests_removes_only_filtered_records(self):
        store = self.store()
        store.record_request(sample_request("req-alpha", provider="alpha"))
        store.record_request(sample_request("req-beta", status_code=502, provider="beta"))
        store.record_request(sample_request("req-beta-ok", provider="beta"))

        result = store.delete_matching_requests({"provider": "beta", "status": "failed"})

        self.assertEqual(result["filters"], {"provider": "beta", "status": "failed"})
        self.assertEqual(result["requests_deleted"], 1)
        self.assertEqual(result["attempts_deleted"], 1)
        self.assertIsNone(store.get_request("req-beta"))
        self.assertIsNotNone(store.get_request("req-alpha"))
        self.assertIsNotNone(store.get_request("req-beta-ok"))
        self.assertEqual(store.list_requests(filters={"provider": "beta"})["total"], 1)

    def test_delete_matching_requests_requires_filter(self):
        store = self.store()
        store.record_request(sample_request("req-alpha", provider="alpha"))

        result = store.delete_matching_requests({})

        self.assertIn("at least one filter", result["error"])
        self.assertEqual(result["requests_deleted"], 0)
        self.assertEqual(store.list_requests()["total"], 1)

    def test_existing_history_schema_is_migrated_for_usage_and_latency_columns(self):
        path = self.temp_db()
        with sqlite3.connect(path) as conn:
            conn.executescript(
                """
                CREATE TABLE requests (
                  request_id TEXT PRIMARY KEY,
                  client_format TEXT NOT NULL DEFAULT '',
                  endpoint TEXT NOT NULL DEFAULT '',
                  model TEXT NOT NULL DEFAULT '',
                  stream INTEGER NOT NULL DEFAULT 0,
                  path TEXT NOT NULL DEFAULT '',
                  status_code INTEGER NOT NULL DEFAULT 0,
                  status TEXT NOT NULL DEFAULT '',
                  duration_ms INTEGER NOT NULL DEFAULT 0,
                  started_at INTEGER NOT NULL DEFAULT 0,
                  finished_at INTEGER NOT NULL DEFAULT 0,
                  error TEXT NOT NULL DEFAULT ''
                );
                CREATE TABLE attempts (
                  request_id TEXT NOT NULL,
                  attempt_no INTEGER NOT NULL DEFAULT 0,
                  provider TEXT NOT NULL DEFAULT '',
                  key_index INTEGER NOT NULL DEFAULT 0,
                  key_masked TEXT NOT NULL DEFAULT '',
                  key_id TEXT NOT NULL DEFAULT '',
                  provider_model TEXT NOT NULL DEFAULT '',
                  upstream_format TEXT NOT NULL DEFAULT '',
                  outcome TEXT NOT NULL DEFAULT '',
                  error_type TEXT NOT NULL DEFAULT '',
                  reason TEXT NOT NULL DEFAULT '',
                  http_status INTEGER,
                  PRIMARY KEY (request_id, attempt_no, provider, key_index, upstream_format)
                );
                """
            )
        store = RequestHistoryStore(
            {
                "observability": {
                    "history": {
                        "enabled": True,
                        "path": path,
                        "retention_days": 30,
                        "sync_mode": True,
                    }
                }
            }
        )

        store.record_request(sample_request("req-migrated", status_code=502))
        detail = store.get_request("req-migrated")

        self.assertEqual(detail["first_byte_ms"], 321)
        self.assertEqual(detail["usage"]["total_tokens"], 10)
        self.assertEqual(detail["attempts"][0]["usage"]["output_tokens"], 6)
        self.assertEqual(detail["attempts"][0]["diagnostic_stage"], "upstream_http_error")
        self.assertEqual(detail["attempts"][0]["upstream_error_code"], "invalid_request_error")

    def test_first_event_latency_stats_returns_recent_provider_model_profile_p95(self):
        store = self.store()
        now = int(time.time())
        for index in range(20):
            item = sample_request(f"req-latency-{index}", provider="alpha", finished_at=now - 30 + index)
            item["stream"] = True
            item["request_profile"] = "plain"
            item["attempts"][0]["first_event_ms"] = (index + 1) * 100
            store.record_request(item)
        for index, duration_ms in enumerate((30000, 35000)):
            item = sample_request(
                f"req-timeout-{index}",
                status_code=504,
                provider="alpha",
                finished_at=now + index,
            )
            item["stream"] = True
            item["request_profile"] = "plain"
            item["attempts"][0]["error_type"] = "first_event_timeout"
            item["attempts"][0]["reason"] = "first_event_timeout"
            item["attempts"][0]["duration_ms"] = duration_ms
            store.record_request(item)

        stats = store.first_event_latency_stats("alpha", "client-model", "plain")
        missing = store.first_event_latency_stats("beta", "client-model", "plain")

        self.assertEqual(
            stats,
            {"count": 20, "p95_ms": 1900, "recent_timeout_count": 2, "timeout_floor_ms": 35000},
        )
        self.assertEqual(
            missing,
            {"count": 0, "p95_ms": 0, "recent_timeout_count": 0, "timeout_floor_ms": 0},
        )

    def test_dropped_count_increments_when_queue_full(self):
        # Use a tiny queue so it saturates quickly. sync_mode defaults to
        # False (the production async path) so record_request exercises the
        # real queue.Full path. We mark the writer as already running so
        # record_request does not spawn a consumer thread that would drain
        # the queue and hide the overflow.
        cfg = {
            "observability": {
                "history": {
                    "enabled": True,
                    "path": os.path.join(tempfile.mkdtemp(), "h.sqlite3"),
                    "queue_size": 10,
                }
            }
        }
        store = RequestHistoryStore(cfg)
        self.assertEqual(store.dropped_count(), 0)

        # Pretend the writer is already running so record_request only does
        # the queue.put path; otherwise initialize() would spawn a consumer.
        store._writer_running = True
        # Fill the queue to capacity.
        for i in range(store._queue.maxsize):
            store._queue.put({"request_id": f"fill-{i}"}, block=False)
        # Now the queue is full; further records must be dropped + counted.
        store.record_request(sample_request(request_id="overflow-1"))
        store.record_request(sample_request(request_id="overflow-2"))

        self.assertEqual(store.dropped_count(), 2)

    def test_dropped_count_starts_at_zero(self):
        cfg = {"observability": {"history": {"enabled": True, "path": ":memory:"}}}
        store = RequestHistoryStore(cfg)
        self.assertEqual(store.dropped_count(), 0)

    def test_async_writer_batches_queued_requests_in_one_transaction(self):
        cfg = {
            "observability": {
                "history": {
                    "enabled": True,
                    "path": self.temp_db(),
                    "queue_size": 20,
                    "write_batch_size": 20,
                }
            }
        }
        store = RequestHistoryStore(cfg)
        self.addCleanup(store.shutdown)
        store._writer_running = True
        store.initialize()
        for index in range(8):
            store.record_request(sample_request(f"batch-{index}"))
        store._writer_running = False

        transaction_count = 0
        original_connection = store._connection

        @contextmanager
        def counted_connection():
            nonlocal transaction_count
            transaction_count += 1
            with original_connection() as conn:
                yield conn

        with patch.object(store, "_connection", counted_connection):
            store.initialize()
            store._queue.join()

        self.assertEqual(transaction_count, 1)
        self.assertEqual(store.list_requests(limit=20)["total"], 8)

    def test_shutdown_releases_pooled_database_connections(self):
        # Clear connections left eligible for collection by earlier tests so
        # this assertion observes only the store created below.
        gc.collect()
        store = self.store()
        store.initialize()

        store.shutdown()

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", ResourceWarning)
            del store
            gc.collect()
        unclosed_database_warnings = [
            warning
            for warning in caught
            if warning.category is ResourceWarning
            and "unclosed database" in str(warning.message)
        ]
        self.assertEqual(unclosed_database_warnings, [])


    def test_attempt_parameter_adaptations_are_persisted(self):
        store = self.store()
        item = sample_request("req-adapt")
        item["attempts"][0]["parameter_adaptations"] = [
            {"source": "max_token", "target": "max_tokens", "value": 64}
        ]
        store.record_request(item)
        detail = store.get_request("req-adapt")
        self.assertEqual(
            detail["attempts"][0]["parameter_adaptations"],
            [{"source": "max_token", "target": "max_tokens", "value": 64}],
        )

    def test_backfill_reprices_unpriced_rows(self):
        store = self.store()
        item = sample_request("req-unpriced")
        item["attempts"][0]["cost_status"] = "unpriced"
        item["cost_status"] = "unpriced"
        store.record_request(item)

        snapshot = {
            "input_per_million": 1.0,
            "cache_read_per_million": 0.5,
            "cache_write_per_million": 1.0,
            "output_per_million": 2.0,
            "source": "aa_cache",
            "resolved_model": "provider-model",
            "resolved_at": 1,
            "complete": True,
        }
        result = store.backfill_pending_pricing("alpha", "provider-model", snapshot)

        self.assertEqual(result["attempts_updated"], 1)
        detail = store.get_request("req-unpriced")
        self.assertEqual(detail["attempts"][0]["cost_status"], "priced")
        self.assertEqual(detail["cost_status"], "priced")
        self.assertGreater(float(detail["cost_usd"]), 0.0)

    def test_recalculate_model_costs_follows_override_changes(self):
        store = self.store()
        item = sample_request("req-recalc")
        item["attempts"][0]["cost_status"] = "priced"
        item["cost_status"] = "priced"
        store.record_request(item)

        # New manual override must reprice the stored rows.
        cfg = {"models": {"pricing_overrides": {"provider-model": {"input": 2.0, "output": 4.0}}}}
        result = store.recalculate_model_costs(cfg, [("alpha", "provider-model")])
        self.assertEqual(result["attempts_updated"], 1)
        detail = store.get_request("req-recalc")
        self.assertEqual(detail["attempts"][0]["pricing_source"], "manual_override")
        self.assertEqual(detail["attempts"][0]["cost_status"], "priced")
        # 4 uncached input * 2.0 + 6 output * 4.0, per million.
        self.assertAlmostEqual(float(detail["cost_usd"]), 4 * 2.0 / 1e6 + 6 * 4.0 / 1e6, places=12)

        # Override removed and no AA fallback: rows flip back to pending and
        # the key is reported unresolved so the resolver can re-enqueue it.
        result = store.recalculate_model_costs({}, [("alpha", "provider-model")])
        self.assertEqual(result["unresolved"], [["alpha", "provider-model"]])
        detail = store.get_request("req-recalc")
        self.assertEqual(detail["attempts"][0]["cost_status"], "pending")

    def test_distinct_model_keys_lists_provider_model_pairs(self):
        store = self.store()
        store.record_request(sample_request("req-a", provider="alpha"))
        store.record_request(sample_request("req-b", provider="beta"))
        keys = store.distinct_model_keys()
        self.assertIn(("alpha", "provider-model"), keys)
        self.assertIn(("beta", "provider-model"), keys)


if __name__ == "__main__":
    unittest.main()
