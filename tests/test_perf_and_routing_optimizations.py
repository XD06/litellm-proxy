#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Comprehensive regression tests for performance, smart routing, health check,
client disconnect cancellation, model discovery, and dashboard caching optimizations.
"""
from __future__ import annotations

import gzip
import io
import json
import os
import sqlite3
import tempfile
import threading
import time
import unittest
from http.server import HTTPServer
from types import SimpleNamespace
from unittest.mock import patch
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

import config_loader
import model_registry
import sse2json
from history_store import RequestHistoryStore
from observability import ProxyObservability
from probe_coordinator import ProbeCoordinator
from router import Attempt, UpstreamRouter
from stream_adapters import (
    ClientDisconnectError,
    prefetch_first_stream_line,
    relay_sse_stream,
)


def _sample_record(idx: int, *, provider: str = "alpha", status_code: int = 200) -> dict:
    ts = time.time() - (20 - idx)
    return {
        "request_id": f"req-perf-{idx:04d}",
        "client_format": "chat_completions",
        "endpoint": "chat_completions",
        "model": f"gpt-4o-{idx % 3}",
        "stream": bool(idx % 2),
        "path": "/v1/chat/completions",
        "status_code": status_code,
        "duration_ms": 120 + idx,
        "first_byte_ms": 40 + idx,
        "started_at": ts - 0.1,
        "finished_at": ts,
        "usage": {
            "input_tokens": 100 + idx,
            "output_tokens": 50 + idx,
            "total_tokens": 150 + 2 * idx,
        },
        "cost_usd": 0.002 * (idx + 1),
        "cost_status": "exact",
        "attempts": [
            {
                "attempt_no": 1,
                "provider": provider,
                "key_index": idx % 2,
                "provider_model": "gpt-4o",
                "upstream_format": "chat_completions",
                "outcome": "success" if status_code == 200 else "failed",
                "duration_ms": 120 + idx,
                "first_byte_ms": 40 + idx,
                "http_status": status_code,
                "usage": {
                    "input_tokens": 100 + idx,
                    "output_tokens": 50 + idx,
                    "total_tokens": 150 + 2 * idx,
                },
                "cost_usd": 0.002 * (idx + 1),
                "cost_status": "exact",
            }
        ],
    }


class HistoryStoreOptimizationTests(unittest.TestCase):
    def test_list_requests_parity_filters_and_pagination(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "history.db")
            store = RequestHistoryStore(
                {"observability": {"history": {"enabled": True, "path": db_path, "sync_mode": True}}}
            )
            try:
                for i in range(12):
                    prov = "alpha" if i % 2 == 0 else "beta"
                    code = 200 if i < 9 else 502
                    store.record_request(_sample_record(i, provider=prov, status_code=code))

                page1 = store.list_requests(limit=5, offset=0)
                self.assertIsNotNone(page1)
                self.assertEqual(page1["total"], 12)
                self.assertEqual(len(page1["items"]), 5)
                # Newest first
                self.assertEqual(page1["items"][0]["request_id"], "req-perf-0011")
                first_item = page1["items"][0]
                self.assertEqual(first_item["providers"], ["beta"])
                self.assertEqual(first_item["attempts_count"], 1)
                self.assertEqual(first_item["routing_summary"]["final_provider"], "beta")
                self.assertEqual(first_item["usage"]["total_tokens"], 172)

                alpha_only = store.list_requests(filters={"provider": "alpha"}, limit=20)
                self.assertEqual(alpha_only["total"], 6)
                self.assertTrue(
                    all(item["providers"] == ["alpha"] for item in alpha_only["items"])
                )

                err_only = store.list_requests(filters={"status_code": 502}, limit=20)
                self.assertEqual(err_only["total"], 3)
            finally:
                store.shutdown()

    def test_migrate_v1_schema_creates_composite_indexes(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "legacy_v1.db")
            conn = sqlite3.connect(db_path)
            conn.row_factory = sqlite3.Row
            try:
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
                        duration_ms INTEGER NOT NULL DEFAULT 0,
                        started_at REAL NOT NULL DEFAULT 0,
                        finished_at REAL NOT NULL DEFAULT 0,
                        total_tokens INTEGER NOT NULL DEFAULT 0,
                        error TEXT NOT NULL DEFAULT ''
                    );
                    CREATE TABLE attempts (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        request_id TEXT NOT NULL,
                        attempt_no INTEGER NOT NULL DEFAULT 0,
                        provider TEXT NOT NULL DEFAULT '',
                        key_index INTEGER NOT NULL DEFAULT 0,
                        provider_model TEXT NOT NULL DEFAULT '',
                        upstream_format TEXT NOT NULL DEFAULT '',
                        outcome TEXT NOT NULL DEFAULT ''
                    );
                    """
                )
                conn.commit()
                RequestHistoryStore._migrate_schema(conn)
                idx_rows = conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='index'"
                ).fetchall()
            finally:
                conn.close()

            index_names = {r[0] for r in idx_rows}
            self.assertIn("idx_requests_finished_id", index_names)
            self.assertIn("idx_attempts_provider_request", index_names)
            self.assertIn("idx_requests_model_profile_finished", index_names)
            self.assertIn("idx_attempts_cost_lookup", index_names)


class ObservabilityCacheTests(unittest.TestCase):
    def test_snapshot_version_cache_and_external_recent_sync(self):
        obs = ProxyObservability({"observability": {"history": {"enabled": False}}})
        snap_before = obs.snapshot()
        self.assertEqual(snap_before["counters"]["requests_total"], 0)

        obs.record_request_start(
            "r1",
            client_format="chat_completions",
            endpoint="chat_completions",
            model="gpt-4o",
            stream=False,
            path="/v1/chat/completions",
        )
        attempt = Attempt(
            request_id="r1",
            attempt_no=1,
            provider="alpha",
            key_index=0,
            key="sk-1",
            url="https://api.alpha.test/v1/chat/completions",
            headers={},
            provider_model="gpt-4o",
            upstream_format="chat_completions",
        )
        obs.record_attempt("r1", attempt, outcome="success", first_byte_ms=42)
        obs.record_request_end("r1", status_code=200)

        snap_after = obs.snapshot()
        lite_after = obs.snapshot_lite()
        self.assertEqual(snap_after["counters"]["requests_total"], 1)
        self.assertEqual(lite_after["counters"]["requests_total"], 1)
        self.assertGreater(obs.recent_real_success_at("alpha", "gpt-4o"), 0.0)
        summary = obs.provider_activity_summary()
        self.assertIn("alpha", summary)
        self.assertEqual(summary["alpha"]["ok"], 1)

        # Simulate external edit to _recent as legacy unit tests occasionally do
        obs._recent.append(
            {
                "request_id": "r-ext",
                "finished_at": time.time() + 5,
                "model": "claude-sonnet",
                "status_code": 200,
                "client_format": "chat_completions",
                "attempts": [
                    {
                        "provider": "beta",
                        "key_index": 0,
                        "outcome": "success",
                        "first_byte_ms": 55,
                    }
                ],
            }
        )
        self.assertGreater(obs.recent_real_success_at("beta", "claude-sonnet"), 0.0)
        summary_after_ext = obs.provider_activity_summary()
        self.assertIn("beta", summary_after_ext)
        self.assertEqual(summary_after_ext["beta"]["ok"], 1)


class RouterInlineEWMATests(unittest.TestCase):
    def _make_cfg(self):
        return {
            "routing": {
                "provider_select": "auto",
                "default_provider_pool": ["p1", "p2"],
                "max_attempts": 4,
            },
            "providers": {
                "p1": {
                    "enabled": True,
                    "priority": 100,
                    "base_url": "https://api.p1.test",
                    "keys": [{"key": "sk-p1-0"}, {"key": "sk-p1-1"}],
                    "formats": {"chat_completions": {"enabled": True, "path": "/v1/chat/completions"}},
                },
                "p2": {
                    "enabled": True,
                    "priority": 95,
                    "base_url": "https://api.p2.test",
                    "keys": [{"key": "sk-p2-0"}],
                    "formats": {"chat_completions": {"enabled": True, "path": "/v1/chat/completions"}},
                },
            },
            "models": {
                "models_source": "union",
                "assume_supports_unknown_models": True,
            },
        }

    def test_inline_ewma_demotes_slow_failing_provider_and_migrates(self):
        cfg = self._make_cfg()
        router = UpstreamRouter(cfg)
        p1_attempt = Attempt(
            request_id="r1",
            attempt_no=1,
            provider="p1",
            key_index=0,
            key="sk-p1-0",
            url="https://api.p1.test/v1/chat/completions",
            headers={},
            provider_model="gpt-4o",
            upstream_format="chat_completions",
        )
        p2_attempt = Attempt(
            request_id="r2",
            attempt_no=1,
            provider="p2",
            key_index=0,
            key="sk-p2-0",
            url="https://api.p2.test/v1/chat/completions",
            headers={},
            provider_model="gpt-4o",
            upstream_format="chat_completions",
        )

        # Feed fast healthy signal to p2, slow + server_error signals to p1
        # (2 failures keep p1 un-cooled while its inline EWMA demotes priority below p2)
        for _ in range(3):
            router.report_success(p2_attempt, latency_ms=100.0)
            router.report_success(p1_attempt, latency_ms=12000.0)
        for _ in range(2):
            router.report_failure(p1_attempt, error_type="server_error", http_status=503)

        self.assertLess(
            router._auto_adjusted_priority("p1", 100),
            router._auto_adjusted_priority("p2", 95),
        )
        attempts = list(router.iter_attempts("gpt-4o", False, "r-order"))
        self.assertGreaterEqual(len(attempts), 2)
        self.assertEqual(attempts[0].provider, "p2")

        # Migration preserves inline live EWMA state
        router2 = UpstreamRouter(cfg)
        router2.migrate_state_from(router)
        self.assertIn("p1", router2._live_metrics)
        self.assertLess(
            router2._auto_adjusted_priority("p1", 100),
            router2._auto_adjusted_priority("p2", 95),
        )


class ClientDisconnectCancellationTests(unittest.TestCase):
    def test_stream_writer_and_prefetch_raise_client_disconnect(self):
        class _DeadWfile:
            def write(self, _data):
                raise BrokenPipeError("client gone")

            def flush(self):
                pass

        class _SlowSocketUpstream:
            def __init__(self):
                self.closed = False
                sock = SimpleNamespace(settimeout=lambda _t: None)
                self.fp = SimpleNamespace(raw=SimpleNamespace(_sock=sock))

            def readline(self):
                return b""

            def close(self):
                self.closed = True

        # Writer disconnect propagates as ClientDisconnectError
        upstream = io.BytesIO(b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\ndata: [DONE]\n\n')
        with self.assertRaises(ClientDisconnectError):
            relay_sse_stream(upstream, _DeadWfile(), client_format="chat_completions")

        # Prefetch disconnect check cancels immediately
        sock_up = _SlowSocketUpstream()
        with self.assertRaises(ClientDisconnectError):
            prefetch_first_stream_line(sock_up, 5.0, client_disconnect_fn=lambda: True)
        self.assertTrue(sock_up.closed)

        # A heartbeat-only connection never raises a socket timeout.
        sock_up = _SlowSocketUpstream()
        lines = iter([b": heartbeat\n", b"data: late\n"])
        sock_up.readline = lambda: next(lines)
        disconnected = iter([False, True])
        with patch("stream_adapters.time.monotonic", side_effect=[0, 0, 0.3]):
            with self.assertRaises(ClientDisconnectError):
                prefetch_first_stream_line(sock_up, 5.0, client_disconnect_fn=lambda: next(disconnected))
        self.assertTrue(sock_up.closed)

    def test_chat_handler_client_disconnect_logs_499_without_report_failure(self):
        report_failures = []
        attempt = Attempt(
            request_id="req-disc",
            attempt_no=1,
            provider="alpha",
            key_index=0,
            key="sk-alpha",
            url="https://api.alpha.test/v1/chat/completions",
            headers={},
            provider_model="gpt-4o",
            upstream_format="chat_completions",
        )

        class _RouterStub:
            def iter_attempts(self, *args, **kwargs):
                yield attempt

            def masked_key(self, _k):
                return "sk-***"

            def report_success(self, *args, **kwargs):
                pass

            def report_failure(self, *args, **kwargs):
                report_failures.append((args, kwargs))

        class _DisconnectOnWriteUpstream:
            class _Resp:
                def readline(self):
                    return b'data: {"choices":[{"delta":{"content":"hello"}}]}\n'

                def close(self):
                    pass

            def open_stream(self, *args, **kwargs):
                return self._Resp()

        clean_cfg = config_loader._default_config()
        clean_cfg.setdefault("models", {})["disable_client_model_map"] = True
        obs = ProxyObservability({"observability": {"history": {"enabled": False}}})
        fake_client_keys = SimpleNamespace(enabled=False, has_any_keys=lambda: False, has_enabled_keys=lambda: False)

        server = HTTPServer(("127.0.0.1", 0), sse2json.Handler)
        port = server.server_address[1]
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        try:
            with patch.object(sse2json, "CONFIG", clean_cfg), patch.object(
                sse2json, "ROUTER", _RouterStub()
            ), patch.object(sse2json, "UPSTREAM_CLIENT", _DisconnectOnWriteUpstream()), patch.object(
                sse2json, "OBSERVABILITY", obs
            ), patch.object(sse2json, "CLIENT_KEYS", fake_client_keys), patch.object(
                sse2json, "relay_sse_stream", side_effect=ClientDisconnectError("write broken")
            ):
                sse2json.RUNTIME = sse2json.RuntimeContext(
                    clean_cfg, sse2json.ROUTER, sse2json.UPSTREAM_CLIENT, obs, sse2json.AUDIT
                )
                req = Request(
                    f"http://127.0.0.1:{port}/v1/chat/completions",
                    data=json.dumps(
                        {"model": "gpt-4o", "stream": True, "messages": [{"role": "user", "content": "hi"}]}
                    ).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                try:
                    with urlopen(req, timeout=5) as resp:
                        resp.read()
                except Exception:
                    pass
                # Give request thread a moment to run record_request_end
                deadline = time.time() + 2.0
                while time.time() < deadline:
                    recent = list(obs._recent)
                    if recent:
                        break
                    time.sleep(0.02)

            self.assertEqual(report_failures, [])
            self.assertTrue(any(r.get("status_code") == 499 for r in obs._recent))
        finally:
            server.shutdown()
            server.server_close()
            t.join(timeout=2)


class ProbeCoordinatorConcurrencyTests(unittest.TestCase):
    def test_multi_provider_parallel_and_same_provider_isolated(self):
        import concurrent.futures

        coord = ProbeCoordinator(min_interval_s=0.2)
        t0 = time.monotonic()
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            futs = [
                pool.submit(coord.run_auto, ("patrol", f"p{i}", 0, "m"), lambda: time.sleep(0.08) or f"ok-{i}")
                for i in range(4)
            ]
            results = [f.result() for f in futs]
        elapsed = time.monotonic() - t0
        self.assertTrue(all(executed for executed, _ in results))
        # Parallel execution across 4 providers must take far less than 4 * 0.08s = 0.32s
        self.assertLess(elapsed, 0.25)

        # Same-provider second probe right after finishes within min_interval_s is skipped,
        # while a fresh provider is allowed.
        ok_same, _ = coord.run_auto(("patrol", "p0", 1, "m"), lambda: True)
        ok_other, _ = coord.run_auto(("patrol", "p_other", 0, "m"), lambda: True)
        self.assertFalse(ok_same)
        self.assertTrue(ok_other)


class PatrolOptimizationTests(unittest.TestCase):
    def _patrol_cfg(self, providers: dict, concurrency: int = 4) -> dict:
        cfg = config_loader._default_config()
        cfg["providers"] = providers
        cfg["health_monitor"] = {
            "patrol_delay_s": 0,
            "patrol_delay_jitter_s": 0,
            "patrol_concurrency": concurrency,
        }
        caps = cfg.setdefault("models", {}).setdefault("provider_model_capabilities", {})
        for pname in providers:
            caps[pname] = {
                "status": "ok",
                "models": ["m1", "m2", "m3", "m4", "m5"],
                "canonical_map": {f"m{i}": f"m{i}" for i in range(1, 6)},
            }
        return cfg

    def test_parallel_patrol_early_exit_and_unreachable_endpoint_short_circuit(self):
        providers = {
            "p_auth": {
                "enabled": True,
                "priority": 100,
                "base_url": "https://auth.test",
                "keys": [{"key": "sk-auth-0"}],
                "formats": {"chat_completions": {"enabled": True, "path": "/v1/chat/completions"}},
            },
            "p_net": {
                "enabled": True,
                "priority": 90,
                "base_url": "https://dead.test",
                "keys": [{"key": "sk-net-0"}, {"key": "sk-net-1"}, {"key": "sk-net-2"}],
                "formats": {"chat_completions": {"enabled": True, "path": "/v1/chat/completions"}},
            },
            "p_ok1": {
                "enabled": True,
                "priority": 80,
                "base_url": "https://ok1.test",
                "keys": [{"key": "sk-ok1-0"}],
                "formats": {"chat_completions": {"enabled": True, "path": "/v1/chat/completions"}},
            },
            "p_ok2": {
                "enabled": True,
                "priority": 70,
                "base_url": "https://ok2.test",
                "keys": [{"key": "sk-ok2-0"}],
                "formats": {"chat_completions": {"enabled": True, "path": "/v1/chat/completions"}},
            },
        }
        cfg = self._patrol_cfg(providers, concurrency=4)
        router = UpstreamRouter(cfg)
        obs = ProxyObservability({"observability": {"history": {"enabled": False}}})

        call_counts = {}
        count_lock = threading.Lock()

        class _MixedClient:
            def open_stream(self, url, headers, payload, *, proxy_url=None, remaining_timeout_s=None, first_byte_timeout_s=None):
                with count_lock:
                    call_counts[url] = call_counts.get(url, 0) + 1
                if "auth.test" in url:
                    raise HTTPError(url, 401, "unauthorized", {}, io.BytesIO(b"{}"))
                if "dead.test" in url:
                    raise URLError("Name or service not known")
                time.sleep(0.05)

                class _OkStream:
                    def readline(self):
                        return b'data: {"choices":[{"delta":{"content":"ok"}}]}\n'

                    def close(self):
                        pass

                return _OkStream()

        rt = sse2json.RuntimeContext(cfg, router, _MixedClient(), obs, sse2json.AUDIT)
        coord = ProbeCoordinator(min_interval_s=0.0)
        sse2json._patrol_probe_schedule.update({"cursor": None, "swept_keys": None, "running": False})
        t0 = time.monotonic()
        with patch.object(sse2json, "CONFIG", cfg), patch.object(
            sse2json, "PROBE_COORDINATOR", coord
        ), patch.object(sse2json, "_request_runtime", return_value=rt):
            sse2json._patrol_health_check_round(manual=True)
        elapsed = time.monotonic() - t0

        # Early-exit: auth.test tried ONCE, not 5 times for m1..m5
        self.assertEqual(call_counts.get("https://auth.test/v1/chat/completions"), 1)
        # Unreachable endpoint short-circuit: dead.test tried ONCE across all 3 keys
        self.assertEqual(call_counts.get("https://dead.test/v1/chat/completions"), 1)
        # Short-circuited probes recorded cleanly in observability
        sc_events = [e for e in obs._health_probe_events if e.get("action") == "short_circuited"]
        self.assertEqual(len(sc_events), 2)
        # Parallel patrol finished fast and cleared cursor/swept_keys
        self.assertLess(elapsed, 1.0)
        self.assertIsNone(sse2json._patrol_probe_schedule["cursor"])
        self.assertIsNone(sse2json._patrol_probe_schedule["swept_keys"])


class ModelRegistryOptimizationTests(unittest.TestCase):
    def test_parallel_per_key_discovery_and_nonblocking_union_deadline(self):
        model_registry.clear_cache()
        cfg = config_loader._default_config()
        cfg["models"]["models_source"] = "union"
        cfg["models"]["refresh_total_timeout_s"] = 0.25
        cfg["providers"] = {
            "fast": {
                "enabled": True,
                "priority": 100,
                "base_url": "https://fast.test",
                "keys": [{"key": "sk-f0"}, {"key": "sk-f1"}, {"key": "sk-f2"}],
                "formats": {"chat_completions": {"enabled": True, "path": "/v1/chat/completions"}},
            },
            "hung": {
                "enabled": True,
                "priority": 90,
                "base_url": "https://hung.test",
                "keys": [{"key": "sk-h0"}],
                "formats": {"chat_completions": {"enabled": True, "path": "/v1/chat/completions"}},
            },
        }
        router = UpstreamRouter(cfg)
        hung_release = threading.Event()

        class _DiscoveryClient:
            def fetch_models(self, base_url, models_path="", *, headers=None, timeout_s=None, proxy_url=None):
                url = f"{base_url}{models_path}"
                if "fast.test" in url:
                    time.sleep(0.06)
                    return {"data": [{"id": "gpt-4o"}]}
                hung_release.wait(timeout=3.0)
                return {"data": [{"id": "late-model"}]}

        t0 = time.monotonic()
        try:
            model_registry.fetch_upstream_models(cfg, router, _DiscoveryClient())
        finally:
            hung_release.set()
        elapsed = time.monotonic() - t0

        # Non-blocking shutdown returns right after 0.2s deadline instead of blocking 3s
        self.assertLess(elapsed, 0.9)
        fast_cap = cfg["models"]["provider_model_capabilities"].get("fast", {})
        self.assertEqual(fast_cap.get("status"), "ok")
        self.assertIn("gpt-4o", fast_cap.get("models", []))


class DashboardHttpCacheAndCompressionTests(unittest.TestCase):
    def test_resp_dashboard_cache_304_gzip_and_resp_json_gzip(self):
        class _FakeHandler:
            def __init__(self, headers):
                self.headers = headers
                self.status = None
                self.sent_headers = {}
                self.wfile = io.BytesIO()

            def send_response(self, status):
                self.status = status

            def send_header(self, k, v):
                self.sent_headers[k] = v

            def end_headers(self):
                pass

            def _resp_bytes(self, data, *, content_type, status=200, extra_headers=None):
                return sse2json.Handler._resp_bytes(self, data, content_type=content_type, status=status, extra_headers=extra_headers)

        sse2json._DASHBOARD_ASSET_CACHE.clear()
        h1 = _FakeHandler({"Accept-Encoding": "gzip"})
        sse2json.Handler._resp_dashboard(h1, "app.js")
        self.assertEqual(h1.status, 200)
        self.assertEqual(h1.sent_headers.get("Content-Encoding"), "gzip")
        self.assertEqual(h1.sent_headers.get("Vary"), "Accept-Encoding")
        etag = h1.sent_headers.get("ETag")
        self.assertTrue(etag)
        decompressed = gzip.decompress(h1.wfile.getvalue())
        self.assertGreater(len(decompressed), 10000)
        self.assertIn(b"function", decompressed)

        # Second request with matching If-None-Match returns 304 without body
        h2 = _FakeHandler({"If-None-Match": etag, "Accept-Encoding": "gzip"})
        sse2json.Handler._resp_dashboard(h2, "app.js")
        self.assertEqual(h2.status, 304)
        self.assertEqual(h2.wfile.getvalue(), b"")

        # _resp_json compresses large payloads >= 2KB when Accept-Encoding includes gzip
        large_payload = {"items": [{"idx": i, "msg": "x" * 40} for i in range(60)]}
        h3 = _FakeHandler({"Accept-Encoding": "gzip"})
        sse2json.Handler._resp_json(h3, large_payload, status=200)
        self.assertEqual(h3.status, 200)
        self.assertEqual(h3.sent_headers.get("Content-Encoding"), "gzip")
        self.assertEqual(h3.sent_headers.get("Vary"), "Accept-Encoding")
        self.assertEqual(json.loads(gzip.decompress(h3.wfile.getvalue())), large_payload)

    def test_resp_json_cached_skips_producer_on_hit_and_304(self):
        class _FakeHandler:
            def __init__(self, req_headers=None):
                self.headers = req_headers or {}
                self.status = None
                self.sent_headers = {}
                self.wfile = io.BytesIO()

            def send_response(self, status):
                self.status = status

            def send_header(self, k, v):
                self.sent_headers[k] = v

            def end_headers(self):
                pass

        calls = 0
        payload = {"items": ["x" * 256 for _ in range(16)]}

        def _produce():
            nonlocal calls
            calls += 1
            return payload

        key = ("test_cached_resp", time.monotonic_ns())
        h1 = _FakeHandler({"Accept-Encoding": "gzip"})
        sse2json.Handler._resp_json_cached(h1, key, _produce, etag=True)
        self.assertEqual(calls, 1)
        self.assertEqual(h1.status, 200)
        self.assertEqual(h1.sent_headers.get("Content-Encoding"), "gzip")
        etag = h1.sent_headers.get("ETag")
        self.assertTrue(etag)

        # Second request with If-None-Match hits cache and never invokes producer
        h2 = _FakeHandler({"If-None-Match": etag, "Accept-Encoding": "gzip"})
        sse2json.Handler._resp_json_cached(h2, key, _produce, etag=True)
        self.assertEqual(calls, 1)
        self.assertEqual(h2.status, 304)
        self.assertEqual(h2.wfile.getvalue(), b"")

        # Third request without ETag reuses pre-gzipped bytes without calling producer
        h3 = _FakeHandler({"Accept-Encoding": "gzip"})
        sse2json.Handler._resp_json_cached(h3, key, _produce, etag=True)
        self.assertEqual(calls, 1)
        self.assertEqual(h3.status, 200)
        self.assertEqual(json.loads(gzip.decompress(h3.wfile.getvalue())), payload)

    def test_models_from_capabilities_singleflight_coalesces_concurrent_rebuilds(self):
        import model_registry

        cfg = {
            "providers": {
                "p1": {"base_url": "https://p1.test", "keys": ["sk-1"], "enabled": True},
            },
            "models": {
                "models_source": "union",
                "provider_model_capabilities": {
                    "p1": {
                        "status": "ok",
                        "fetched_at": 1,
                        "models": ["m1", "m2"],
                        "canonical_map": {"m1": "m1", "m2": "m2"},
                        "variant_map": {},
                    }
                },
            },
            "routing": {},
        }
        model_registry.clear_cache()
        model_registry._union_dirty = True
        rebuild_calls = 0
        orig_rebuild = model_registry.rebuild_models_union_snapshot

        def _slow_rebuild(*args, **kwargs):
            nonlocal rebuild_calls
            rebuild_calls += 1
            time.sleep(0.05)
            return orig_rebuild(*args, **kwargs)

        results = []
        with patch.object(model_registry, "rebuild_models_union_snapshot", side_effect=_slow_rebuild):
            threads = [
                threading.Thread(target=lambda: results.append(model_registry.models_from_capabilities(cfg)))
                for _ in range(4)
            ]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=5)

        self.assertEqual(len(results), 4)
        self.assertEqual(rebuild_calls, 1)
        self.assertEqual({m["id"] for m in results[0]["data"]}, {"m1", "m2"})


class StopScriptTests(unittest.TestCase):
    def _load_stop_module(self):
        import importlib.util

        path = os.path.join(os.path.dirname(os.path.dirname(__file__)), "tools", "stop_sse2json.py")
        spec = importlib.util.spec_from_file_location("stop_sse2json", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    def test_parse_cim_and_wmic_exclude_self_and_stop_script(self):
        stop_mod = self._load_stop_module()
        cim_lines = [
            "1001\tC:\\Python\\python.exe C:\\repo\\sse2json.py --port 4894",
            "1002\tpython ..\\sse2json.py",
            "1003\tpython tools\\stop_sse2json.py",
            "1004\tpython -c \"import time; time.sleep(30)\" --dummy-sse2json.py",
            "9999\tpython sse2json.py",
        ]
        self.assertEqual(
            stop_mod.parse_cim_process_lines(cim_lines, exclude_pid=9999),
            [1001, 1002, 1004],
        )

        wmic_lines = [
            "Node,CommandLine,ProcessId",
            "WIN,python sse2json.py,2001",
            "WIN,python tools/stop_sse2json.py,2002",
            "WIN,python sse2json.py,9999",
        ]
        self.assertEqual(
            stop_mod.parse_wmic_csv_lines(wmic_lines, exclude_pid=9999),
            [2001],
        )

    def test_find_pids_uses_powershell_cim_not_wmic_on_windows(self):
        stop_mod = self._load_stop_module()
        calls = []

        def _fake_run(cmd, **_kwargs):
            calls.append(cmd)
            return SimpleNamespace(returncode=0, stdout="4321\tpython sse2json.py\n")

        with patch.object(stop_mod.os, "name", "nt"), patch.object(
            stop_mod, "_resolve_powershell_exe", return_value="powershell.exe"
        ), patch.object(stop_mod.subprocess, "run", side_effect=_fake_run):
            pids = stop_mod.find_sse2json_pids(self_pid=9999)

        self.assertEqual(pids, [4321])
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], "powershell.exe")
        self.assertIn("Get-CimInstance", " ".join(calls[0]))


if __name__ == "__main__":
    unittest.main()
