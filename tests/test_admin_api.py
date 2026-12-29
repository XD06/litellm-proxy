import json
import os
import tempfile
import threading
import time
import unittest
from contextlib import contextmanager
from http.server import HTTPServer
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from unittest.mock import patch, MagicMock

import sse2json
import config_manager
from conversion_diagnostics import ConversionDiagnosticStore
from observability import ProxyObservability
from proxy_utils import key_fingerprint
from router import Attempt, UpstreamRouter, _KeyState


class FakeRouter:
    def __init__(self):
        self.calls = []

    def iter_attempts(self, canonical_model, is_stream, request_id, client_headers=None, **kwargs):
        _ = canonical_model, is_stream, request_id, client_headers, kwargs
        yield Attempt(
            request_id=request_id,
            attempt_no=1,
            provider="alpha",
            key_index=0,
            key="raw-alpha-key",
            url="https://alpha.example/v1/chat/completions",
            headers={"Authorization": "Bearer raw-alpha-key"},
            provider_model="alpha-model",
            upstream_format="chat_completions",
        )

    def report_success(self, attempt):
        _ = attempt

    def report_failure(self, attempt, **kwargs):
        _ = attempt, kwargs

    def masked_key(self, key):
        _ = key
        return "masked"

    def snapshot(self):
        return {"providers": {"alpha": {"enabled": True, "keys": [{"index": 0, "key_id": "kid"}]}}}

    def set_provider_enabled(self, provider, enabled):
        self.calls.append(("set_provider_enabled", provider, enabled))
        return provider == "alpha"

    def clear_provider_cooldown(self, provider):
        self.calls.append(("clear_provider_cooldown", provider))
        return provider == "alpha"

    def set_key_enabled(self, provider, key_index, enabled):
        self.calls.append(("set_key_enabled", provider, key_index, enabled))
        return provider == "alpha" and key_index == 0

    def clear_key_state(self, provider, key_index=None):
        self.calls.append(("clear_key_state", provider, key_index))
        return provider == "alpha" and (key_index is None or key_index == 0)


class ScopeFakeRouter(FakeRouter):
    """FakeRouter that records `allowed_providers` and honours it like the real one."""

    def __init__(self, available=("alpha", "beta")):
        super().__init__()
        self.scope_calls = []
        self.attempted = []
        self.available = set(available)

    def iter_attempts(self, canonical_model, is_stream, request_id, client_headers=None, **kwargs):
        allowed = kwargs.get("allowed_providers")
        self.scope_calls.append(allowed)
        for provider in ("alpha", "beta"):
            if allowed is not None and provider not in allowed:
                continue
            if provider not in self.available:
                continue
            self.attempted.append(provider)
            yield Attempt(
                request_id=request_id,
                attempt_no=len(self.attempted),
                provider=provider,
                key_index=0,
                key=f"raw-{provider}-key",
                url=f"https://{provider}.example/v1/chat/completions",
                headers={"Authorization": f"Bearer raw-{provider}-key"},
                provider_model=canonical_model,
                upstream_format="chat_completions",
            )


@contextmanager
def scoped_client_key(models):
    """Install a throwaway client-key store holding one scoped key."""
    import shutil

    root = tempfile.mkdtemp(prefix="client_keys_scoped_")
    store = None
    original = sse2json.CLIENT_KEYS
    try:
        store = sse2json.ClientKeyStore(
            {"client_keys": {"store_path": os.path.join(root, "keys.sqlite3")}}
        )
        _record, key = store.create_key(name="scoped", models=models)
        sse2json.CLIENT_KEYS = store
        yield key
    finally:
        sse2json.CLIENT_KEYS = original
        sse2json.model_registry.clear_cache()
        if store is not None:
            try:
                store._conn.close()
            except Exception:
                pass
        shutil.rmtree(root, ignore_errors=True)


class FakeClient:
    def request_json(self, url, headers, payload, *, proxy_url=None, remaining_timeout_s=None):
        _ = url, headers, payload, proxy_url, remaining_timeout_s
        return {
            "id": "chatcmpl_1",
            "model": "alpha-model",
            "choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": "ok"}}],
            "usage": {"prompt_tokens": 4, "completion_tokens": 6, "total_tokens": 10},
        }

    def fetch_models(self, base_url, models_path, headers, timeout_s=10, proxy_url=None):
        _ = models_path, headers, timeout_s, proxy_url
        if "beta.example" in str(base_url):
            return {"data": [{"id": "beta-model"}]}
        return {"data": [{"id": "alpha-model"}]}


class AdminApiTests(unittest.TestCase):
    def setUp(self):
        self._original_audit = sse2json.AUDIT
        sse2json.AUDIT = sse2json.AdminAuditStore({"observability": {"audit": {"enabled": False}}})
        sse2json.OBSERVABILITY.reset()
        self.server = HTTPServer(("127.0.0.1", 0), sse2json.Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base_url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        sse2json.OBSERVABILITY.reset()
        sse2json.AUDIT = self._original_audit

    def get_json(self, path, headers=None):
        req = Request(self.base_url + path, headers=headers or {}, method="GET")
        try:
            with urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read())
        except HTTPError as e:
            try:
                return e.code, json.loads(e.read())
            finally:
                e.close()

    def post_json(self, path, payload=None, headers=None):
        req = Request(
            self.base_url + path,
            data=json.dumps(payload or {}).encode("utf-8"),
            headers=headers or {"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read())
        except HTTPError as e:
            try:
                return e.code, json.loads(e.read())
            finally:
                e.close()

    def patch_json(self, path, payload=None, headers=None):
        req = Request(
            self.base_url + path,
            data=json.dumps(payload or {}).encode("utf-8"),
            headers=headers or {"Content-Type": "application/json"},
            method="PATCH",
        )
        try:
            with urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read())
        except HTTPError as e:
            try:
                return e.code, json.loads(e.read())
            finally:
                e.close()

    def get_raw(self, path, headers=None):
        req = Request(self.base_url + path, headers=headers or {}, method="GET")
        try:
            with urlopen(req, timeout=5) as resp:
                return resp.status, dict(resp.headers), resp.read()
        except HTTPError as e:
            try:
                return e.code, dict(e.headers), e.read()
            finally:
                e.close()

    def temp_overlay_path(self):
        fd, path = tempfile.mkstemp(suffix=".runtime.json")
        os.close(fd)
        os.unlink(path)

        def cleanup():
            if os.path.exists(path):
                os.unlink(path)

        self.addCleanup(cleanup)
        return path

    @contextmanager
    def runtime_config(self, manager):
        originals = {
            "CONFIG": sse2json.CONFIG,
            "CONFIG_MANAGER": sse2json.CONFIG_MANAGER,
            "ROUTER": sse2json.ROUTER,
            "UPSTREAM_CLIENT": sse2json.UPSTREAM_CLIENT,
            "OBSERVABILITY": sse2json.OBSERVABILITY,
            "AUDIT": sse2json.AUDIT,
        }
        sse2json.CONFIG = manager.config
        sse2json.CONFIG_MANAGER = manager
        sse2json.AUDIT = sse2json.AdminAuditStore(manager.config)
        sse2json._refresh_model_mapping_globals()
        try:
            yield
        finally:
            for name, value in originals.items():
                setattr(sse2json, name, value)
            sse2json._refresh_model_mapping_globals()

    def test_admin_requires_configured_key(self):
        cfg = {"server": {"admin_key": ""}, "providers": {}, "models": {}}

        with patch.object(sse2json, "CONFIG", cfg):
            status, body = self.get_json("/-/admin/status")

        self.assertEqual(status, 403)
        self.assertEqual(body["error"]["message"], "admin auth required")

    def test_static_admin_resources_support_conditional_get(self):
        cfg = {"server": {"admin_key": "admin-secret"}, "providers": {}, "models": {}}
        manager = config_manager.RuntimeConfigManager(cfg, overlay_path=self.temp_overlay_path())
        headers = {"X-Admin-Key": "admin-secret"}

        with self.runtime_config(manager):
            status, response_headers, body = self.get_raw("/-/admin/config", headers=headers)
            self.assertEqual(status, 200)
            self.assertTrue(body)
            etag = response_headers.get("ETag") or response_headers.get("Etag")
            self.assertTrue(etag)

            status, response_headers, body = self.get_raw(
                "/-/admin/config",
                headers={**headers, "If-None-Match": etag},
            )

        self.assertEqual(status, 304)
        self.assertEqual(body, b"")
        self.assertEqual(response_headers.get("ETag") or response_headers.get("Etag"), etag)

    def test_admin_status_is_lightweight_and_models_capabilities_are_separate(self):
        cfg = {
            "server": {"admin_key": "admin-secret"},
            "observability": {"recent_requests_limit": 10},
            "models": {
                "models_source": "union",
                "provider_model_capabilities": {
                    "alpha": {
                        "status": "ok",
                        "fetched_at": 123,
                        "models": ["alpha-model"],
                        "canonical_map": {"alpha-model": "alpha-model"},
                        "formats": ["chat_completions"],
                    },
                    "ghost": {
                        "status": "pending",
                        "fetched_at": 456,
                        "models": ["ghost-model"],
                        "canonical_map": {"ghost-model": "ghost-model"},
                        "formats": ["chat_completions"],
                    }
                },
                "provider_key_model_capabilities": {
                    "alpha": {
                        # Real fingerprint of "raw-alpha-key": the snapshot is
                        # keyed by key fingerprint and entries whose key is no
                        # longer configured are filtered out.
                        "8d9ab5357bf300cf": {
                            "status": "ok",
                            "key_index": 0,
                            "models": ["alpha-model"],
                            "canonical_map": {"alpha-model": "alpha-model"},
                            "fetched_at": 123,
                        }
                    }
                },
            },
            "providers": {
                "alpha": {
                    "base_url": "https://alpha.example",
                    "keys": ["raw-alpha-key"],
                    "enabled": True,
                    "formats": {
                        "chat_completions": {"enabled": True, "path": "/v1/chat/completions"},
                        "responses": {"enabled": False, "path": "/v1/responses"},
                        "anthropic_messages": {"enabled": False, "path": "/v1/messages"},
                    },
                }
            },
        }
        router = sse2json.UpstreamRouter(cfg)

        with patch.object(sse2json, "CONFIG", cfg), patch.object(sse2json, "ROUTER", router):
            status, body = self.get_json("/-/admin/status", headers={"X-Admin-Key": "admin-secret"})
            router_status, router_body = self.get_json("/-/admin/router/snapshot", headers={"X-Admin-Key": "admin-secret"})
            models_status, models_body = self.get_json(
                "/-/admin/models/capabilities",
                headers={"X-Admin-Key": "admin-secret"},
            )

        self.assertEqual(status, 200)
        self.assertEqual(body["status"], "ok")
        self.assertIn("metrics", body)
        self.assertIn("router", body)
        self.assertIn("policy", body)
        self.assertNotIn("models", body)
        self.assertIn("rule_table", body["policy"])
        self.assertEqual(router_status, 200)
        self.assertEqual(router_body, body["router"])
        self.assertNotIn("raw-alpha-key", json.dumps(router_body))
        self.assertEqual(body["policy"]["failure_policies"]["empty_visible_output"]["cooldown_scope"], "none")
        self.assertEqual(models_status, 200)
        self.assertEqual(models_body["models_epoch_ms"], sse2json._MODEL_CAPABILITY_EPOCH_MS)
        self.assertEqual(models_body["models_version"], sse2json.model_registry.models_version())
        self.assertEqual(models_body["providers"]["alpha"]["status"], "ok")
        self.assertEqual(models_body["providers"]["alpha"]["keys"][0]["key_id"], "8d9ab5357b")
        self.assertEqual(models_body["providers"]["alpha"]["keys"][0]["models"], ["alpha-model"])
        self.assertNotIn("ghost", models_body["providers"])
        self.assertNotIn("raw-alpha-key", json.dumps(body))
        self.assertNotIn("raw-alpha-key", json.dumps(models_body))

    def test_provider_activity_can_include_events_for_provider_cards(self):
        cfg = {
            "server": {"admin_key": "admin-secret"},
            "observability": {"recent_requests_limit": 10},
            "providers": {
                "alpha": {"base_url": "https://alpha.example", "keys": ["raw-alpha-key"], "enabled": True}
            },
            "models": {"disable_client_model_map": True, "provider_model_capabilities": {}},
        }
        obs = ProxyObservability(cfg)
        obs.record_request_start(
            "req-provider-activity",
            client_format="chat_completions",
            endpoint="chat_completions",
            model="alpha-model",
            stream=False,
            path="/v1/chat/completions",
        )
        obs.record_first_byte("req-provider-activity", 123)
        obs.record_attempt(
            "req-provider-activity",
            Attempt(
                request_id="req-provider-activity",
                attempt_no=1,
                provider="alpha",
                key_index=0,
                key="raw-alpha-key",
                url="https://alpha.example/v1/chat/completions",
                headers={},
                provider_model="alpha-model",
                upstream_format="chat_completions",
            ),
            outcome="success",
        )
        obs.record_request_end("req-provider-activity", status_code=200)

        with patch.object(sse2json, "CONFIG", cfg), patch.object(sse2json, "OBSERVABILITY", obs):
            status, body = self.get_json(
                "/-/admin/provider-activity?include_events=1&limit=24",
                headers={"X-Admin-Key": "admin-secret"},
            )
            light_status, light_body = self.get_json(
                "/-/admin/provider-activity?limit=24",
                headers={"X-Admin-Key": "admin-secret"},
            )

        self.assertEqual(status, 200)
        self.assertIn("alpha", body["providers"])
        self.assertEqual(body["providers"]["alpha"]["total"], 1)
        self.assertEqual(body["providers"]["alpha"]["events"][0]["requestId"], "req-provider-activity")
        self.assertEqual(body["providers"]["alpha"]["events"][0]["tone"], "ok")
        self.assertEqual(light_status, 200)
        self.assertIn("alpha", light_body["providers"])
        self.assertNotIn("events", light_body["providers"]["alpha"])
        self.assertNotIn("raw-alpha-key", json.dumps(body))
        self.assertNotIn("raw-alpha-key", json.dumps(light_body))

    def test_admin_metrics_accepts_bearer_token(self):
        cfg = {"server": {"admin_key": "admin-secret"}, "providers": {}, "models": {}}

        with patch.object(sse2json, "CONFIG", cfg):
            status, body = self.get_json(
                "/-/admin/metrics",
                headers={"Authorization": "Bearer admin-secret"},
            )

        self.assertEqual(status, 200)
        self.assertIn("counters", body)

    def test_proxy_test_requires_proxy_url(self):
        cfg = {"server": {"admin_key": "admin-secret"}, "providers": {}, "models": {}}
        headers = {"Content-Type": "application/json", "X-Admin-Key": "admin-secret"}

        with patch.object(sse2json, "CONFIG", cfg):
            status, body = self.post_json("/-/admin/proxy/test", {"proxy": ""}, headers=headers)

        self.assertEqual(status, 200)
        self.assertFalse(body["result"]["ok"])
        self.assertIn("proxy is required", body["result"]["error"])

    def test_proxy_test_uses_proxy_manager(self):
        cfg = {"server": {"admin_key": "admin-secret"}, "providers": {}, "models": {}}
        headers = {"Content-Type": "application/json", "X-Admin-Key": "admin-secret"}
        fake_response = MagicMock()
        fake_response.status = 204
        fake_manager = MagicMock()
        fake_manager.request.return_value = fake_response

        with patch.object(sse2json, "CONFIG", cfg), patch("urllib3.ProxyManager", return_value=fake_manager) as proxy_manager:
            status, body = self.post_json(
                "/-/admin/proxy/test",
                {"proxy": "http://127.0.0.1:7890", "target": "https://example.com/ping", "timeout_s": 2},
                headers=headers,
            )

        self.assertEqual(status, 200)
        self.assertTrue(body["result"]["ok"])
        self.assertEqual(body["result"]["status"], 204)
        proxy_manager.assert_called_once()
        fake_manager.request.assert_called_once_with("GET", "https://example.com/ping", preload_content=False)
        fake_response.release_conn.assert_called_once()

    def test_admin_query_auth_key_is_not_returned_as_filter(self):
        cfg = {"server": {"admin_key": "admin-secret", "allow_query_admin_key": True}, "providers": {}, "models": {}}

        with patch.object(sse2json, "CONFIG", cfg):
            status, body = self.get_json("/-/admin/requests?admin_key=admin-secret&provider=alpha")

        self.assertEqual(status, 200)
        self.assertEqual(body["filters"], {"provider": "alpha"})
        self.assertNotIn("admin-secret", json.dumps(body))

    def test_admin_query_auth_disabled_by_default(self):
        cfg = {"server": {"admin_key": "admin-secret"}, "providers": {}, "models": {}}

        with patch.object(sse2json, "CONFIG", cfg):
            status, _ = self.get_json("/-/admin/requests?admin_key=admin-secret&provider=alpha")

        self.assertEqual(status, 403)

    def test_admin_model_usage_list_and_detail_are_server_aggregated(self):
        db_path = self.temp_overlay_path() + ".sqlite3"
        cfg = {
            "server": {"admin_key": "admin-secret"},
            "observability": {
                "history": {"enabled": True, "path": db_path, "sync_mode": True},
                "pricing": {"resolve_missing_prices": False},
            },
            "models": {"provider_model_map": {"alpha": {"client-model": "alpha-model"}}},
            "providers": {
                "alpha": {
                    "enabled": True,
                    "keys": [{"key": "alpha-key", "models": {"client-model": "alpha-model"}}],
                    "formats": {"chat_completions": {"enabled": True}},
                    "pricing": {
                        "input_per_million": 1,
                        "cache_read_per_million": 0.1,
                        "cache_write_per_million": 1,
                        "output_per_million": 2,
                    },
                }
            },
        }
        obs = ProxyObservability(cfg)
        obs.record_request_start(
            "req-model-usage",
            client_format="chat_completions",
            endpoint="chat_completions",
            model="client-model",
            stream=True,
            path="/v1/chat/completions",
            client_ip="198.51.100.9",
        )
        obs.record_attempt(
            "req-model-usage",
            Attempt(
                request_id="req-model-usage",
                attempt_no=1,
                provider="alpha",
                key_index=0,
                key="alpha-key",
                url="https://alpha.example/v1/chat/completions",
                headers={},
                provider_model="alpha-model",
                upstream_format="chat_completions",
            ),
            outcome="success",
            usage={
                "prompt_tokens": 20,
                "completion_tokens": 5,
                "prompt_tokens_details": {"cached_tokens": 10},
            },
        )
        obs.record_request_end("req-model-usage", status_code=200)
        headers = {"X-Admin-Key": "admin-secret"}

        with patch.object(sse2json, "CONFIG", cfg), patch.object(sse2json, "OBSERVABILITY", obs):
            status, listed = self.get_json("/-/admin/models/usage?range=7d", headers=headers)
            detail_status, detail = self.get_json("/-/admin/models/usage/client-model?range=7d", headers=headers)

        self.assertEqual(status, 200)
        self.assertEqual(listed["items"][0]["client_model"], "client-model")
        self.assertEqual(listed["items"][0]["usage"]["cached_input_tokens"], 10)
        self.assertEqual(listed["items"][0]["current_support_provider_count"], 1)
        self.assertEqual(detail_status, 200)
        self.assertEqual(detail["current_support"][0]["provider"], "alpha")
        # The model-data view now accepts the same range vocabulary and the same
        # source filters as the usage-statistics view, and rejects a custom range
        # without usable bounds instead of silently ignoring it.
        with patch.object(sse2json, "CONFIG", cfg), patch.object(sse2json, "OBSERVABILITY", obs):
            filtered_status, filtered = self.get_json(
                "/-/admin/models/usage?range=7d&provider=alpha&client_format=chat_completions",
                headers=headers,
            )
            missed_status, missed = self.get_json(
                "/-/admin/models/usage?range=7d&provider=beta", headers=headers
            )
            bad_range_status, bad_range = self.get_json(
                "/-/admin/models/usage?range=custom", headers=headers
            )
            bad_detail_status, _ = self.get_json(
                "/-/admin/models/usage/client-model?range=custom", headers=headers
            )

        self.assertEqual(filtered_status, 200)
        self.assertEqual(filtered["provider"], "alpha")
        self.assertEqual(filtered["client_format"], "chat_completions")
        self.assertEqual(filtered["total"], 1)
        self.assertEqual(missed_status, 200)
        self.assertEqual(missed["total"], 0)
        self.assertEqual(bad_range_status, 400)
        self.assertIn("custom range requires start < end", bad_range["error"]["message"])
        self.assertEqual(bad_detail_status, 400)

    def test_admin_usage_statistics_endpoints_and_clear_are_authenticated(self):
        db_path = self.temp_overlay_path() + ".sqlite3"
        cfg = {
            "server": {"admin_key": "admin-secret"},
            "observability": {
                "history": {"enabled": True, "path": db_path, "sync_mode": True},
                "usage_statistics": {
                    "enabled": True,
                    "hourly_retention_days": 90,
                    "reporting_timezone": "UTC",
                },
                "pricing": {"resolve_missing_prices": False},
            },
            "models": {},
            "providers": {},
        }
        obs = ProxyObservability(cfg)
        obs.record_request_start(
            "req-lifetime-stats",
            client_format="chat_completions",
            endpoint="chat_completions",
            model="client-model",
            stream=False,
            path="/v1/chat/completions",
        )
        obs.record_attempt(
            "req-lifetime-stats",
            Attempt(
                request_id="req-lifetime-stats",
                attempt_no=1,
                provider="alpha",
                key_index=0,
                key="alpha-key",
                url="https://alpha.example/v1/chat/completions",
                headers={},
                provider_model="alpha-model",
                upstream_format="chat_completions",
            ),
            outcome="success",
            usage={"prompt_tokens": 20, "completion_tokens": 5, "total_tokens": 25},
        )
        obs.record_request_end("req-lifetime-stats", status_code=200)
        headers = {"X-Admin-Key": "admin-secret", "Content-Type": "application/json"}

        with patch.object(sse2json, "CONFIG", cfg), patch.object(sse2json, "OBSERVABILITY", obs):
            unauthorized, _ = self.get_json("/-/admin/usage-statistics/summary?range=all")
            status, summary = self.get_json(
                "/-/admin/usage-statistics/summary?range=all",
                headers=headers,
            )
            timeseries_status, timeseries = self.get_json(
                "/-/admin/usage-statistics/timeseries?range=7d&metric=tokens",
                headers=headers,
            )
            breakdown_status, breakdown = self.get_json(
                "/-/admin/usage-statistics/breakdown?range=all&group_by=provider&sort=cost",
                headers=headers,
            )
            dimensions_status, dimensions = self.get_json(
                "/-/admin/usage-statistics/dimensions",
                headers=headers,
            )
            bad_clear, bad_body = self.post_json(
                "/-/admin/usage-statistics/clear",
                {"confirm": "wrong"},
                headers=headers,
            )
            clear_status, cleared = self.post_json(
                "/-/admin/usage-statistics/clear",
                {"confirm": "clear_usage_statistics"},
                headers=headers,
            )
            _, after = self.get_json(
                "/-/admin/usage-statistics/summary?range=all",
                headers=headers,
            )

        self.assertEqual(unauthorized, 403)
        self.assertEqual(status, 200)
        self.assertEqual(summary["summary"]["requests"], 1)
        self.assertEqual(summary["summary"]["usage"]["total_tokens"], 25)
        self.assertEqual(timeseries_status, 200)
        self.assertTrue(timeseries["points"])
        self.assertEqual(breakdown_status, 200)
        self.assertEqual(breakdown["items"][0]["dimension"], "alpha")
        self.assertEqual(dimensions_status, 200)
        self.assertEqual(dimensions["models"], ["client-model"])
        self.assertEqual(bad_clear, 400)
        self.assertIn("clear_usage_statistics", bad_body["error"]["message"])
        self.assertEqual(clear_status, 200)
        self.assertEqual(cleared["action"], "usage_statistics_cleared")
        self.assertEqual(after["summary"]["requests"], 0)

    def test_admin_usage_statistics_rejects_invalid_range_and_group(self):
        cfg = {"server": {"admin_key": "admin-secret"}, "providers": {}, "models": {}}
        headers = {"X-Admin-Key": "admin-secret"}

        with patch.object(sse2json, "CONFIG", cfg):
            range_status, range_body = self.get_json(
                "/-/admin/usage-statistics/summary?range=invalid",
                headers=headers,
            )
            group_status, group_body = self.get_json(
                "/-/admin/usage-statistics/breakdown?group_by=key",
                headers=headers,
            )

        self.assertEqual(range_status, 400)
        self.assertIn("unsupported statistics range", range_body["error"]["message"])
        self.assertEqual(group_status, 400)
        self.assertIn("unsupported breakdown group", group_body["error"]["message"])

    def test_admin_routing_returns_router_and_policy(self):
        cfg = {
            "server": {"admin_key": "admin-secret"},
            "routing": {"max_attempts": 3, "connect_timeout_s": 1, "read_timeout_s": 2},
            "retry": {
                "retryable_status": [429, 500],
                "key_fatal_status": [401],
                "failure_policies": {
                    "server_error": {"cooldown_scope": "provider", "provider_cooldown_s": 20}
                },
            },
            "providers": {},
            "models": {},
        }

        with patch.object(sse2json, "CONFIG", cfg), patch.object(sse2json, "ROUTER", FakeRouter()):
            status, body = self.get_json("/-/admin/routing", headers={"X-Admin-Key": "admin-secret"})

        self.assertEqual(status, 200)
        self.assertIn("router", body)
        self.assertEqual(body["policy"]["max_attempts"], 3)
        self.assertIn("400_404_model_not_found", body["policy"]["rules"])
        self.assertIn("failure_policies", body["policy"])
        self.assertEqual(body["policy"]["failure_policies"]["server_error"]["cooldown_scope"], "provider")
        self.assertEqual(body["policy"]["failure_policies"]["server_error"]["provider_cooldown_s"], 20)
        self.assertTrue(any(rule["match"] == "HTTP 200 empty visible output" for rule in body["policy"]["rule_table"]))

    def test_admin_mutations_require_auth_and_do_not_execute(self):
        cfg = {"server": {"admin_key": "admin-secret"}, "providers": {}, "models": {}}
        router = FakeRouter()

        with patch.object(sse2json, "CONFIG", cfg), patch.object(sse2json, "ROUTER", router):
            status, body = self.post_json("/-/admin/providers/alpha/disable")

        self.assertEqual(status, 403)
        self.assertEqual(body["error"]["message"], "admin auth required")
        self.assertEqual(router.calls, [])

    def test_admin_can_disable_enable_provider_and_clear_cooldown(self):
        cfg = {
            "server": {"admin_key": "admin-secret"},
            "providers": {"alpha": {"keys": ["raw-alpha-key"], "enabled": True}},
            "models": {},
        }
        router = FakeRouter()
        headers = {"Content-Type": "application/json", "X-Admin-Key": "admin-secret"}

        with patch.object(sse2json, "CONFIG", cfg), patch.object(sse2json, "ROUTER", router):
            disable_status, disable_body = self.post_json("/-/admin/providers/alpha/disable", headers=headers)
            enable_status, enable_body = self.post_json("/-/admin/providers/alpha/enable", headers=headers)
            clear_status, clear_body = self.post_json("/-/admin/providers/alpha/cooldown/clear", headers=headers)
            missing_status, missing_body = self.post_json("/-/admin/providers/missing/disable", headers=headers)

        self.assertEqual(disable_status, 200)
        self.assertEqual(disable_body["action"], "provider_disabled")
        self.assertIn("router", disable_body)
        self.assertEqual(enable_status, 200)
        self.assertEqual(enable_body["action"], "provider_enabled")
        self.assertEqual(clear_status, 200)
        self.assertEqual(clear_body["action"], "provider_cooldown_cleared")
        self.assertEqual(missing_status, 404)
        self.assertIn("unknown provider", missing_body["error"]["message"])
        self.assertNotIn("raw-alpha-key", json.dumps([disable_body, enable_body, clear_body, missing_body]))

    def test_admin_can_disable_enable_key_and_clear_state(self):
        cfg = {
            "server": {"admin_key": "admin-secret"},
            "providers": {"alpha": {"keys": ["raw-alpha-key"], "enabled": True}},
            "models": {},
        }
        router = FakeRouter()
        headers = {"Content-Type": "application/json", "X-Admin-Key": "admin-secret"}

        with patch.object(sse2json, "CONFIG", cfg), patch.object(sse2json, "ROUTER", router):
            disable_status, disable_body = self.post_json("/-/admin/providers/alpha/keys/0/disable", headers=headers)
            enable_status, enable_body = self.post_json("/-/admin/providers/alpha/keys/0/enable", headers=headers)
            clear_status, clear_body = self.post_json("/-/admin/providers/alpha/keys/0/state/clear", headers=headers)
            bad_status, bad_body = self.post_json("/-/admin/providers/alpha/keys/9/disable", headers=headers)

        self.assertEqual(disable_status, 200)
        self.assertEqual(disable_body["action"], "key_disabled")
        self.assertEqual(enable_status, 200)
        self.assertEqual(enable_body["action"], "key_enabled")
        self.assertEqual(clear_status, 200)
        self.assertEqual(clear_body["action"], "key_state_cleared")
        self.assertEqual(bad_status, 404)
        self.assertIn("unknown key", bad_body["error"]["message"])
        self.assertNotIn("raw-alpha-key", json.dumps([disable_body, enable_body, clear_body, bad_body]))

    def test_admin_models_refresh_clears_cache_and_fetches_models(self):
        cfg = {
            "server": {"admin_key": "admin-secret"},
            "models": {"provider_model_capabilities": {}},
            "providers": {
                "alpha": {"base_url": "https://alpha.example", "keys": ["raw-alpha-key"], "enabled": True}
            },
        }
        headers = {"Content-Type": "application/json", "X-Admin-Key": "admin-secret"}

        def fake_fetch_models():
            cfg["models"]["provider_model_capabilities"] = {
                "alpha": {
                    "status": "ok",
                    "fetched_at": 456,
                    "models": ["alpha-model"],
                    "canonical_map": {"alpha-model": "alpha-model"},
                    "formats": ["chat_completions"],
                }
            }
            return {"data": [{"id": "alpha-model"}]}

        # When MODEL_DISCOVERY_QUEUE is available, refresh is async (non-blocking).
        mock_queue = MagicMock()
        with patch.object(sse2json, "CONFIG", cfg), patch.object(
            sse2json, "MODEL_DISCOVERY_QUEUE", mock_queue
        ), patch.object(sse2json, "_enabled_provider_names", return_value=["alpha"]), patch.object(
            sse2json, "_mark_provider_models_pending"
        ) as mock_pending:
            status, body = self.post_json("/-/admin/models/refresh", headers=headers)

        self.assertEqual(status, 200)
        self.assertEqual(body["action"], "models_refreshed")
        # Async: all providers enqueued for background discovery
        mock_queue.enqueue_all.assert_called_once_with(force=True)
        mock_pending.assert_called_once_with("alpha")

    def test_admin_provider_models_refresh_refreshes_one_provider(self):
        cfg = {
            "server": {"admin_key": "admin-secret"},
            "models": {"provider_model_capabilities": {}},
            "providers": {"alpha": {"base_url": "https://alpha.example", "keys": ["raw-alpha-key"], "enabled": True}},
        }
        headers = {"Content-Type": "application/json", "X-Admin-Key": "admin-secret"}

        # Async refresh: the endpoint enqueues to the discovery queue instead
        # of blocking on upstream I/O.  The provider is marked "pending" and
        # the queue fetches in the background.
        mock_queue = MagicMock()
        with patch.object(sse2json, "CONFIG", cfg), patch.object(
            sse2json, "MODEL_DISCOVERY_QUEUE", mock_queue
        ):
            status, body = self.post_json("/-/admin/providers/alpha/models/refresh", headers=headers)

        self.assertEqual(status, 200)
        self.assertEqual(body["action"], "provider_models_refreshed")
        self.assertEqual(body["provider"], "alpha")
        # Provider should be marked pending (async refresh in progress)
        self.assertEqual(body["models"]["providers"]["alpha"]["status"], "pending")
        # Discovery queue was enqueued with force=True
        mock_queue.enqueue.assert_called_once_with("alpha", force=True)

    def test_admin_provider_models_refresh_unknown_provider(self):
        cfg = {
            "server": {"admin_key": "admin-secret"},
            "models": {"provider_model_capabilities": {}},
            "providers": {},
        }
        headers = {"Content-Type": "application/json", "X-Admin-Key": "admin-secret"}
        with patch.object(sse2json, "CONFIG", cfg):
            status, body = self.post_json("/-/admin/providers/missing/models/refresh", headers=headers)

        self.assertEqual(status, 404)
        self.assertIn("unknown provider", body["error"]["message"])

    def test_admin_provider_models_disabled_updates_config(self):
        cfg = {
            "server": {"admin_key": "admin-secret"},
            "models": {
                "models_source": "union",
                "provider_model_capabilities": {
                    "alpha": {
                        "status": "ok",
                        "fetched_at": 456,
                        "models": ["alpha/raw"],
                        "canonical_map": {"alpha-model": "alpha/raw"},
                        "formats": ["chat_completions"],
                    }
                },
            },
            "providers": {"alpha": {"base_url": "https://alpha.example", "keys": ["raw-alpha-key"], "enabled": True}},
        }
        manager = config_manager.RuntimeConfigManager(cfg, overlay_path=self.temp_overlay_path())
        headers = {"Content-Type": "application/json", "X-Admin-Key": "admin-secret"}

        with self.runtime_config(manager):
            status, body = self.patch_json(
                "/-/admin/providers/alpha/models/disabled",
                {"models": {"alpha-model": True}},
                headers=headers,
            )
            models_status, models_body = self.get_json("/v1/models")

        self.assertEqual(status, 200)
        self.assertEqual(body["action"], "provider_models_disabled_updated")
        self.assertTrue(manager.config["models"]["provider_model_disabled"]["alpha"]["alpha-model"])
        self.assertEqual(models_status, 200)
        self.assertNotIn("alpha-model", [m["id"] for m in models_body["data"]])

    def test_group_aliases_keep_catalog_merged_and_limit_failover(self):
        keys = ["alpha-one", "alpha-two", "alpha-three"]
        cfg = {
            "server": {"admin_key": "admin-secret"},
            "models": {"models_source": "union", "provider_model_capabilities": {
                "alpha": {"status": "ok", "models": ["raw"], "canonical_map": {"shared": "raw"}},
            }},
            "providers": {
                "alpha": {"base_url": "https://alpha.example", "keys": keys},
                "other": {"base_url": "https://alpha.example", "keys": ["another"], "static_models": ["raw"]},
            },
        }
        manager = config_manager.RuntimeConfigManager(cfg, overlay_path=self.temp_overlay_path())
        kids = [entry["key_id"] for entry in manager.snapshot()["providers"]["alpha"]["keys"]]
        groups = [dict(id="a", name="普通", key_ids=kids[:1], weight=70, priority=1),
                  dict(id="b", name="高速", key_ids=kids[1:], weight=30, priority=2)]
        rows = [dict(group_id="a", alias="shared-basic"), dict(group_id="b", alias="shared-fast")]
        payload = {"raw_model": "raw", "aliases_only": True, "group_aliases": rows, "revision": 1}
        headers = {"Content-Type": "application/json", "X-Admin-Key": "admin-secret"}
        path = "/-/admin/providers/alpha/models/map"
        with self.runtime_config(manager):
            group_path = "/-/admin/providers/alpha/key-groups"
            status, body = self.patch_json(group_path, dict(group_mode="weighted", key_groups=groups, revision=0), headers=headers)
            self.assertEqual(status, 200, body)
            status, body = self.patch_json(path, payload, headers=headers)
            self.assertEqual(status, 200, body)
            self.assertEqual(body["config"]["providers"]["alpha"]["group_aliases"], [dict(row, raw_model="raw") for row in rows])
            self.assertEqual(self.patch_json(path, payload, headers=headers)[0], 400)
            _, catalog = self.get_json("/v1/models")
            ids = [entry["id"] for entry in catalog["data"]]
            self.assertEqual(ids.count("shared"), 1)
            self.assertIn("shared-fast", ids)
            status, picker = self.get_json("/-/admin/client-keys/catalog", headers=headers)
            self.assertEqual(status, 200)
            self.assertIn("shared-fast", next(group["models"] for group in picker["providers"] if group["name"] == "alpha"))
            with scoped_client_key(["alpha:shared-fast"]) as client:
                auth = {"Authorization": "Bearer " + client}
                status, limited = self.get_json("/v1/models", headers=auth)
                self.assertEqual([m["id"] for m in limited["data"]], ["shared-fast"])
                status, _ = self.post_json("/v1/chat/completions", {"model": "shared", "messages": []}, headers=auth)
                self.assertEqual(status, 403)
            router = sse2json.ROUTER

            def attempts(model, **kw):
                return [(a.provider, a.key_index, a.provider_model)
                        for a in router.iter_attempts(model, False, "test", **kw)]
            self.assertEqual(attempts("shared-fast"), [("alpha", 1, "raw"), ("alpha", 2, "raw")])
            self.assertEqual(attempts("shared-fast", allowed_providers={"other"}), [])
            self.assertEqual(attempts("shared-basic"), [("alpha", 0, "raw")])
            starts = [attempts("shared", allowed_providers={"alpha"})[0][1] for _ in range(100)]
            self.assertEqual(starts.count(0), 70)
            self.assertEqual(starts.count(1), 30)
            router.set_key_enabled("alpha", 1, False)
            self.assertEqual(attempts("shared-fast"), [("alpha", 2, "raw")])
            router.set_key_enabled("alpha", 1, True)
            for invalid in [dict(raw_model="other"), dict(group_aliases=[dict(group_id="a", alias="shared")])]:
                self.assertEqual(self.patch_json(path, dict(payload, revision=2, **invalid), headers=headers)[0], 400)
            self.assertEqual(self.patch_json(group_path, dict(group_mode="priority", key_groups=groups, revision=2), headers=headers)[0], 200)
            router = sse2json.ROUTER
            self.assertEqual([i for _, i, _ in attempts("shared", allowed_providers={"alpha"})], [1, 2, 0])
            self.assertEqual(self.patch_json(path, dict(payload, revision=3, hide_default=True), headers=headers)[0], 200)
            router = sse2json.ROUTER
            self.assertNotIn("shared", [m["id"] for m in self.get_json("/v1/models")[1]["data"]])
            self.assertEqual(attempts("shared", allowed_providers={"alpha"}), [])
            self.assertEqual(self.patch_json(path, dict(payload, revision=4, group_aliases=[]), headers=headers)[0], 200)
            self.assertNotIn("shared-fast", [m["id"] for m in self.get_json("/v1/models")[1]["data"]])

    def test_key_group_batch_rules_group_disabled_and_scoped_static_models_e2e(self):
        keys = ["alpha-one", "alpha-two"]
        cfg = {
            "server": {"admin_key": "admin-secret"},
            "models": {
                "models_source": "union",
                "provider_model_capabilities": {
                    "alpha": {"status": "ok", "models": ["raw"], "canonical_map": {"shared": "raw"}},
                },
            },
            "providers": {
                "alpha": {"base_url": "https://alpha.example", "keys": keys},
            },
        }
        manager = config_manager.RuntimeConfigManager(cfg, overlay_path=self.temp_overlay_path())
        kids = [entry["key_id"] for entry in manager.snapshot()["providers"]["alpha"]["keys"]]
        groups = [
            {"id": "a", "name": "Basic", "key_ids": kids[:1], "weight": 50, "priority": 1},
            {"id": "b", "name": "Fast", "key_ids": kids[1:], "weight": 50, "priority": 2, "alias_suffix": "-fast"},
        ]
        headers = {"Content-Type": "application/json", "X-Admin-Key": "admin-secret"}
        with patch.object(sse2json, "CLIENT_KEYS", None), self.runtime_config(manager):
            status, _ = self.patch_json(
                "/-/admin/providers/alpha/key-groups",
                {"group_mode": "weighted", "key_groups": groups, "hide_all_defaults": False, "revision": 0},
                headers=headers,
            )
            self.assertEqual(status, 200)

            status, body = self.patch_json(
                "/-/admin/providers/alpha/static-models",
                {"group_static_models": {"b": ["b-static"]}, "revision": 1},
                headers=headers,
            )
            self.assertEqual(status, 200, body)

            _, catalog = self.get_json("/v1/models")
            ids = [m["id"] for m in catalog["data"]]
            self.assertIn("shared", ids)
            self.assertIn("shared-fast", ids)
            self.assertIn("b-static", ids)
            self.assertIn("b-static-fast", ids)

            # Group-level disable of "raw" on group b removes "shared-fast" while keeping "shared" on group a.
            status, body = self.patch_json(
                "/-/admin/providers/alpha/models/map",
                {"raw_model": "raw", "aliases_only": True, "group_disabled": {"b": True}, "revision": 2},
                headers=headers,
            )
            self.assertEqual(status, 200, body)
            _, catalog2 = self.get_json("/v1/models")
            ids2 = [m["id"] for m in catalog2["data"]]
            self.assertIn("shared", ids2)
            self.assertNotIn("shared-fast", ids2)

            # Also disable group a -> "shared" disappears completely.
            status, _ = self.patch_json(
                "/-/admin/providers/alpha/models/map",
                {"raw_model": "raw", "aliases_only": True, "group_disabled": {"a": True}, "revision": 3},
                headers=headers,
            )
            self.assertEqual(status, 200)
            _, catalog3 = self.get_json("/v1/models")
            self.assertNotIn("shared", [m["id"] for m in catalog3["data"]])

            # Check admin client-key catalog still sees b-static and b-static-fast.
            status, picker = self.get_json("/-/admin/client-keys/catalog", headers=headers)
            self.assertEqual(status, 200)
            alpha_models = next(p["models"] for p in picker["providers"] if p["name"] == "alpha")
            self.assertIn("b-static-fast", alpha_models)
            self.assertNotIn("shared", alpha_models)

    def test_admin_provider_model_mapping_renames_auto_model(self):
        cfg = {
            "server": {"admin_key": "admin-secret"},
            "models": {
                "models_source": "union",
                "provider_model_capabilities": {
                    "alpha": {
                        "status": "ok",
                        "fetched_at": 456,
                        "models": ["alpha/raw"],
                        "canonical_map": {"alpha-model": "alpha/raw"},
                        "formats": ["chat_completions"],
                    }
                },
            },
            "providers": {"alpha": {"base_url": "https://alpha.example", "keys": ["raw-alpha-key"], "enabled": True}},
        }
        manager = config_manager.RuntimeConfigManager(cfg, overlay_path=self.temp_overlay_path())
        headers = {"Content-Type": "application/json", "X-Admin-Key": "admin-secret"}

        with self.runtime_config(manager):
            status, body = self.patch_json(
                "/-/admin/providers/alpha/models/map",
                {"old_model": "alpha-model", "model": "client-alpha", "raw_model": "alpha/raw"},
                headers=headers,
            )
            models_status, models_body = self.get_json("/v1/models")

        self.assertEqual(status, 200)
        self.assertEqual(body["action"], "provider_model_mapping_updated")
        self.assertEqual(manager.config["models"]["provider_model_map"]["alpha"]["client-alpha"], "alpha/raw")
        self.assertEqual(models_status, 200)
        model_ids = [m["id"] for m in models_body["data"]]
        self.assertIn("client-alpha", model_ids)
        self.assertNotIn("alpha-model", model_ids)

    def test_admin_model_mapping_preserves_disabled_same_named_raw_model(self):
        keys = ["alpha-key-a", "alpha-key-b"]
        key_capabilities = {
            key_fingerprint(key): {
                "status": "ok",
                "models": ["deepseek-v4-flash", "deepseek-v4-flash-free"],
                "canonical_map": {
                    "deepseek-v4-flash": "deepseek-v4-flash",
                    "deepseek-v4-flash-free": "deepseek-v4-flash-free",
                },
            }
            for key in keys
        }
        cfg = {
            "server": {"admin_key": "admin-secret"},
            "routing": {
                "default_provider_pool": ["alpha"],
                "provider_select": "priority_failover",
            },
            "models": {
                "models_source": "union",
                "provider_model_disabled": {
                    "alpha": {"deepseek-v4-flash": True}
                },
                "provider_model_capabilities": {
                    "alpha": {
                        "status": "ok",
                        "models": ["deepseek-v4-flash", "deepseek-v4-flash-free"],
                        "canonical_map": {
                            "deepseek-v4-flash": "deepseek-v4-flash",
                            "deepseek-v4-flash-free": "deepseek-v4-flash-free",
                        },
                    }
                },
                "provider_key_model_capabilities": {"alpha": key_capabilities},
            },
            "providers": {
                "alpha": {
                    "base_url": "https://alpha.example",
                    "keys": keys,
                    "enabled": True,
                }
            },
        }
        manager = config_manager.RuntimeConfigManager(
            cfg, overlay_path=self.temp_overlay_path()
        )
        headers = {
            "Content-Type": "application/json",
            "X-Admin-Key": "admin-secret",
        }

        with self.runtime_config(manager):
            status, _body = self.patch_json(
                "/-/admin/providers/alpha/models/map",
                {
                    "old_model": "deepseek-v4-flash-free",
                    "model": "deepseek-v4-flash",
                    "raw_model": "deepseek-v4-flash-free",
                },
                headers=headers,
            )
            models_status, models_body = self.get_json("/v1/models")
            attempts = list(
                sse2json.ROUTER.iter_attempts(
                    "deepseek-v4-flash", False, "req-admin-conflicting-models"
                )
            )

        self.assertEqual(status, 200)
        self.assertEqual(models_status, 200)
        self.assertTrue(
            manager.config["models"]["provider_model_disabled"]["alpha"][
                "deepseek-v4-flash"
            ]
        )
        self.assertEqual(
            manager.config["models"]["provider_model_map"]["alpha"][
                "deepseek-v4-flash"
            ],
            "deepseek-v4-flash-free",
        )
        self.assertIn(
            "deepseek-v4-flash", [model["id"] for model in models_body["data"]]
        )
        self.assertEqual(
            [(attempt.key_index, attempt.provider_model) for attempt in attempts],
            [
                (0, "deepseek-v4-flash-free"),
                (1, "deepseek-v4-flash-free"),
            ],
        )

    def test_admin_provider_model_variants_update_runtime_routing(self):
        cfg = {
            "server": {"admin_key": "admin-secret"},
            "routing": {"default_provider_pool": ["alpha"], "provider_select": "priority_failover"},
            "models": {
                "provider_model_capabilities": {
                    "alpha": {
                        "status": "ok",
                        "models": ["grok-4.3-low", "grok-4.3-high"],
                        "canonical_map": {
                            "grok-4.3-low": "grok-4.3-low",
                            "grok-4.3-high": "grok-4.3-high",
                        },
                    }
                }
            },
            "providers": {"alpha": {"base_url": "https://alpha.example", "keys": ["raw-alpha-key"], "enabled": True}},
        }
        manager = config_manager.RuntimeConfigManager(cfg, overlay_path=self.temp_overlay_path())
        headers = {"Content-Type": "application/json", "X-Admin-Key": "admin-secret"}

        with self.runtime_config(manager):
            status, body = self.patch_json(
                "/-/admin/providers/alpha/models/grok-4.3/variants",
                {
                    "variants": [
                        {"model": "grok-4.3-low", "priority": 10},
                        {"model": "grok-4.3-high", "priority": 100},
                    ]
                },
                headers=headers,
            )
            attempts = list(
                sse2json.ROUTER.iter_attempts("grok-4.3", False, "req-admin-variants")
            )
            delete_status, _delete_body = self.patch_json(
                "/-/admin/providers/alpha/models/grok-4.3/variants",
                {"variants": []},
                headers=headers,
            )
            attempts_after_delete = list(
                sse2json.ROUTER.iter_attempts("grok-4.3", False, "req-admin-variants-deleted")
            )

        self.assertEqual(status, 200)
        self.assertEqual(body["action"], "provider_model_variants_updated")
        self.assertEqual(
            [attempt.provider_model for attempt in attempts],
            ["grok-4.3-high", "grok-4.3-low"],
        )
        self.assertEqual(delete_status, 200)
        self.assertNotIn(
            "grok-4.3",
            (manager.config["models"].get("provider_model_variants") or {}).get("alpha", {}),
        )
        self.assertEqual(attempts_after_delete, [])

    def test_admin_static_model_update_is_immediately_advertised_and_routable(self):
        cfg = {
            "server": {"admin_key": "admin-secret"},
            "routing": {"default_provider_pool": ["alpha"], "provider_select": "priority_failover"},
            "models": {
                "models_source": "union",
                "provider_model_capabilities": {
                    "alpha": {
                        "status": "ok",
                        "models": ["discovered-model"],
                        "canonical_map": {"discovered-model": "discovered-model"},
                    }
                },
            },
            "providers": {
                "alpha": {
                    "base_url": "https://alpha.example",
                    "keys": [
                        {
                            "key": "raw-alpha-key",
                            "proxy": "http://127.0.0.1:9000",
                            "models": {"other-model": "other-model"},
                        }
                    ],
                    "enabled": True,
                }
            },
        }
        manager = config_manager.RuntimeConfigManager(cfg, overlay_path=self.temp_overlay_path())
        headers = {"Content-Type": "application/json", "X-Admin-Key": "admin-secret"}

        with self.runtime_config(manager):
            status, _body = self.patch_json(
                "/-/admin/providers/alpha",
                {"static_models": ["manual-static-model"]},
                headers=headers,
            )
            models_status, models_body = self.get_json("/v1/models")
            attempts = list(
                sse2json.ROUTER.iter_attempts(
                    "manual-static-model",
                    False,
                    "req-admin-static-model",
                )
            )

        self.assertEqual(status, 200)
        self.assertEqual(models_status, 200)
        self.assertIn("manual-static-model", [item["id"] for item in models_body["data"]])
        self.assertEqual(len(attempts), 1)
        self.assertEqual(attempts[0].provider, "alpha")
        self.assertEqual(attempts[0].provider_model, "manual-static-model")
        self.assertEqual(attempts[0].proxy_url, "http://127.0.0.1:9000")

    def test_hot_priority_response_returns_authoritative_router_snapshot(self):
        cfg = {
            "server": {"admin_key": "admin-secret"},
            "routing": {"default_provider_pool": ["alpha"]},
            "models": {},
            "providers": {
                "alpha": {
                    "base_url": "https://alpha.example",
                    "keys": ["raw-alpha-key"],
                    "enabled": True,
                    "priority": 10,
                }
            },
        }
        manager = config_manager.RuntimeConfigManager(cfg, overlay_path=self.temp_overlay_path())
        headers = {"Content-Type": "application/json", "X-Admin-Key": "admin-secret"}

        runtime_router = UpstreamRouter(manager.config)
        with self.runtime_config(manager), patch.object(sse2json, "ROUTER", runtime_router):
            status, body = self.patch_json(
                "/-/admin/providers/alpha/priority",
                {"priority": 90},
                headers=headers,
            )

        self.assertEqual(status, 200)
        self.assertEqual(body["router"]["providers"]["alpha"]["priority"], 90)
        self.assertTrue(body["router"]["providers"]["alpha"]["priority_override_active"])

    def test_provider_priority_top_priority_toggle_and_reset(self):
        cfg = {
            "server": {"admin_key": "admin-secret"},
            "models": {},
            "providers": {
                "alpha": {
                    "base_url": "https://alpha.example",
                    "keys": ["raw-alpha-key"],
                    "enabled": True,
                    "priority": 10,
                },
                "beta": {
                    "base_url": "https://beta.example",
                    "keys": ["raw-beta-key"],
                    "enabled": True,
                    "priority": 393,
                },
            },
        }
        manager = config_manager.RuntimeConfigManager(cfg, overlay_path=self.temp_overlay_path())
        headers = {"Content-Type": "application/json", "X-Admin-Key": "admin-secret"}
        runtime_router = UpstreamRouter(manager.config)

        with self.runtime_config(manager), patch.object(sse2json, "ROUTER", runtime_router):
            # Pin alpha -> #1 above beta (393)
            s1, b1 = self.patch_json("/-/admin/providers/alpha/priority", {"top_priority": True}, headers=headers)
            self.assertEqual(s1, 200)
            self.assertTrue(b1["top_priority"])
            self.assertEqual(b1["top_priority_rank"], 1)
            self.assertGreater(b1["priority"], 393)
            self.assertEqual(b1["configured_priority"], 10)

            # Pin beta -> beta becomes #1, alpha becomes #2
            s2, b2 = self.patch_json("/-/admin/providers/beta/priority", {"top_priority": True}, headers=headers)
            self.assertEqual(s2, 200)
            self.assertEqual(b2["top_priority_rank"], 1)
            self.assertEqual(b2["router"]["providers"]["beta"]["top_priority_rank"], 1)
            self.assertEqual(b2["router"]["providers"]["alpha"]["top_priority_rank"], 2)

            # Unpin beta -> restores beta default 393; alpha back to #1
            s3, b3 = self.patch_json("/-/admin/providers/beta/priority", {"top_priority": False}, headers=headers)
            self.assertEqual(s3, 200)
            self.assertFalse(b3["top_priority"])
            self.assertEqual(b3["priority"], 393)
            self.assertEqual(b3["router"]["providers"]["alpha"]["top_priority_rank"], 1)

            # Reset alpha -> restores alpha default 10
            s4, b4 = self.patch_json("/-/admin/providers/alpha/priority", {"reset": True}, headers=headers)
            self.assertEqual(s4, 200)
            self.assertEqual(b4["priority"], 10)
            self.assertFalse(b4["router"]["providers"]["alpha"]["top_priority_active"])
            self.assertFalse(b4["router"]["providers"]["alpha"]["priority_override_active"])

    def test_disabling_key_or_provider_syncs_v1_models_and_catalog(self):
        from proxy_utils import key_fingerprint

        k0 = "sk-alpha-key-zero"
        k1 = "sk-alpha-key-one"
        fp0 = key_fingerprint(k0)
        fp1 = key_fingerprint(k1)
        cfg = {
            "server": {"admin_key": "admin-secret"},
            "models": {
                "models_source": "union",
                "provider_model_capabilities": {
                    "alpha": {
                        "status": "ok",
                        "fetched_at": 100,
                        "models": ["model-k0", "model-k1", "model-shared"],
                        "canonical_map": {
                            "model-k0": "model-k0",
                            "model-k1": "model-k1",
                            "model-shared": "model-shared",
                        },
                        "formats": ["chat_completions"],
                    },
                    "beta": {
                        "status": "ok",
                        "fetched_at": 100,
                        "models": ["model-beta"],
                        "canonical_map": {"model-beta": "model-beta"},
                        "formats": ["chat_completions"],
                    },
                },
                "provider_key_model_capabilities": {
                    "alpha": {
                        fp0: {
                            "status": "ok",
                            "models": ["model-k0", "model-shared"],
                            "canonical_map": {"model-k0": "model-k0", "model-shared": "model-shared"},
                        },
                        fp1: {
                            "status": "ok",
                            "models": ["model-k1", "model-shared"],
                            "canonical_map": {"model-k1": "model-k1", "model-shared": "model-shared"},
                        },
                    }
                },
            },
            "providers": {
                "alpha": {
                    "base_url": "https://alpha.example",
                    "keys": [k0, k1],
                    "enabled": True,
                    "key_groups": [
                        {"id": "g0", "name": "Group 0", "priority": 2, "key_ids": [fp0[:10]], "alias_suffix": "-g0"},
                        {"id": "g1", "name": "Group 1", "priority": 1, "key_ids": [fp1[:10]]},
                    ],
                },
                "beta": {
                    "base_url": "https://beta.example",
                    "keys": ["sk-beta-key"],
                    "enabled": True,
                },
            },
        }
        manager = config_manager.RuntimeConfigManager(cfg, overlay_path=self.temp_overlay_path())
        headers = {"Content-Type": "application/json", "X-Admin-Key": "admin-secret"}
        runtime_router = UpstreamRouter(manager.config)
        sse2json.model_registry.clear_cache()

        with self.runtime_config(manager), patch.object(sse2json, "ROUTER", runtime_router):
            # Initially all models + g0 batch aliases are present
            _, m0 = self.get_json("/v1/models", headers=headers)
            ids0 = {item["id"] for item in m0["data"]}
            self.assertTrue({"model-k0", "model-k1", "model-shared", "model-k0-g0", "model-beta"}.issubset(ids0))

            # Disable key 0 -> model-k0 and g0 aliases disappear immediately, model-k1 & model-shared stay
            v_before = sse2json.model_registry.models_version()
            s_off, _ = self.post_json("/-/admin/providers/alpha/keys/0/disable", {}, headers=headers)
            self.assertEqual(s_off, 200)
            self.assertGreater(sse2json.model_registry.models_version(), v_before)
            _, m1 = self.get_json("/v1/models", headers=headers)
            ids1 = {item["id"] for item in m1["data"]}
            self.assertNotIn("model-k0", ids1)
            self.assertNotIn("model-k0-g0", ids1)
            self.assertNotIn("model-shared-g0", ids1)
            self.assertIn("model-k1", ids1)
            self.assertIn("model-shared", ids1)
            self.assertIn("model-beta", ids1)

            # Disable key 1 as well (all alpha keys disabled) -> all alpha models disappear
            s_off2, _ = self.post_json("/-/admin/providers/alpha/keys/1/disable", {}, headers=headers)
            self.assertEqual(s_off2, 200)
            _, m2 = self.get_json("/v1/models", headers=headers)
            ids2 = {item["id"] for item in m2["data"]}
            self.assertEqual(ids2, {"model-beta"})

            # Re-enable key 0 -> model-k0, model-shared and g0 aliases immediately return
            s_on, _ = self.post_json("/-/admin/providers/alpha/keys/0/enable", {}, headers=headers)
            self.assertEqual(s_on, 200)
            _, m3 = self.get_json("/v1/models", headers=headers)
            ids3 = {item["id"] for item in m3["data"]}
            self.assertIn("model-k0", ids3)
            self.assertIn("model-k0-g0", ids3)
            self.assertIn("model-shared", ids3)
            self.assertNotIn("model-k1", ids3)

            # Runtime disable whole provider beta -> model-beta disappears immediately
            s_poff, _ = self.post_json("/-/admin/providers/beta/disable", {}, headers=headers)
            self.assertEqual(s_poff, 200)
            _, m4 = self.get_json("/v1/models", headers=headers)
            ids4 = {item["id"] for item in m4["data"]}
            self.assertNotIn("model-beta", ids4)
            self.assertIn("model-k0", ids4)

    def test_client_models_uses_saved_capabilities_without_upstream_fetch(self):
        cfg = {
            "server": {"admin_key": "admin-secret"},
            "models": {
                "models_source": "union",
                "provider_model_capabilities": {
                    "alpha": {
                        "status": "ok",
                        "fetched_at": 456,
                        "models": ["alpha/raw"],
                        "canonical_map": {"alpha-model": "alpha/raw"},
                        "formats": ["chat_completions"],
                    }
                },
            },
            "providers": {"alpha": {"base_url": "https://alpha.example", "keys": ["raw-alpha-key"], "enabled": True}},
        }
        router = sse2json.UpstreamRouter(cfg)
        sse2json.model_registry.clear_cache()

        with patch.object(sse2json, "CONFIG", cfg), patch.object(sse2json, "ROUTER", router), patch.object(
            sse2json, "fetch_upstream_models", side_effect=AssertionError("client /v1/models must not fetch upstream")
        ):
            status, body = self.get_json("/v1/models")

        self.assertEqual(status, 200)
        self.assertEqual([m["id"] for m in body["data"]], ["alpha-model"])

    def test_client_key_scope_filters_v1_models(self):
        cfg = {
            "server": {"admin_key": "admin-secret"},
            "models": {
                "models_source": "union",
                "provider_model_capabilities": {
                    "alpha": {
                        "status": "ok",
                        "fetched_at": 456,
                        "models": ["alpha/raw"],
                        "canonical_map": {"alpha-model": "alpha/raw"},
                        "formats": ["chat_completions"],
                    },
                    "beta": {
                        "status": "ok",
                        "fetched_at": 456,
                        "models": ["beta/raw"],
                        "canonical_map": {"beta-model": "beta/raw"},
                        "formats": ["chat_completions"],
                    },
                },
            },
            "providers": {
                "alpha": {"base_url": "https://alpha.example", "keys": ["raw-alpha-key"], "enabled": True},
                "beta": {"base_url": "https://beta.example", "keys": ["raw-beta-key"], "enabled": True},
            },
        }
        router = sse2json.UpstreamRouter(cfg)
        sse2json.model_registry.clear_cache()
        original = sse2json.CLIENT_KEYS
        import shutil

        root = tempfile.mkdtemp(prefix="client_keys_models_")
        store = None
        open_store = None
        try:
            store = sse2json.ClientKeyStore(
                {"client_keys": {"store_path": os.path.join(root, "keys.sqlite3")}}
            )
            _limited, limited_key = store.create_key(name="limited", models=["alpha-model"])
            _unrestricted, all_key = store.create_key(name="all", models="*")
            sse2json.CLIENT_KEYS = store
            with patch.object(sse2json, "CONFIG", cfg), patch.object(sse2json, "ROUTER", router):
                limited_status, limited = self.get_json(
                    "/v1/models", headers={"Authorization": "Bearer " + limited_key}
                )
                all_status, all_body = self.get_json(
                    "/v1/models", headers={"Authorization": "Bearer " + all_key}
                )
                admin_status, admin_body = self.get_json(
                    "/v1/models", headers={"X-Admin-Key": "admin-secret"}
                )
                missing_status, _missing = self.get_json("/v1/models")

            # Open mode (no keys issued) must keep the full catalog.
            open_store = sse2json.ClientKeyStore(
                {"client_keys": {"store_path": os.path.join(root, "empty.sqlite3")}}
            )
            sse2json.CLIENT_KEYS = open_store
            with patch.object(sse2json, "CONFIG", cfg), patch.object(sse2json, "ROUTER", router):
                open_status, open_body = self.get_json("/v1/models")
        finally:
            sse2json.CLIENT_KEYS = original
            sse2json.model_registry.clear_cache()
            # Windows keeps an open sqlite3 file locked; close the handles
            # before removing the temp directory.
            for scoped_store in (store, open_store):
                if scoped_store is not None:
                    try:
                        scoped_store._conn.close()
                    except Exception:
                        pass
            shutil.rmtree(root, ignore_errors=True)

        self.assertEqual(limited_status, 200)
        self.assertEqual([m["id"] for m in limited["data"]], ["alpha-model"])
        self.assertEqual((limited["first_id"], limited["last_id"]), ("alpha-model", "alpha-model"))
        self.assertEqual(all_status, 200)
        self.assertEqual([m["id"] for m in all_body["data"]], ["alpha-model", "beta-model"])
        self.assertEqual(admin_status, 200)
        self.assertEqual(len(admin_body["data"]), 2)
        self.assertEqual(missing_status, 401)
        self.assertEqual(open_status, 200)
        self.assertEqual(len(open_body["data"]), 2)

    def test_client_key_provider_scoped_allowlist_filters_catalog_and_access(self):
        cfg = {
            "server": {"admin_key": "admin-secret"},
            "models": {
                "models_source": "union",
                "disable_client_model_map": True,
                "provider_model_capabilities": {
                    "alpha": {
                        "status": "ok",
                        "fetched_at": 456,
                        "models": ["alpha/raw"],
                        "canonical_map": {"alpha-model": "alpha/raw"},
                        "formats": ["chat_completions"],
                    },
                    "beta": {
                        "status": "ok",
                        "fetched_at": 456,
                        "models": ["beta/raw"],
                        "canonical_map": {"beta-model": "beta/raw"},
                        "formats": ["chat_completions"],
                    },
                },
            },
            "providers": {
                "alpha": {"base_url": "https://alpha.example", "keys": ["raw-alpha-key"], "enabled": True},
                "beta": {"base_url": "https://beta.example", "keys": ["raw-beta-key"], "enabled": True},
            },
            "routing": {"connect_timeout_s": 1, "read_timeout_s": 1, "max_attempts": 1},
        }
        router = sse2json.UpstreamRouter(cfg)
        sse2json.model_registry.clear_cache()
        with scoped_client_key(["alpha:alpha-model"]) as key:
            headers = {"Content-Type": "application/json", "Authorization": "Bearer " + key}
            with patch.object(sse2json, "CONFIG", cfg), patch.object(sse2json, "ROUTER", FakeRouter()), patch.object(
                sse2json, "UPSTREAM_CLIENT", FakeClient()
            ), patch.object(sse2json, "DISABLE_MAP", True):
                catalog_status, catalog = self.get_json("/v1/models", headers=headers)
                ok_status, _ok = self.post_json(
                    "/v1/chat/completions",
                    {"model": "alpha-model", "messages": [{"role": "user", "content": "hi"}]},
                    headers=headers,
                )
                denied_status, denied = self.post_json(
                    "/v1/chat/completions",
                    {"model": "beta-model", "messages": [{"role": "user", "content": "hi"}]},
                    headers=headers,
                )

        self.assertEqual(catalog_status, 200)
        self.assertEqual([m["id"] for m in catalog["data"]], ["alpha-model"])
        self.assertEqual(ok_status, 200)
        self.assertEqual(denied_status, 403)
        self.assertEqual(denied["error"]["code"], "model_not_allowed")

    def test_all_proxy_entries_forward_provider_scope_and_fail_closed(self):
        cfg = {
            "server": {"admin_key": "admin-secret"},
            "models": {"disable_client_model_map": True},
            "routing": {"connect_timeout_s": 1, "read_timeout_s": 1, "max_attempts": 2},
            "providers": {},
        }
        entries = [
            ("/v1/chat/completions", {"model": "shared-model", "messages": [{"role": "user", "content": "hi"}]}),
            ("/openai/v1/responses", {"model": "shared-model", "input": "hi"}),
            ("/v1/messages", {"model": "shared-model", "max_tokens": 16, "messages": [{"role": "user", "content": "hi"}]}),
            ("/v1/embeddings", {"model": "shared-model", "input": "hi"}),
        ]
        statuses = []
        with scoped_client_key(["alpha:shared-model"]) as key:
            headers = {"Content-Type": "application/json", "Authorization": "Bearer " + key}
            # A provider-scoped key must reach every proxy entry with the same
            # restriction, and only the pinned provider may produce attempts.
            available_router = ScopeFakeRouter(available=("alpha", "beta"))
            with patch.object(sse2json, "CONFIG", cfg), patch.object(sse2json, "ROUTER", available_router), patch.object(
                sse2json, "UPSTREAM_CLIENT", FakeClient()
            ), patch.object(sse2json, "DISABLE_MAP", True):
                for path, payload in entries:
                    status, _body = self.post_json(path, payload, headers=headers)
                    statuses.append((path, status))
            self.assertEqual(available_router.scope_calls, [{"alpha"}] * 4)
            self.assertEqual(available_router.attempted, ["alpha"] * 4)

            # Pinned provider has no usable key: every entry fails directly
            # (503) instead of failing over to the unrestricted beta provider.
            blocked_router = ScopeFakeRouter(available=())
            with patch.object(sse2json, "CONFIG", cfg), patch.object(sse2json, "ROUTER", blocked_router), patch.object(
                sse2json, "UPSTREAM_CLIENT", FakeClient()
            ), patch.object(sse2json, "DISABLE_MAP", True):
                for path, payload in entries:
                    status, body = self.post_json(path, payload, headers=headers)
                    self.assertEqual(status, 503, f"{path} must fail closed without a candidate")
                    self.assertEqual(body["error"]["code"], "no_eligible_candidate")
            self.assertEqual(blocked_router.scope_calls, [{"alpha"}] * 4)
            self.assertEqual(blocked_router.attempted, [], "no attempt may fall over to beta")

        for path, status in statuses:
            self.assertEqual(status, 200, f"{path} must complete with the pinned provider")

    def test_client_key_scope_helper_is_inert_without_key_context(self):
        # An admin-key / open-mode request has no TLS client-key context: the
        # helper must return None so all four proxy entries keep their exact
        # pre-scoping behavior. This is the "did I break routing?" regression.
        original = getattr(sse2json._client_key_tls, "ctx", None)
        try:
            sse2json._client_key_tls.ctx = None
            self.assertIsNone(sse2json._client_key_allowed_providers("any-model"))
            sse2json._client_key_tls.ctx = {"models": ["alpha:any-model"]}
            self.assertEqual(
                sse2json._client_key_allowed_providers("any-model"), {"alpha"}
            )
            sse2json._client_key_tls.ctx = {"models": ["any-model"]}
            self.assertIsNone(sse2json._client_key_allowed_providers("any-model"))
            sse2json._client_key_tls.ctx = {"models": ["alpha:other"]}
            self.assertIsNone(sse2json._client_key_allowed_providers("any-model"))
        finally:
            sse2json._client_key_tls.ctx = original

    def test_client_key_catalog_endpoint_returns_provider_tree(self):
        cfg = {
            "server": {"admin_key": "admin-secret"},
            "models": {
                "models_source": "union",
                "client_model_map": {"alias-model": "alpha-model"},
                "provider_model_capabilities": {
                    "alpha": {
                        "status": "ok",
                        "fetched_at": 456,
                        "models": ["alpha/raw"],
                        "canonical_map": {"alpha-model": "alpha/raw"},
                        "formats": ["chat_completions"],
                    },
                    "beta": {
                        "status": "ok",
                        "fetched_at": 456,
                        "models": ["beta/raw"],
                        "canonical_map": {"beta-model": "beta/raw"},
                        "formats": ["chat_completions"],
                    },
                },
            },
            "providers": {
                "alpha": {"base_url": "https://alpha.example", "keys": ["raw-alpha-key"], "enabled": True},
                "beta": {"base_url": "https://beta.example", "keys": ["raw-beta-key"], "enabled": True},
            },
        }
        router = sse2json.UpstreamRouter(cfg)
        sse2json.model_registry.clear_cache()
        with patch.object(sse2json, "CONFIG", cfg), patch.object(sse2json, "ROUTER", router):
            status, body = self.get_json(
                "/-/admin/client-keys/catalog",
                headers={"X-Admin-Key": "admin-secret"},
            )
        sse2json.model_registry.clear_cache()

        self.assertEqual(status, 200)
        self.assertEqual(body["models"], ["alpha-model", "beta-model", "alias-model"])
        by_name = {item["name"]: item for item in body["providers"]}
        self.assertEqual(by_name["alpha"]["models"], ["alpha-model"])
        self.assertEqual(by_name["beta"]["models"], ["beta-model"])
        self.assertNotIn("alias-model", by_name["alpha"]["models"] + by_name["beta"]["models"])

    def test_metrics_record_successful_proxy_request(self):
        cfg = {
            "server": {"admin_key": "admin-secret"},
            "models": {"disable_client_model_map": True},
            "observability": {"recent_requests_limit": 10},
            "providers": {"alpha": {"pricing": {"input_per_million": 1.0, "output_per_million": 2.0}}},
            "routing": {"connect_timeout_s": 1, "read_timeout_s": 1, "max_attempts": 1},
        }
        obs = ProxyObservability(cfg)

        with patch.object(sse2json, "CONFIG", cfg), patch.object(sse2json, "ROUTER", FakeRouter()), patch.object(
            sse2json, "UPSTREAM_CLIENT", FakeClient()
        ), patch.object(sse2json, "OBSERVABILITY", obs), patch.object(sse2json, "DISABLE_MAP", True):
            status, body = self.post_json(
                "/v1/chat/completions",
                {"model": "client-model", "messages": [{"role": "user", "content": "hello"}]},
            )
            metrics_status, metrics = self.get_json("/-/admin/metrics", headers={"X-Admin-Key": "admin-secret"})
            # /-/admin/metrics is the lightweight poll payload (no recent_requests);
            # /-/admin/metrics/full carries the full ring for the requests view.
            full_status, full_metrics = self.get_json("/-/admin/metrics/full", headers={"X-Admin-Key": "admin-secret"})

        self.assertEqual(status, 200)
        self.assertEqual(body["choices"][0]["message"]["content"], "ok")
        self.assertEqual(metrics_status, 200)
        self.assertEqual(full_status, 200)
        self.assertEqual(metrics["counters"]["requests_total"], 1)
        self.assertEqual(metrics["counters"]["requests_success"], 1)
        self.assertEqual(metrics["counters"]["attempts_success"], 1)
        self.assertEqual(metrics["counters"]["request_failure_rate"], 0.0)
        self.assertEqual(metrics["counters"]["attempt_failure_rate"], 0.0)
        self.assertEqual(metrics["failure_summary"]["failed_attempts"], 0)
        self.assertEqual(metrics["counters"]["usage"]["input_tokens"], 4)
        self.assertEqual(metrics["counters"]["usage"]["output_tokens"], 6)
        self.assertEqual(metrics["counters"]["usage"]["total_tokens"], 10)
        self.assertAlmostEqual(metrics["counters"]["usage"]["cost_usd"], 0.000016)
        # The lightweight metrics payload intentionally omits recent_requests.
        self.assertNotIn("recent_requests", metrics)
        expected_usage = {
            "input_tokens": 4,
            "uncached_input_tokens": 4,
            "cached_input_tokens": 0,
            "cache_write_tokens": 0,
            "output_tokens": 6,
            "reasoning_tokens": 0,
            "total_tokens": 10,
        }
        self.assertEqual(full_metrics["recent_requests"][0]["usage"], expected_usage)
        self.assertAlmostEqual(full_metrics["recent_requests"][0]["cost_usd"], 0.000016)
        self.assertEqual(full_metrics["recent_requests"][0]["attempts"][0]["provider"], "alpha")
        self.assertEqual(full_metrics["recent_requests"][0]["attempts"][0]["usage"], expected_usage)
        self.assertEqual(full_metrics["recent_requests"][0]["attempts"][0]["key_masked"], "raw-al**-key")
        self.assertNotIn("raw-alpha-key", json.dumps(full_metrics))

    def test_proxy_request_records_forwarded_ip_only_from_trusted_peer(self):
        cfg = {
            "server": {
                "admin_key": "admin-secret",
                "trusted_proxy_cidrs": ["127.0.0.0/8"],
                "trusted_proxy_headers": ["x-forwarded-for"],
            },
            "models": {"disable_client_model_map": True},
            "observability": {"history": {"enabled": False}},
            "providers": {"alpha": {"pricing": {"input_per_million": 1, "output_per_million": 2}}},
            "routing": {"connect_timeout_s": 1, "read_timeout_s": 1, "max_attempts": 1},
        }
        obs = ProxyObservability(cfg)

        with patch.object(sse2json, "CONFIG", cfg), patch.object(sse2json, "ROUTER", FakeRouter()), patch.object(
            sse2json, "UPSTREAM_CLIENT", FakeClient()
        ), patch.object(sse2json, "OBSERVABILITY", obs), patch.object(sse2json, "DISABLE_MAP", True):
            status, _ = self.post_json(
                "/v1/chat/completions",
                {"model": "client-model", "messages": [{"role": "user", "content": "hello"}]},
                headers={
                    "Content-Type": "application/json",
                    "X-Forwarded-For": "198.51.100.20, 127.0.0.2",
                    "User-Agent": "identity-test/1.0",
                },
            )

        self.assertEqual(status, 200)
        request = obs.snapshot()["recent_requests"][0]
        self.assertEqual(request["client_ip"], "198.51.100.20")
        self.assertEqual(request["client_ip_source"], "x-forwarded-for")
        self.assertEqual(request["user_agent"], "identity-test/1.0")

    def test_conversion_diagnostics_status_export_and_clear(self):
        headers = {"X-Admin-Key": "admin-secret"}
        with tempfile.TemporaryDirectory() as root:
            store = ConversionDiagnosticStore({
                "server": {"log_dir": root},
                "observability": {"conversion_diagnostics": {"enabled": True}},
            })
            try:
                store.record(
                    request_id="req-conversion-1",
                    stage="response",
                    source_format="responses",
                    target_format="chat_completions",
                    error=ValueError("invalid tool arguments"),
                    context={"Authorization": "Bearer secret-value"},
                )
                self.assertTrue(store.flush(timeout=2))
                with patch.object(sse2json, "CONVERSION_DIAGNOSTICS", store), patch.object(
                    sse2json,
                    "CONFIG",
                    {**sse2json.CONFIG, "server": {**(sse2json.CONFIG.get("server") or {}), "admin_key": "admin-secret"}},
                ):
                    status_code, status = self.get_json("/-/admin/conversion-diagnostics", headers=headers)
                    export_code, export_headers, exported = self.get_raw(
                        "/-/admin/conversion-diagnostics/export",
                        headers=headers,
                    )
                    denied_code, _ = self.post_json(
                        "/-/admin/conversion-diagnostics/clear",
                        {},
                        headers={"X-Admin-Key": "admin-secret", "Content-Type": "application/json"},
                    )
                    clear_code, cleared = self.post_json(
                        "/-/admin/conversion-diagnostics/clear",
                        {"confirm": "clear_conversion_diagnostics"},
                        headers={"X-Admin-Key": "admin-secret", "Content-Type": "application/json"},
                    )
            finally:
                store.close()

        self.assertEqual(status_code, 200)
        self.assertEqual(status["records"], 1)
        self.assertEqual(export_code, 200)
        self.assertIn("application/x-ndjson", export_headers.get("Content-Type", ""))
        self.assertIn("attachment", export_headers.get("Content-Disposition", ""))
        self.assertIn(b"req-conversion-1", exported)
        self.assertNotIn(b"secret-value", exported)
        self.assertEqual(denied_code, 400)
        self.assertEqual(clear_code, 200)
        self.assertTrue(cleared["cleared"])

    def test_admin_requests_list_detail_and_timeseries(self):
        cfg = {
            "server": {"admin_key": "admin-secret"},
            "models": {"disable_client_model_map": True},
            "observability": {"recent_requests_limit": 10},
            "providers": {"alpha": {"pricing": {"input_per_million": 1.0, "output_per_million": 2.0}}},
            "routing": {"connect_timeout_s": 1, "read_timeout_s": 1, "max_attempts": 1},
        }
        headers = {"X-Admin-Key": "admin-secret"}
        obs = ProxyObservability(cfg)

        with patch.object(sse2json, "CONFIG", cfg), patch.object(sse2json, "ROUTER", FakeRouter()), patch.object(
            sse2json, "UPSTREAM_CLIENT", FakeClient()
        ), patch.object(sse2json, "OBSERVABILITY", obs), patch.object(sse2json, "DISABLE_MAP", True):
            status, body = self.post_json(
                "/v1/chat/completions",
                {"model": "client-model", "messages": [{"role": "user", "content": "hello"}]},
            )
            self.assertEqual(status, 200)
            _ = body
            list_status, listed = self.get_json("/-/admin/requests?provider=alpha&status=success", headers=headers)
            request_id = listed["items"][0]["request_id"]
            detail_status, detail = self.get_json(f"/-/admin/requests/{request_id}", headers=headers)
            series_status, series = self.get_json("/-/admin/metrics/timeseries?bucket_s=60&buckets=1", headers=headers)

        self.assertEqual(list_status, 200)
        self.assertEqual(listed["total"], 1)
        self.assertEqual(listed["filters"]["provider"], "alpha")
        self.assertEqual(listed["items"][0]["providers"], ["alpha"])
        self.assertEqual(listed["items"][0]["attempt_outcomes"], ["success"])
        self.assertEqual(listed["items"][0]["status"], "success")
        expected_usage = {
            "input_tokens": 4,
            "uncached_input_tokens": 4,
            "cached_input_tokens": 0,
            "cache_write_tokens": 0,
            "output_tokens": 6,
            "reasoning_tokens": 0,
            "total_tokens": 10,
        }
        self.assertEqual(listed["items"][0]["usage"], expected_usage)
        self.assertEqual(detail_status, 200)
        self.assertEqual(detail["state"], "finished")
        self.assertEqual(detail["request_id"], request_id)
        self.assertEqual(detail["attempts"][0]["provider"], "alpha")
        self.assertEqual(detail["attempts"][0]["usage"], expected_usage)
        self.assertEqual(detail["attempts"][0]["key_masked"], "raw-al**-key")
        self.assertEqual(series_status, 200)
        self.assertEqual(series["source"], "memory")
        self.assertEqual(series["buckets"][0]["requests"], 1)
        self.assertEqual(series["buckets"][0]["usage"]["total_tokens"], 10)
        self.assertEqual(series["buckets"][0]["by_provider"]["alpha"]["usage"]["output_tokens"], 6)
        self.assertEqual(series["buckets"][0]["duration_ms_count"], 1)
        self.assertEqual(series["buckets"][0]["by_provider"]["alpha"]["success"], 1)
        self.assertNotIn("raw-alpha-key", json.dumps([listed, detail, series]))

    def test_admin_requests_can_use_sqlite_history(self):
        db_path = self.temp_overlay_path() + ".sqlite3"
        cfg = {
            "server": {"admin_key": "admin-secret"},
            "models": {"disable_client_model_map": True},
            "observability": {
                "recent_requests_limit": 10,
                "history": {"enabled": True, "path": db_path, "retention_days": 30, "sync_mode": True},
            },
            "providers": {"alpha": {"pricing": {"input_per_million": 1.0, "output_per_million": 2.0}}},
            "routing": {"connect_timeout_s": 1, "read_timeout_s": 1, "max_attempts": 1},
        }
        headers = {"X-Admin-Key": "admin-secret"}
        obs = ProxyObservability(cfg)

        with patch.object(sse2json, "CONFIG", cfg), patch.object(sse2json, "OBSERVABILITY", obs), patch.object(
            sse2json, "ROUTER", FakeRouter()
        ), patch.object(sse2json, "UPSTREAM_CLIENT", FakeClient()), patch.object(sse2json, "DISABLE_MAP", True):
            status, _body = self.post_json(
                "/v1/chat/completions",
                {"model": "client-model", "messages": [{"role": "user", "content": "hello"}]},
            )
            list_status, listed = self.get_json("/-/admin/requests?provider=alpha&status=success", headers=headers)
            request_id = listed["items"][0]["request_id"]
            detail_status, detail = self.get_json(f"/-/admin/requests/{request_id}", headers=headers)
            series_status, series = self.get_json("/-/admin/metrics/timeseries?bucket_s=60&buckets=1", headers=headers)

        self.assertEqual(status, 200)
        self.assertEqual(list_status, 200)
        self.assertEqual(listed["source"], "sqlite")
        self.assertEqual(listed["total"], 1)
        self.assertEqual(detail_status, 200)
        self.assertEqual(detail["state"], "finished")
        self.assertEqual(detail["attempts"][0]["key_masked"], "raw-al**-key")
        self.assertEqual(series_status, 200)
        self.assertEqual(series["source"], "sqlite")
        self.assertEqual(series["buckets"][0]["requests"], 1)
        self.assertEqual(listed["items"][0]["usage"]["total_tokens"], 10)
        self.assertEqual(detail["usage"]["input_tokens"], 4)
        self.assertEqual(series["buckets"][0]["usage"]["output_tokens"], 6)
        self.assertNotIn("raw-alpha-key", json.dumps([listed, detail, series]))

    def test_admin_can_clear_request_history_and_diagnostics(self):
        db_path = self.temp_overlay_path() + ".sqlite3"
        diagnostics_path = self.temp_overlay_path() + ".jsonl"
        cfg = {
            "server": {"admin_key": "admin-secret"},
            "models": {"disable_client_model_map": True},
            "observability": {
                "recent_requests_limit": 10,
                "history": {"enabled": True, "path": db_path, "retention_days": 30, "sync_mode": True},
                "diagnostics": {"enabled": True, "path": diagnostics_path},
            },
            "providers": {"alpha": {"pricing": {"input_per_million": 1.0, "output_per_million": 2.0}}},
            "routing": {"connect_timeout_s": 1, "read_timeout_s": 1, "max_attempts": 1},
        }
        headers = {"Content-Type": "application/json", "X-Admin-Key": "admin-secret"}
        obs = ProxyObservability(cfg)
        with open(diagnostics_path, "w", encoding="utf-8") as f:
            f.write('{"request_id":"old"}\n')

        with patch.object(sse2json, "CONFIG", cfg), patch.object(sse2json, "OBSERVABILITY", obs), patch.object(
            sse2json, "ROUTER", FakeRouter()
        ), patch.object(sse2json, "UPSTREAM_CLIENT", FakeClient()), patch.object(sse2json, "DISABLE_MAP", True):
            status, _body = self.post_json(
                "/v1/chat/completions",
                {"model": "client-model", "messages": [{"role": "user", "content": "hello"}]},
            )
            before_status, before = self.get_json("/-/admin/requests", headers={"X-Admin-Key": "admin-secret"})
            bad_status, bad_body = self.post_json(
                "/-/admin/requests/clear",
                {"confirm": "wrong"},
                headers=headers,
            )
            clear_status, cleared = self.post_json(
                "/-/admin/requests/clear",
                {"confirm": "clear_request_history", "include_diagnostics": True},
                headers=headers,
            )
            after_status, after = self.get_json("/-/admin/requests", headers={"X-Admin-Key": "admin-secret"})
            metrics_status, metrics = self.get_json("/-/admin/metrics", headers={"X-Admin-Key": "admin-secret"})

        self.assertEqual(status, 200)
        self.assertEqual(before_status, 200)
        self.assertEqual(before["total"], 1)
        self.assertEqual(bad_status, 400)
        self.assertIn("clear_request_history", bad_body["error"]["message"])
        self.assertEqual(clear_status, 200)
        self.assertEqual(cleared["action"], "request_history_cleared")
        self.assertEqual(cleared["history"]["requests_deleted"], 1)
        self.assertTrue(cleared["diagnostics"]["cleared"])
        self.assertEqual(after_status, 200)
        self.assertEqual(after["total"], 0)
        self.assertEqual(metrics_status, 200)
        self.assertEqual(metrics["counters"]["requests_total"], 0)
        with open(diagnostics_path, "r", encoding="utf-8") as f:
            self.assertEqual(f.read(), "")

    def test_admin_can_delete_selected_request_records(self):
        db_path = self.temp_overlay_path() + ".sqlite3"
        cfg = {
            "server": {"admin_key": "admin-secret"},
            "models": {"disable_client_model_map": True},
            "observability": {
                "recent_requests_limit": 10,
                "history": {"enabled": True, "path": db_path, "retention_days": 30, "sync_mode": True},
            },
            "providers": {},
        }
        headers = {"Content-Type": "application/json", "X-Admin-Key": "admin-secret"}
        obs = ProxyObservability(cfg)
        for rid in ("req-keep", "req-delete"):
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
                Attempt(
                    request_id=rid,
                    attempt_no=1,
                    provider="alpha",
                    key_index=0,
                    key="raw-alpha-key",
                    url="https://alpha.example/v1/chat/completions",
                    headers={"Authorization": "Bearer raw-alpha-key"},
                    provider_model="alpha-model",
                    upstream_format="chat_completions",
                ),
                outcome="success",
            )
            obs.record_request_end(rid, status_code=200)

        with patch.object(sse2json, "CONFIG", cfg), patch.object(sse2json, "OBSERVABILITY", obs):
            bad_status, bad_body = self.post_json(
                "/-/admin/requests/delete",
                {"confirm": "wrong", "request_ids": ["req-delete"]},
                headers=headers,
            )
            delete_status, deleted = self.post_json(
                "/-/admin/requests/delete",
                {"confirm": "delete_request_records", "request_ids": ["req-delete", "missing"]},
                headers=headers,
            )
            list_status, listed = self.get_json("/-/admin/requests", headers={"X-Admin-Key": "admin-secret"})
            missing_status, _missing = self.get_json("/-/admin/requests/req-delete", headers={"X-Admin-Key": "admin-secret"})

        self.assertEqual(bad_status, 400)
        self.assertIn("delete_request_records", bad_body["error"]["message"])
        self.assertEqual(delete_status, 200)
        self.assertEqual(deleted["action"], "request_records_deleted")
        self.assertEqual(deleted["history"]["requests_deleted"], 1)
        self.assertEqual(deleted["memory"]["recent_requests_deleted"], 1)
        self.assertEqual(list_status, 200)
        self.assertEqual(listed["total"], 1)
        self.assertEqual(listed["items"][0]["request_id"], "req-keep")
        self.assertEqual(missing_status, 404)

    def test_admin_can_delete_matching_request_records(self):
        db_path = self.temp_overlay_path() + ".sqlite3"
        cfg = {
            "server": {"admin_key": "admin-secret"},
            "models": {"disable_client_model_map": True},
            "observability": {
                "recent_requests_limit": 10,
                "history": {"enabled": True, "path": db_path, "retention_days": 30, "sync_mode": True},
            },
            "providers": {},
        }
        headers = {"Content-Type": "application/json", "X-Admin-Key": "admin-secret"}
        obs = ProxyObservability(cfg)
        for rid, provider, status_code in (
            ("req-keep", "alpha", 200),
            ("req-delete", "beta", 502),
            ("req-beta-ok", "beta", 200),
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
                Attempt(
                    request_id=rid,
                    attempt_no=1,
                    provider=provider,
                    key_index=0,
                    key="raw-alpha-key",
                    url="https://alpha.example/v1/chat/completions",
                    headers={"Authorization": "Bearer raw-alpha-key"},
                    provider_model="alpha-model",
                    upstream_format="chat_completions",
                ),
                outcome="success" if status_code < 400 else "failed",
                error_type="" if status_code < 400 else "server_error",
                http_status=None if status_code < 400 else 502,
            )
            obs.record_request_end(rid, status_code=status_code)

        before_total = obs.snapshot()["counters"]["requests_total"]
        with patch.object(sse2json, "CONFIG", cfg), patch.object(sse2json, "OBSERVABILITY", obs):
            bad_status, bad_body = self.post_json(
                "/-/admin/requests/delete-matching",
                {"confirm": "delete_matching_request_records", "filters": {}},
                headers=headers,
            )
            delete_status, deleted = self.post_json(
                "/-/admin/requests/delete-matching",
                {"confirm": "delete_matching_request_records", "filters": {"provider": "beta", "status": "failed"}},
                headers=headers,
            )
            list_status, listed = self.get_json("/-/admin/requests", headers={"X-Admin-Key": "admin-secret"})
            metrics_status, metrics = self.get_json("/-/admin/metrics", headers={"X-Admin-Key": "admin-secret"})

        self.assertEqual(bad_status, 400)
        self.assertIn("at least one filter", bad_body["error"]["message"])
        self.assertEqual(delete_status, 200)
        self.assertEqual(deleted["action"], "request_matching_records_deleted")
        self.assertEqual(deleted["history"]["requests_deleted"], 1)
        self.assertEqual(deleted["memory"]["recent_requests_deleted"], 1)
        self.assertEqual(list_status, 200)
        self.assertEqual(listed["total"], 2)
        self.assertCountEqual([item["request_id"] for item in listed["items"]], ["req-beta-ok", "req-keep"])
        self.assertEqual(metrics_status, 200)
        self.assertEqual(metrics["counters"]["requests_total"], before_total)

    def test_admin_request_detail_returns_404_for_missing_request(self):
        cfg = {"server": {"admin_key": "admin-secret"}, "providers": {}, "models": {}}

        with patch.object(sse2json, "CONFIG", cfg):
            status, body = self.get_json("/-/admin/requests/missing", headers={"X-Admin-Key": "admin-secret"})

        self.assertEqual(status, 404)
        self.assertIn("unknown request", body["error"]["message"])

    def test_admin_config_view_and_mutations_update_runtime_config(self):
        audit_path = self.temp_overlay_path()
        cfg = {
            "server": {"admin_key": "admin-secret", "max_workers": 5},
            "routing": {"default_provider_pool": ["alpha"]},
            "models": {"disable_client_model_map": True, "provider_model_capabilities": {}},
            "observability": {"audit": {"path": audit_path, "max_records": 200}},
            "providers": {
                "alpha": {
                    "base_url": "https://alpha.example",
                    "keys": ["raw-alpha-key"],
                    "enabled": True,
                }
            },
        }
        manager = config_manager.RuntimeConfigManager(cfg, overlay_path=self.temp_overlay_path())
        headers = {"Content-Type": "application/json", "X-Admin-Key": "admin-secret"}

        with self.runtime_config(manager):
            view_status, view = self.get_json("/-/admin/config", headers={"X-Admin-Key": "admin-secret"})
            add_status, add_body = self.post_json(
                "/-/admin/providers",
                {
                    "name": "beta",
                    "base_url": "https://beta.example/codex",
                    "keys": ["beta-secret-key"],
                },
                headers=headers,
            )
            patch_status, patch_body = self.patch_json(
                "/-/admin/providers/beta",
                {"enabled": False, "proxy": "http://127.0.0.1:8002"},
                headers=headers,
            )
            global_proxy_status, global_proxy_body = self.patch_json(
                "/-/admin/proxy",
                {"proxy": "http://127.0.0.1:7000"},
                headers=headers,
            )
            key_status, key_body = self.post_json(
                "/-/admin/providers/beta/keys",
                {"key": "beta-second-secret", "proxy": "http://127.0.0.1:9000"},
                headers=headers,
            )
            key_patch_status, key_patch_body = self.patch_json(
                "/-/admin/providers/beta/keys/0",
                {"proxy": "http://127.0.0.1:8500"},
                headers=headers,
            )
            key_delete_bad_status, key_delete_bad_body = self.post_json(
                "/-/admin/providers/beta/keys/0/delete",
                {"confirm": "wrong"},
                headers=headers,
            )
            key_delete_status, key_delete_body = self.post_json(
                "/-/admin/providers/beta/keys/0/delete",
                {"confirm": "delete_key"},
                headers=headers,
            )
            fmt_status, fmt_body = self.patch_json(
                "/-/admin/providers/beta/formats/anthropic_messages",
                {"enabled": True, "path": "v1/messages"},
                headers=headers,
            )
            routing_status, routing_body = self.patch_json(
                "/-/admin/routing",
                {
                    "max_attempts": 3,
                    "provider_select": "random",
                    "format_preference": "native_first",
                    "semantic_conversion": "strict",
                    "anthropic_default_max_tokens": 8192,
                    "connect_timeout_s": 4,
                },
                headers=headers,
            )
            retry_status, retry_body = self.patch_json(
                "/-/admin/retry",
                {
                    "retryable_status": "429,500,502",
                    "respect_retry_after": False,
                    "same_key_retries": 1,
                    "key_failure_ladder_s": [10, 60, 3600],
                    "cooldown_s": {"rate_limit": 12, "quota_or_balance": 7200},
                },
                headers=headers,
            )
            failure_policy_status, failure_policy_body = self.patch_json(
                "/-/admin/retry/failure-policies",
                {
                    "error_type": "server_error",
                    "cooldown_scope": "provider",
                    "cooldown_s": 99,
                    "provider_cooldown_s": 25,
                    "disables_key": True,
                },
                headers=headers,
            )
            route_status, route_body = self.patch_json(
                "/-/admin/models/routes",
                {
                    "model": "deepseek-v4-flash",
                    "providers": "alpha:1, beta:2",
                    "provider_select": "weighted_rr",
                    "format_preference": "priority_first",
                },
                headers=headers,
            )
            route_delete_status, route_delete_body = self.post_json(
                "/-/admin/models/routes/delete",
                {"model": "deepseek-v4-flash"},
                headers=headers,
            )
            provider_delete_status, provider_delete_body = self.post_json(
                "/-/admin/providers/beta/delete",
                {"confirm": "delete_provider"},
                headers=headers,
            )
            audit_status, audit_body = self.get_json("/-/admin/audit?limit=20", headers={"X-Admin-Key": "admin-secret"})

        self.assertEqual(view_status, 200)
        self.assertEqual(view["server"]["admin_key"], "***")
        self.assertIn("retry", view)
        self.assertNotIn("raw-alpha-key", json.dumps(view))
        self.assertEqual(add_status, 200)
        self.assertEqual(add_body["action"], "provider_added")
        self.assertEqual(patch_status, 200)
        self.assertEqual(patch_body["action"], "provider_updated")
        self.assertEqual(global_proxy_status, 200)
        self.assertEqual(global_proxy_body["action"], "global_proxy_updated")
        self.assertEqual(key_status, 200)
        self.assertEqual(key_body["action"], "key_added")
        self.assertEqual(key_patch_status, 200)
        self.assertEqual(key_patch_body["action"], "key_updated")
        self.assertEqual(key_delete_bad_status, 400)
        self.assertIn("delete_key", key_delete_bad_body["error"]["message"])
        self.assertEqual(key_delete_status, 200)
        self.assertEqual(key_delete_body["action"], "key_deleted")
        self.assertEqual(len(key_delete_body["config"]["providers"]["beta"]["keys"]), 1)
        self.assertEqual(key_delete_body["config"]["providers"]["beta"]["keys"][0]["index"], 0)
        self.assertEqual(fmt_status, 200)
        self.assertEqual(fmt_body["action"], "format_updated")
        self.assertEqual(routing_status, 200)
        self.assertEqual(routing_body["action"], "routing_updated")
        self.assertEqual(routing_body["config"]["routing"]["format_preference"], "native_first")
        self.assertEqual(routing_body["config"]["routing"]["semantic_conversion"], "strict")
        self.assertEqual(routing_body["config"]["routing"]["anthropic_default_max_tokens"], 8192)
        self.assertEqual(retry_status, 200)
        self.assertEqual(retry_body["action"], "retry_updated")
        self.assertEqual(failure_policy_status, 200)
        self.assertEqual(failure_policy_body["action"], "failure_policy_updated")
        self.assertEqual(
            failure_policy_body["config"]["retry"]["failure_policies"]["server_error"],
            {
                "cooldown_scope": "provider",
                "cooldown_s": 0,
                "provider_cooldown_s": 25,
                "disables_key": False,
            },
        )
        self.assertEqual(route_status, 200)
        self.assertEqual(route_body["action"], "model_route_updated")
        self.assertEqual(
            route_body["config"]["models"]["routes"]["deepseek-v4-flash"]["providers"],
            [{"name": "alpha", "weight": 1}, {"name": "beta", "weight": 2}],
        )
        self.assertEqual(
            route_body["config"]["models"]["routes"]["deepseek-v4-flash"]["format_preference"],
            "priority_first",
        )
        self.assertEqual(route_delete_status, 200)
        self.assertEqual(route_delete_body["action"], "model_route_deleted")
        self.assertNotIn("deepseek-v4-flash", route_delete_body["config"]["models"]["routes"])
        self.assertEqual(provider_delete_status, 200)
        self.assertEqual(provider_delete_body["action"], "provider_deleted")
        self.assertNotIn("beta", provider_delete_body["config"]["providers"])
        self.assertNotIn("beta", manager.config["providers"])
        self.assertEqual(manager.config["proxy"]["https"], "http://127.0.0.1:7000")
        self.assertEqual(manager.config["routing"]["max_attempts"], 3)
        self.assertEqual(manager.config["retry"]["retryable_status"], [429, 500, 502])
        self.assertFalse(manager.config["retry"]["respect_retry_after"])
        self.assertEqual(manager.config["retry"]["same_key_retries"], 1)
        self.assertEqual(manager.config["retry"]["key_failure_ladder_s"], [10, 60, 3600])
        self.assertEqual(manager.config["retry"]["cooldown_s"]["rate_limit"], 12)
        self.assertEqual(manager.config["retry"]["cooldown_s"]["quota_or_balance"], 7200)
        self.assertEqual(manager.config["retry"]["failure_policies"]["server_error"]["cooldown_scope"], "provider")
        self.assertNotIn(
            "beta-secret-key",
            json.dumps(
                [
                    add_body,
                    patch_body,
                    global_proxy_body,
                    key_body,
                    key_patch_body,
                    key_delete_bad_body,
                    key_delete_body,
                    fmt_body,
                    routing_body,
                    retry_body,
                    failure_policy_body,
                    route_body,
                    route_delete_body,
                    provider_delete_body,
                ]
            ),
        )
        self.assertEqual(audit_status, 200)
        audit_actions = [item["action"] for item in audit_body["items"]]
        self.assertIn("provider_added", audit_actions)
        self.assertIn("provider_updated", audit_actions)
        self.assertIn("global_proxy_updated", audit_actions)
        self.assertIn("key_added", audit_actions)
        self.assertIn("key_updated", audit_actions)
        self.assertIn("key_deleted", audit_actions)
        self.assertIn("format_updated", audit_actions)
        self.assertIn("routing_updated", audit_actions)
        self.assertIn("retry_updated", audit_actions)
        self.assertIn("failure_policy_updated", audit_actions)
        self.assertIn("model_route_updated", audit_actions)
        self.assertIn("model_route_deleted", audit_actions)
        self.assertIn("provider_deleted", audit_actions)
        self.assertNotIn("beta-secret-key", json.dumps(audit_body))
        self.assertNotIn("beta-second-secret", json.dumps(audit_body))

    def test_admin_provider_format_patch_does_not_force_model_discovery(self):
        cfg = {
            "server": {"admin_key": "admin-secret"},
            "models": {"models_source": "union", "provider_model_capabilities": {}},
            "providers": {
                "beta": {
                    "base_url": "https://beta.example",
                    "keys": ["beta-secret-key"],
                    "formats": {
                        "chat_completions": {"enabled": True, "path": "/v1/chat/completions"},
                    },
                }
            },
        }
        manager = config_manager.RuntimeConfigManager(cfg, overlay_path=self.temp_overlay_path())
        headers = {"Content-Type": "application/json", "X-Admin-Key": "admin-secret"}
        refresh_calls = []

        def fake_refresh(provider=None, *, force=False):
            refresh_calls.append((provider, force))

        with self.runtime_config(manager), patch.object(sse2json, "_refresh_models_after_config_change", fake_refresh):
            status, body = self.patch_json(
                "/-/admin/providers/beta/formats/chat_completions",
                {"path": "v1/chat"},
                headers=headers,
            )

        self.assertEqual(status, 200)
        self.assertEqual(body["action"], "format_updated")
        self.assertEqual(refresh_calls, [("beta", False)])
        self.assertEqual(manager.config["providers"]["beta"]["formats"]["chat_completions"]["path"], "/v1/chat")

    def test_admin_provider_non_discovery_patch_does_not_force_model_discovery(self):
        cfg = {
            "server": {"admin_key": "admin-secret"},
            "models": {"models_source": "union", "provider_model_capabilities": {}},
            "providers": {
                "beta": {
                    "base_url": "https://beta.example",
                    "keys": ["beta-secret-key"],
                    "skip_idle_probe": False,
                }
            },
        }
        manager = config_manager.RuntimeConfigManager(cfg, overlay_path=self.temp_overlay_path())
        headers = {"Content-Type": "application/json", "X-Admin-Key": "admin-secret"}
        refresh_calls = []

        def fake_refresh(provider=None, *, force=False):
            refresh_calls.append((provider, force))

        with self.runtime_config(manager), patch.object(sse2json, "_refresh_models_after_config_change", fake_refresh):
            status, body = self.patch_json(
                "/-/admin/providers/beta",
                {"skip_idle_probe": True, "static_models": ["manual-model"]},
                headers=headers,
            )

        self.assertEqual(status, 200)
        self.assertEqual(body["action"], "provider_updated")
        self.assertEqual(refresh_calls, [("beta", False)])

    def test_admin_key_model_map_patch_does_not_force_discovery_but_proxy_does(self):
        cfg = {
            "server": {"admin_key": "admin-secret"},
            "models": {"models_source": "union", "provider_model_capabilities": {}},
            "providers": {
                "beta": {
                    "base_url": "https://beta.example",
                    "keys": ["beta-secret-key"],
                }
            },
        }
        manager = config_manager.RuntimeConfigManager(cfg, overlay_path=self.temp_overlay_path())
        headers = {"Content-Type": "application/json", "X-Admin-Key": "admin-secret"}
        refresh_calls = []

        def fake_refresh(provider=None, *, force=False):
            refresh_calls.append((provider, force))

        with self.runtime_config(manager), patch.object(sse2json, "_refresh_models_after_config_change", fake_refresh):
            models_status, _ = self.patch_json(
                "/-/admin/providers/beta/keys/0",
                {"models": {"client-model": "raw-model"}},
                headers=headers,
            )
            proxy_status, _ = self.patch_json(
                "/-/admin/providers/beta/keys/0",
                {"proxy": "http://127.0.0.1:9000", "models": {"client-model": "raw-model"}},
                headers=headers,
            )

        self.assertEqual(models_status, 200)
        self.assertEqual(proxy_status, 200)
        self.assertEqual(refresh_calls, [("beta", False), ("beta", True)])

    def test_admin_delete_key_accepts_sparse_display_index(self):
        cfg = {
            "server": {"admin_key": "admin-secret"},
            "routing": {"default_provider_pool": ["modelscope"]},
            "models": {"disable_client_model_map": True},
            "providers": {
                "modelscope": {
                    "base_url": "https://modelscope.example",
                    "keys": [
                        {"index": 0, "key": "ms-first-secret"},
                        {"index": 2, "key": "ms-third-secret"},
                    ],
                    "enabled": True,
                }
            },
        }
        manager = config_manager.RuntimeConfigManager(cfg, overlay_path=self.temp_overlay_path())
        headers = {"Content-Type": "application/json", "X-Admin-Key": "admin-secret"}

        with self.runtime_config(manager):
            status, body = self.post_json(
                "/-/admin/providers/modelscope/keys/2/delete",
                {"confirm": "delete_key"},
                headers=headers,
            )

        self.assertEqual(status, 200)
        self.assertEqual(body["action"], "key_deleted")
        self.assertEqual(len(body["config"]["providers"]["modelscope"]["keys"]), 1)
        self.assertEqual(body["config"]["providers"]["modelscope"]["keys"][0]["masked"], "ms-fir**et")

    def test_add_provider_clears_model_cache_and_refreshes_union_capabilities(self):
        cfg = {
            "server": {"admin_key": "admin-secret"},
            "routing": {"default_provider_pool": ["alpha"], "max_attempts": 4},
            "models": {
                "disable_client_model_map": True,
                "models_source": "union",
                "provider_model_capabilities": {},
            },
            "providers": {
                "alpha": {
                    "base_url": "https://alpha.example",
                    "models_path": "/v1/models",
                    "keys": ["raw-alpha-key"],
                    "enabled": True,
                }
            },
        }
        manager = config_manager.RuntimeConfigManager(cfg, overlay_path=self.temp_overlay_path())
        headers = {"Content-Type": "application/json", "X-Admin-Key": "admin-secret"}

        with self.runtime_config(manager), patch.object(sse2json, "OpenAIUpstreamClient", lambda _cfg: FakeClient()):
            sse2json._apply_runtime_config(manager.config)
            sse2json.fetch_provider_models("alpha")
            before_status, before = self.get_json("/v1/models")
            add_status, add_body = self.post_json(
                "/-/admin/providers",
                {
                    "name": "beta",
                    "base_url": "https://beta.example/v1",
                    "models_path": "/v1/models",
                    "keys": ["beta-secret-key"],
                    "priority": 25,
                    "formats": {
                        "chat_completions": {"enabled": True, "path": "/v1/chat/completions"},
                        "responses": {"enabled": False, "path": "/v1/responses"},
                        "anthropic_messages": {"enabled": False, "path": "/v1/messages"},
                    },
                },
                headers=headers,
            )
            after_status, after = self.get_json("/v1/models")
            for _ in range(20):
                if "beta-model" in [m["id"] for m in after["data"]]:
                    break
                time.sleep(0.05)
                after_status, after = self.get_json("/v1/models")

        self.assertEqual(before_status, 200)
        self.assertEqual([m["id"] for m in before["data"]], ["alpha-model"])
        self.assertEqual(add_status, 200)
        self.assertEqual(add_body["action"], "provider_added")
        self.assertEqual(add_body["config"]["providers"]["beta"]["priority"], 25)
        self.assertEqual(after_status, 200)
        self.assertIn("beta-model", [m["id"] for m in after["data"]])
        self.assertEqual(manager.config["models"]["provider_model_capabilities"]["beta"]["status"], "ok")
        self.assertNotIn("beta-secret-key", json.dumps([add_body, after, manager.config["models"]["provider_model_capabilities"]]))

    def test_add_provider_marks_capability_pending_until_background_refresh_completes(self):
        cfg = {
            "server": {"admin_key": "admin-secret"},
            "routing": {"default_provider_pool": ["alpha"], "max_attempts": 4},
            "models": {
                "disable_client_model_map": True,
                "models_source": "union",
                "provider_model_capabilities": {},
            },
            "providers": {
                "alpha": {
                    "base_url": "https://alpha.example",
                    "models_path": "/v1/models",
                    "keys": ["raw-alpha-key"],
                    "enabled": True,
                }
            },
        }
        manager = config_manager.RuntimeConfigManager(cfg, overlay_path=self.temp_overlay_path())

        # Gate the background fetch so we can observe the pending window.
        gate = threading.Event()

        def gated_fetch(config, router, client, *, format_provider=None, only_provider=None):
            gate.wait(timeout=5)
            return real_fetch(
                config, router, client, format_provider=format_provider, only_provider=only_provider,
            )

        real_fetch = sse2json.model_registry.fetch_upstream_models

        with self.runtime_config(manager), patch.object(sse2json, "OpenAIUpstreamClient", lambda _cfg: FakeClient()):
            sse2json._apply_runtime_config(manager.config)
            # Add a second provider so _refresh_models_after_config_change(force=True)
            # launches the background discovery thread for it.
            manager.add_provider(
                "beta",
                {
                    "base_url": "https://beta.example/v1",
                    "models_path": "/v1/models",
                    "keys": ["beta-secret-key"],
                    "priority": 25,
                    "formats": {
                        "chat_completions": {"enabled": True, "path": "/v1/chat/completions"},
                        "responses": {"enabled": False, "path": "/v1/responses"},
                        "anthropic_messages": {"enabled": False, "path": "/v1/messages"},
                    },
                },
            )
            sse2json._apply_runtime_config(manager.config)

            with patch.object(sse2json.model_registry, "fetch_upstream_models", side_effect=gated_fetch):
                sse2json._refresh_models_after_config_change("beta", force=True)

                # While the background thread is gated, beta must read as "pending".
                snapshot = sse2json._model_capabilities_snapshot()
                beta_cap = snapshot["providers"].get("beta", {})
                self.assertEqual(beta_cap.get("status"), "pending")

                # Release the gate so the background refresh can finish.
                gate.set()
                # Poll until the snapshot flips to a terminal status.
                for _ in range(60):
                    snapshot = sse2json._model_capabilities_snapshot()
                    beta_cap = snapshot["providers"].get("beta", {})
                    if beta_cap.get("status") in ("ok", "error"):
                        break
                    time.sleep(0.05)
                self.assertEqual(beta_cap.get("status"), "ok")

    def test_mark_provider_models_pending_preserves_existing_models(self):
        # A re-refresh must not wipe a previously discovered model list while pending.
        caps = {
            "alpha": {
                "status": "ok",
                "fetched_at": 100,
                "models": ["alpha-model"],
                "canonical_map": {"alpha-model": "alpha-model"},
                "formats": ["chat_completions"],
                "error": "old error",
            }
        }
        cfg = {
            "server": {"admin_key": "admin-secret"},
            "models": {"models_source": "union", "provider_model_capabilities": caps},
            "providers": {"alpha": {"base_url": "https://alpha.example", "keys": ["k"], "enabled": True}},
        }
        manager = config_manager.RuntimeConfigManager(cfg, overlay_path=self.temp_overlay_path())
        with self.runtime_config(manager):
            sse2json._mark_provider_models_pending("alpha")
            entry = sse2json.CONFIG["models"]["provider_model_capabilities"]["alpha"]
            self.assertEqual(entry["status"], "pending")
            # Existing data preserved so a failed refresh still shows last-known models.
            self.assertEqual(entry["models"], ["alpha-model"])
            self.assertEqual(entry["canonical_map"], {"alpha-model": "alpha-model"})
            self.assertEqual(entry["formats"], ["chat_completions"])
            # Stale error from the previous run is carried through.
            self.assertEqual(entry["error"], "old error")

    def test_apply_runtime_config_drops_key_capabilities_of_replaced_keys(self):
        # Replacing every key leaves no surviving fingerprint. The previous
        # snapshot must be dropped rather than kept just because the pruned
        # result is empty.
        orphan_fp = key_fingerprint("old-key")
        cfg = {
            "server": {"admin_key": "admin-secret"},
            "models": {
                "models_source": "union",
                "provider_model_capabilities": {},
                "provider_key_model_capabilities": {
                    "alpha": {
                        orphan_fp: {
                            "status": "ok",
                            "key_index": 0,
                            "fetched_at": 1,
                            "models": ["old-model"],
                            "canonical_map": {"old-model": "old-model"},
                        }
                    }
                },
            },
            "providers": {
                "alpha": {"base_url": "https://alpha.example", "keys": ["new-key"], "enabled": True}
            },
        }
        manager = config_manager.RuntimeConfigManager(cfg, overlay_path=self.temp_overlay_path())
        with self.runtime_config(manager):
            sse2json._apply_runtime_config(manager.config)
            key_caps = (sse2json.CONFIG.get("models") or {}).get("provider_key_model_capabilities") or {}

        self.assertNotIn("alpha", key_caps)

    def test_model_capabilities_hides_key_entries_of_removed_keys(self):
        # Key-level snapshots are keyed by fingerprint and survive key deletion
        # until the next discovery pass. Exposing an orphan makes the console
        # offer a key that no longer exists.
        live_fp = key_fingerprint("live-key")
        cfg = {
            "server": {"admin_key": "admin-secret"},
            "models": {
                "models_source": "union",
                "provider_model_capabilities": {
                    "alpha": {
                        "status": "ok",
                        "fetched_at": 100,
                        "models": ["alpha-model"],
                        "canonical_map": {"alpha-model": "alpha-model"},
                        "formats": ["chat_completions"],
                    }
                },
                "provider_key_model_capabilities": {
                    "alpha": {
                        key_fingerprint("deleted-key"): {
                            "status": "ok",
                            "key_index": 0,
                            "fetched_at": 100,
                            "models": ["alpha-model"],
                            "canonical_map": {"alpha-model": "alpha-model"},
                        },
                        live_fp: {
                            "status": "ok",
                            "key_index": 0,
                            "fetched_at": 100,
                            "models": ["alpha-model"],
                            "canonical_map": {"alpha-model": "alpha-model"},
                        },
                    }
                },
            },
            "providers": {
                "alpha": {"base_url": "https://alpha.example", "keys": ["live-key"], "enabled": True}
            },
        }
        manager = config_manager.RuntimeConfigManager(cfg, overlay_path=self.temp_overlay_path())
        with self.runtime_config(manager):
            snapshot = sse2json._model_capabilities_snapshot()

        keys = snapshot["providers"]["alpha"]["keys"]
        self.assertEqual([entry["key_id"] for entry in keys], [live_fp[:10]])

    def test_model_capabilities_reports_live_key_index(self):
        # The stored key_index goes stale the moment an earlier key is removed:
        # b/c were recorded at 1/2 and are live at 0/1 after deleting a.
        cfg = {
            "server": {"admin_key": "admin-secret"},
            "models": {
                "models_source": "union",
                "provider_model_capabilities": {
                    "alpha": {
                        "status": "ok",
                        "fetched_at": 100,
                        "models": ["b-model", "c-model"],
                        "canonical_map": {"b-model": "b-model", "c-model": "c-model"},
                        "formats": ["chat_completions"],
                    }
                },
                "provider_key_model_capabilities": {
                    "alpha": {
                        key_fingerprint("b-key"): {
                            "status": "ok",
                            "key_index": 1,
                            "fetched_at": 100,
                            "models": ["b-model"],
                            "canonical_map": {"b-model": "b-model"},
                        },
                        key_fingerprint("c-key"): {
                            "status": "ok",
                            "key_index": 2,
                            "fetched_at": 100,
                            "models": ["c-model"],
                            "canonical_map": {"c-model": "c-model"},
                        },
                    }
                },
            },
            "providers": {
                "alpha": {"base_url": "https://alpha.example", "keys": ["b-key", "c-key"], "enabled": True}
            },
        }
        manager = config_manager.RuntimeConfigManager(cfg, overlay_path=self.temp_overlay_path())
        with self.runtime_config(manager):
            snapshot = sse2json._model_capabilities_snapshot()

        indexes = {
            entry["key_id"]: entry["key_index"]
            for entry in snapshot["providers"]["alpha"]["keys"]
        }
        self.assertEqual(indexes[key_fingerprint("b-key")[:10]], 0)
        self.assertEqual(indexes[key_fingerprint("c-key")[:10]], 1)

    def test_delete_provider_requires_confirmation(self):
        cfg = {
            "server": {"admin_key": "admin-secret"},
            "routing": {"default_provider_pool": ["alpha", "beta"]},
            "models": {"disable_client_model_map": True, "provider_model_capabilities": {}},
            "providers": {
                "alpha": {"base_url": "https://alpha.example", "keys": ["raw-alpha-key"], "enabled": True},
                "beta": {"base_url": "https://beta.example", "keys": ["beta-secret-key"], "enabled": True},
            },
        }
        manager = config_manager.RuntimeConfigManager(cfg, overlay_path=self.temp_overlay_path())
        headers = {"Content-Type": "application/json", "X-Admin-Key": "admin-secret"}

        with self.runtime_config(manager):
            bad_status, bad_body = self.post_json(
                "/-/admin/providers/beta/delete",
                {"confirm": "wrong"},
                headers=headers,
            )
            ok_status, ok_body = self.post_json(
                "/-/admin/providers/beta/delete",
                {"confirm": "delete_provider"},
                headers=headers,
            )

        self.assertEqual(bad_status, 400)
        self.assertIn("confirm", bad_body["error"]["message"])
        self.assertEqual(ok_status, 200)
        self.assertEqual(ok_body["action"], "provider_deleted")
        self.assertNotIn("beta", manager.config["providers"])
        self.assertEqual(manager.config["routing"]["default_provider_pool"], ["alpha"])
        self.assertNotIn("beta-secret-key", json.dumps([bad_body, ok_body]))

    def test_admin_config_reload_rebuilds_runtime_objects(self):
        cfg = {
            "server": {"admin_key": "admin-secret"},
            "models": {"disable_client_model_map": True, "provider_model_capabilities": {}},
            "providers": {
                "alpha": {
                    "base_url": "https://alpha.example",
                    "keys": ["raw-alpha-key"],
                    "enabled": True,
                }
            },
        }
        manager = config_manager.RuntimeConfigManager(cfg, overlay_path=self.temp_overlay_path())
        headers = {"Content-Type": "application/json", "X-Admin-Key": "admin-secret"}

        with self.runtime_config(manager):
            status, body = self.post_json("/-/admin/config/reload", headers=headers)

        self.assertEqual(status, 200)
        self.assertEqual(body["action"], "config_reloaded")
        self.assertIn("config", body)
        self.assertNotIn("raw-alpha-key", json.dumps(body))

    def test_admin_config_overlay_export_validate_and_clear(self):
        overlay_path = self.temp_overlay_path()
        with open(overlay_path, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "providers": {"alpha": {"keys": ["overlay-alpha-secret"], "enabled": False}},
                    "routing": {"max_attempts": 2},
                },
                f,
            )
        cfg = {
            "server": {"admin_key": "admin-secret"},
            "routing": {"max_attempts": 6},
            "models": {"disable_client_model_map": True, "provider_model_capabilities": {}},
            "providers": {
                "alpha": {
                    "base_url": "https://alpha.example",
                    "keys": ["raw-alpha-key"],
                    "enabled": True,
                }
            },
        }
        manager = config_manager.RuntimeConfigManager(cfg, overlay_path=overlay_path)
        headers = {"Content-Type": "application/json", "X-Admin-Key": "admin-secret"}

        backup_path = ""
        with self.runtime_config(manager):
            overlay_status, overlay_body = self.get_json("/-/admin/config/overlay", headers={"X-Admin-Key": "admin-secret"})
            preview_status, preview_body = self.post_json("/-/admin/config/overlay/validate", headers=headers)
            custom_preview_status, custom_preview_body = self.post_json(
                "/-/admin/config/overlay/validate",
                {"overlay": {"routing": {"max_attempts": 4}}},
                headers=headers,
            )
            bad_clear_status, bad_clear_body = self.post_json(
                "/-/admin/config/overlay/clear",
                {"confirm": "wrong"},
                headers=headers,
            )
            clear_status, clear_body = self.post_json(
                "/-/admin/config/overlay/clear",
                {"confirm": "clear_runtime_overlay"},
                headers=headers,
            )
            backup_path = clear_body.get("backup_path") or ""

        if backup_path:
            self.addCleanup(lambda: os.path.exists(backup_path) and os.unlink(backup_path))

        self.assertEqual(overlay_status, 200)
        self.assertTrue(overlay_body["has_overlay"])
        self.assertNotIn("overlay-alpha-secret", json.dumps(overlay_body))
        self.assertEqual(preview_status, 200)
        self.assertEqual(preview_body["preview"]["config"]["routing"]["max_attempts"], 2)
        self.assertEqual(custom_preview_status, 200)
        self.assertEqual(custom_preview_body["preview"]["config"]["routing"]["max_attempts"], 4)
        self.assertEqual(manager.config["routing"]["max_attempts"], 6)
        self.assertEqual(bad_clear_status, 400)
        self.assertIn("confirm", bad_clear_body["error"]["message"])
        self.assertEqual(clear_status, 200)
        self.assertEqual(clear_body["action"], "config_overlay_cleared")
        self.assertFalse(clear_body["config"]["has_overlay"])
        self.assertTrue(backup_path and os.path.exists(backup_path))
        self.assertFalse(os.path.exists(overlay_path))
        self.assertNotIn("raw-alpha-key", json.dumps([overlay_body, preview_body, custom_preview_body, clear_body]))

    def test_admin_config_mutation_reports_validation_errors(self):
        cfg = {"server": {"admin_key": "admin-secret"}, "providers": {}, "models": {}}
        manager = config_manager.RuntimeConfigManager(cfg, overlay_path=self.temp_overlay_path())
        headers = {"Content-Type": "application/json", "X-Admin-Key": "admin-secret"}

        with patch.object(sse2json, "CONFIG", manager.config), patch.object(sse2json, "CONFIG_MANAGER", manager):
            status, body = self.post_json(
                "/-/admin/providers",
                {"name": "bad/name", "base_url": "https://bad.example", "keys": ["k"]},
                headers=headers,
            )

        self.assertEqual(status, 400)
        self.assertIn("invalid provider name", body["error"]["message"])

    def test_dashboard_assets_are_served_without_exposing_admin_data(self):
        cfg = {"server": {"admin_key": "admin-secret"}, "providers": {}, "models": {}}

        with patch.object(sse2json, "CONFIG", cfg):
            root_status, root_headers, root_body = self.get_raw("/")
            html_status, html_headers, html_body = self.get_raw("/-/dashboard")
            css_status, css_headers, css_body = self.get_raw("/-/dashboard/styles.css")
            js_status, js_headers, js_body = self.get_raw("/-/dashboard/app.js")
            admin_status, admin_body = self.get_json("/-/admin/status")

        self.assertEqual(root_status, 200)
        self.assertIn("text/html", root_headers.get("Content-Type", ""))
        self.assertIn(b"loginGate", root_body)
        self.assertEqual(html_status, 200)
        self.assertIn("text/html", html_headers.get("Content-Type", ""))
        self.assertIn(b"Proxy Console", html_body)
        self.assertIn(b'class="is-auth-checking"', html_body)
        self.assertIn(b'id="authChecking"', html_body)
        self.assertIn(b"loginGate", html_body)
        self.assertIn(b'<section id="loginGate" class="login-gate" hidden>', html_body)
        self.assertIn(b'id="sectionNav"', html_body)
        self.assertIn(b'id="sidebarRailToggle"', html_body)
        self.assertIn(b'id="mobileNavActions"', html_body)
        self.assertNotIn(b"adminKeyInput", html_body)
        self.assertNotIn(b"saveKeyButton", html_body)
        self.assertIn(b"modelCapabilities", html_body)
        self.assertNotIn(b"refreshModelsButton", html_body)
        self.assertIn(b"overlaySafety", html_body)
        self.assertIn(b"clearOverlayButton", html_body)
        self.assertNotIn(b"admin-secret", html_body)
        self.assertEqual(css_status, 200)
        self.assertIn("text/css", css_headers.get("Content-Type", ""))
        self.assertIn(b":root", css_body)
        self.assertIn(b".mobile-settings-section .nav", css_body)
        self.assertEqual(js_status, 200)
        self.assertIn("javascript", js_headers.get("Content-Type", ""))
        self.assertIn(b"fetch", js_body)
        self.assertIn(b"openConsoleWithKey", js_body)
        self.assertIn(b"await validateAdminKey(key)", js_body)
        self.assertIn(b"async function init()", js_body)
        self.assertIn(b"setSidebarRailExpanded", js_body)
        self.assertIn(b'restoreNode("sectionNav")', js_body)
        self.assertIn(b"openProviderEditors", js_body)
        self.assertIn(b"proxyConsoleView", js_body)
        self.assertIn(b"Routing path", js_body)
        self.assertIn(b"Diagnostic events", js_body)
        self.assertIn(b"Routing exceptions", js_body)
        self.assertNotIn(b"Models by key", js_body)
        self.assertIn(b"Canonical aliases", js_body)
        self.assertIn(b"parseKeyModelsText", js_body)
        self.assertIn(b"parseModelVariants", js_body)
        self.assertIn(b"OptimisticConfigStore", js_body)
        self.assertIn(b"beginOptimisticConfigMutation", js_body)
        self.assertNotIn(b"adminKeyInput", js_body)
        self.assertNotIn(b"saveKeyButton", js_body)
        self.assertIn(b"key_masked || attempt.key_id", js_body)
        self.assertIn(b"renderModelCapabilities", js_body)
        self.assertNotIn(b"latency-bar", js_body)
        self.assertNotIn(b"latency-area", js_body)
        self.assertNotIn(b"volume-bar", js_body)
        self.assertEqual(admin_status, 403)
        self.assertEqual(admin_body["error"]["message"], "admin auth required")

    def test_dashboard_blocks_unknown_assets_and_path_traversal(self):
        cfg = {"server": {"admin_key": "admin-secret"}, "providers": {}, "models": {}}

        with patch.object(sse2json, "CONFIG", cfg):
            missing_status, missing_body = self.get_json("/-/dashboard/missing.js")
            traversal_status, traversal_body = self.get_json("/-/dashboard/../config.json")

        self.assertEqual(missing_status, 404)
        self.assertIn("unknown dashboard asset", missing_body["error"]["message"])
        self.assertEqual(traversal_status, 404)
        self.assertIn("unknown dashboard asset", traversal_body["error"]["message"])

    def _probe_cfg(self, *, fmt="chat_completions"):
        return {
            "server": {"admin_key": "admin-secret"},
            "routing": {},
            "models": {
                "provider_model_capabilities": {
                    "alpha": {
                        "status": "ok",
                        "models": ["alpha-model", "chosen-model"],
                        "canonical_map": {"alpha-model": "alpha-model", "chosen-model": "provider-chosen-model"},
                        "formats": [fmt],
                    }
                },
            },
            "providers": {
                "alpha": {
                    "base_url": "https://alpha.example",
                    "keys": ["raw-alpha-key"],
                    "enabled": True,
                    "formats": {
                        "chat_completions": {"enabled": fmt == "chat_completions", "path": "/v1/chat/completions"},
                        "responses": {"enabled": fmt == "responses", "path": "/v1/responses"},
                        "anthropic_messages": {"enabled": fmt == "anthropic_messages", "path": "/v1/messages"},
                    },
                }
            },
        }

    def test_key_probe_success(self):
        cfg = self._probe_cfg()
        router = sse2json.UpstreamRouter(cfg)
        captured = {}

        class OkClient:
            def request_json_with_timing(self, url, headers, payload, *, proxy_url=None, remaining_timeout_s=None):
                captured["url"] = url
                captured["payload"] = payload
                return {"id": "x", "choices": [{"message": {"content": "ok"}}]}, 42

        with patch.object(sse2json, "CONFIG", cfg), patch.object(sse2json, "ROUTER", router), patch.object(sse2json, "UPSTREAM_CLIENT", OkClient()):
            status, body = self.post_json(
                "/-/admin/providers/alpha/keys/0/test",
                {"model": "chosen-model"},
                headers={"Content-Type": "application/json", "X-Admin-Key": "admin-secret"},
            )

        self.assertEqual(status, 200)
        self.assertEqual(body["action"], "key_probed")
        self.assertTrue(body["result"]["ok"])
        self.assertEqual(body["result"]["format"], "chat_completions")
        self.assertEqual(body["result"]["latency_ms"], 42)
        self.assertTrue(captured["url"].endswith("/v1/chat/completions"))
        self.assertEqual(captured["payload"]["model"], "provider-chosen-model")
        self.assertEqual(body["result"]["model"], "chosen-model")
        self.assertEqual(body["result"]["requested_model"], "chosen-model")
        self.assertEqual(body["result"]["upstream_model"], "provider-chosen-model")

    def test_key_probe_sends_key_level_model_mapping(self):
        cfg = self._probe_cfg()
        cfg["providers"]["alpha"]["keys"] = ["raw-alpha-key", "raw-alpha-key-two"]
        cfg["models"]["provider_key_model_capabilities"] = {
            "alpha": {
                key_fingerprint("raw-alpha-key"): {
                    "status": "ok",
                    "key_index": 0,
                    "models": ["provider-chosen-model"],
                    "canonical_map": {"chosen-model": "provider-chosen-model"},
                },
                key_fingerprint("raw-alpha-key-two"): {
                    "status": "ok",
                    "key_index": 1,
                    "models": ["secondary-chosen-model"],
                    "canonical_map": {"chosen-model": "secondary-chosen-model"},
                },
            }
        }
        router = sse2json.UpstreamRouter(cfg)
        captured = {}

        class OkClient:
            def request_json_with_timing(self, url, headers, payload, *, proxy_url=None, remaining_timeout_s=None):
                captured["payload"] = payload
                return {"id": "x", "choices": [{"message": {"content": "ok"}}]}, 7

        with patch.object(sse2json, "CONFIG", cfg), patch.object(sse2json, "ROUTER", router), patch.object(
            sse2json, "UPSTREAM_CLIENT", OkClient()
        ):
            with sse2json._KEY_PROBE_LOCK:
                sse2json._KEY_PROBE_INFLIGHT.clear()
            status, body = self.post_json(
                "/-/admin/models/test",
                {"provider": "alpha", "model": "chosen-model", "key_index": 1},
                headers={"Content-Type": "application/json", "X-Admin-Key": "admin-secret"},
            )

        self.assertEqual(status, 200)
        self.assertTrue(body["result"]["ok"])
        # The probe must send the raw id that key #1's OWN catalog maps the
        # canonical to, not the provider-level primary raw of key #0.
        self.assertEqual(captured["payload"]["model"], "secondary-chosen-model")
        self.assertEqual(body["result"]["upstream_model"], "secondary-chosen-model")

    def test_model_test_endpoint_reuses_probe_pipeline(self):
        cfg = self._probe_cfg()
        router = sse2json.UpstreamRouter(cfg)
        obs = ProxyObservability({"observability": {"recent_requests_limit": 20}})

        class OkClient:
            def request_json_with_timing(self, url, headers, payload, *, proxy_url=None, remaining_timeout_s=None):
                return {"id": "x", "choices": [{"message": {"content": "ok"}}]}, 33

        with patch.object(sse2json, "CONFIG", cfg), patch.object(sse2json, "ROUTER", router), patch.object(
            sse2json, "UPSTREAM_CLIENT", OkClient()
        ), patch.object(sse2json, "OBSERVABILITY", obs):
            with sse2json._KEY_PROBE_LOCK:
                sse2json._KEY_PROBE_INFLIGHT.clear()
            status, body = self.post_json(
                "/-/admin/models/test",
                {"provider": "alpha", "model": "provider-chosen-model"},
                headers={"Content-Type": "application/json", "X-Admin-Key": "admin-secret"},
            )

        self.assertEqual(status, 200)
        self.assertEqual(body["action"], "model_tested")
        self.assertTrue(body["result"]["ok"])
        self.assertEqual(body["result"]["latency_ms"], 33)
        snap = obs.snapshot()
        self.assertEqual(snap["counters"]["requests_total"], 1)

    def test_model_test_endpoint_requires_provider_and_model(self):
        with patch.object(sse2json, "CONFIG", self._probe_cfg()):
            status, body = self.post_json(
                "/-/admin/models/test",
                {"provider": "alpha"},
                headers={"Content-Type": "application/json", "X-Admin-Key": "admin-secret"},
            )
        self.assertEqual(status, 400)
        self.assertIn("error", body)

    def test_key_probe_concurrent_duplicates_share_one_upstream_request(self):
        cfg = self._probe_cfg()
        router = sse2json.UpstreamRouter(cfg)
        obs = ProxyObservability({"observability": {"recent_requests_limit": 20}})
        started = threading.Event()
        release = threading.Event()
        call_count = 0
        call_lock = threading.Lock()

        class SlowClient:
            def request_json_with_timing(self, url, headers, payload, *, proxy_url=None, remaining_timeout_s=None):
                nonlocal call_count
                with call_lock:
                    call_count += 1
                started.set()
                release.wait(timeout=5)
                return {"id": "x", "choices": [{"message": {"content": "ok"}}]}, 42

        def run_probe(results, index):
            results[index] = sse2json.probe_provider_key("alpha", 0, model="chosen-model")

        with sse2json._KEY_PROBE_LOCK:
            sse2json._KEY_PROBE_INFLIGHT.clear()

        results = [None] * 6
        with patch.object(sse2json, "CONFIG", cfg), patch.object(sse2json, "ROUTER", router), patch.object(
            sse2json, "UPSTREAM_CLIENT", SlowClient()
        ), patch.object(sse2json, "OBSERVABILITY", obs):
            threads = [threading.Thread(target=run_probe, args=(results, i)) for i in range(len(results))]
            for thread in threads:
                thread.start()
            self.assertTrue(started.wait(timeout=2))
            time.sleep(0.05)
            release.set()
            for thread in threads:
                thread.join(timeout=2)

        self.assertEqual(call_count, 1)
        self.assertTrue(all(result and result["ok"] for result in results))
        self.assertGreaterEqual(sum(1 for result in results if result.get("deduped")), 1)
        snap = obs.snapshot()
        self.assertEqual(snap["counters"]["requests_total"], 1)
        self.assertEqual(len(snap["recent_requests"]), 1)

    def test_key_probe_uses_provider_supported_format(self):
        cfg = self._probe_cfg(fmt="anthropic_messages")
        router = sse2json.UpstreamRouter(cfg)
        captured = {}

        class OkClient:
            def request_json_with_timing(self, url, headers, payload, *, proxy_url=None, remaining_timeout_s=None):
                captured["url"] = url
                captured["payload"] = payload
                return {"id": "x"}, 5

        with patch.object(sse2json, "CONFIG", cfg), patch.object(sse2json, "ROUTER", router), patch.object(sse2json, "UPSTREAM_CLIENT", OkClient()):
            status, body = self.post_json(
                "/-/admin/providers/alpha/keys/0/test",
                headers={"Content-Type": "application/json", "X-Admin-Key": "admin-secret"},
            )

        self.assertEqual(status, 200)
        self.assertEqual(body["result"]["format"], "anthropic_messages")
        self.assertTrue(captured["url"].endswith("/v1/messages"))
        self.assertIn("max_tokens", captured["payload"])

    def test_key_probe_http_error_classified_and_no_cooldown(self):
        cfg = self._probe_cfg()
        router = sse2json.UpstreamRouter(cfg)

        class FailClient:
            def request_json_with_timing(self, url, headers, payload, *, proxy_url=None, remaining_timeout_s=None):
                raise HTTPError(url, 401, "unauthorized", {}, None)

        with patch.object(sse2json, "CONFIG", cfg), patch.object(sse2json, "ROUTER", router), patch.object(sse2json, "UPSTREAM_CLIENT", FailClient()):
            status, body = self.post_json(
                "/-/admin/providers/alpha/keys/0/test",
                headers={"Content-Type": "application/json", "X-Admin-Key": "admin-secret"},
            )

        self.assertEqual(status, 200)
        self.assertFalse(body["result"]["ok"])
        self.assertEqual(body["result"]["http_status"], 401)
        self.assertEqual(body["result"]["error_type"], "key_invalid")
        ks = router._keys_state.get(("alpha", 0))
        self.assertEqual(ks.fails, 0)
        self.assertEqual(ks.cooldown_until, 0.0)

    def test_key_probe_requires_admin_auth(self):
        cfg = self._probe_cfg()
        router = sse2json.UpstreamRouter(cfg)

        with patch.object(sse2json, "CONFIG", cfg), patch.object(sse2json, "ROUTER", router):
            status, body = self.post_json("/-/admin/providers/alpha/keys/0/test")

        self.assertEqual(status, 403)

    def test_idle_probe_skips_provider_with_recent_real_success(self):
        cfg = self._probe_cfg()
        router = sse2json.UpstreamRouter(cfg)
        obs = ProxyObservability({"observability": {"history": {"enabled": False}}})
        obs.record_request_start(
            "r1",
            client_format="chat_completions",
            endpoint="chat_completions",
            model="chosen-model",
            stream=False,
            path="/v1/chat/completions",
        )
        obs.record_attempt(
            "r1",
            Attempt(
                request_id="r1",
                attempt_no=1,
                provider="alpha",
                key_index=0,
                key="raw-alpha-key",
                url="https://alpha.example/v1/chat/completions",
                headers={},
                provider_model="provider-chosen-model",
                upstream_format="chat_completions",
            ),
            outcome="success",
            first_byte_ms=33,
        )
        obs.record_request_end("r1", status_code=200)
        captured = {}

        class OkClient:
            def open_stream(self, url, headers, payload, *, proxy_url=None, remaining_timeout_s=None, first_byte_timeout_s=None):
                captured["payload"] = payload
                class MockStream:
                    def readline(self, *args, **kwargs):
                        return b'data: {"choices":[{"delta":{}}]}\n'
                    def close(self):
                        pass
                return MockStream()

        rt = sse2json.RuntimeContext(cfg, router, OkClient(), obs, sse2json.AUDIT)
        with patch.object(sse2json, "CONFIG", cfg):
            healthy = sse2json._idle_probe_one_provider(rt, "alpha")

        self.assertFalse(healthy)
        self.assertEqual(captured, {})
        probes = obs.health_probe_summary("alpha")
        self.assertEqual(probes["last"]["outcome"], "skipped")
        self.assertEqual(probes["last"]["model"], "provider-chosen-model")
        self.assertEqual(probes["last"]["reason"], "recent real success")
        self.assertEqual(obs.snapshot_lite()["counters"]["requests_total"], 1)

    def test_idle_probe_fallback_client_error_is_observed_without_cooldown(self):
        cfg = self._probe_cfg()
        router = sse2json.UpstreamRouter(cfg)
        obs = ProxyObservability({"observability": {"history": {"enabled": False}}})

        class FailClient:
            def open_stream(self, url, headers, payload, *, proxy_url=None, remaining_timeout_s=None, first_byte_timeout_s=None):
                raise HTTPError(url, 404, "not found", {}, None)

        rt = sse2json.RuntimeContext(cfg, router, FailClient(), obs, sse2json.AUDIT)
        with patch.object(sse2json, "CONFIG", cfg):
            healthy = sse2json._idle_probe_one_provider(rt, "alpha")

        self.assertFalse(healthy)
        probes = obs.health_probe_summary("alpha")
        self.assertEqual(probes["last"]["outcome"], "failed")
        self.assertEqual(probes["last"]["error_type"], "client_error")
        self.assertEqual(probes["last"]["action"], "observed_only")
        ks = router._keys_state.get(("alpha", 0))
        self.assertIsNotNone(ks)
        self.assertEqual(ks.fails, 0)
        self.assertEqual(ks.cooldown_until, 0.0)

    def _env_without_proxy_admin_key(self):
        env = {k: v for k, v in os.environ.items() if k != "PROXY_ADMIN_KEY"}
        return patch.dict(os.environ, env, clear=True)

    def test_admin_key_patch_rotates_auth_hot(self):
        cfg = {"server": {"admin_key": "old-secret-key"}, "providers": {}, "models": {}}
        overlay_path = self.temp_overlay_path()
        manager = config_manager.RuntimeConfigManager(cfg, overlay_path=overlay_path)
        old_headers = {"X-Admin-Key": "old-secret-key"}
        with self._env_without_proxy_admin_key(), self.runtime_config(manager):
            status, body = self.patch_json(
                "/-/admin/server/admin-key",
                {"admin_key": "brand-new-key"},
                headers=old_headers,
            )
            self.assertEqual(status, 200)
            self.assertEqual(body["action"], "admin_key_updated")
            # The snapshot must never echo the key itself.
            self.assertEqual(body["config"]["server"]["admin_key"], "***")

            # Old key is rejected immediately; the new key authorizes.
            status, _body = self.get_json("/-/admin/status", headers=old_headers)
            self.assertEqual(status, 403)
            status, _body = self.get_json(
                "/-/admin/status", headers={"X-Admin-Key": "brand-new-key"}
            )
            self.assertEqual(status, 200)

        # The rotation persists in the overlay, not in config.json.
        self.assertEqual(manager.config["server"]["admin_key"], "brand-new-key")
        reopened = config_manager.RuntimeConfigManager(cfg, overlay_path=overlay_path)
        self.assertEqual(reopened.config["server"]["admin_key"], "brand-new-key")

    def test_admin_key_patch_rejects_env_override_and_weak_keys(self):
        cfg = {"server": {"admin_key": "old-secret-key"}, "providers": {}, "models": {}}
        manager = config_manager.RuntimeConfigManager(cfg, overlay_path=self.temp_overlay_path())
        headers = {"X-Admin-Key": "old-secret-key"}
        with patch.dict(os.environ, {"PROXY_ADMIN_KEY": "env-key"}):
            with self.runtime_config(manager):
                status, body = self.patch_json(
                    "/-/admin/server/admin-key",
                    {"admin_key": "brand-new-key"},
                    headers=headers,
                )
                self.assertEqual(status, 400)
                self.assertIn("PROXY_ADMIN_KEY", body["error"]["message"])
        with self._env_without_proxy_admin_key(), self.runtime_config(manager):
            for rejected in ("abc", "has space", ""):
                status, _body = self.patch_json(
                    "/-/admin/server/admin-key",
                    {"admin_key": rejected},
                    headers=headers,
                )
                self.assertEqual(status, 400)
            self.assertEqual(manager.config["server"]["admin_key"], "old-secret-key")

    def test_client_key_usage_listener_attributes_request(self):
        import tempfile as _tempfile

        store_dir = _tempfile.mkdtemp(prefix="client_keys_listener_")
        store = sse2json.ClientKeyStore(
            {"client_keys": {"store_path": os.path.join(store_dir, "keys.sqlite3")}}
        )
        original = sse2json.CLIENT_KEYS
        sse2json.CLIENT_KEYS = store
        try:
            record, _full = store.create_key(name="tracer", quota_tokens=1000)
            sse2json._client_key_tls.ctx = {
                "id": record["id"],
                "name": record["name"],
                "masked": store.masked_preview(record),
            }
            try:
                sse2json._client_key_usage_listener(
                    {"usage": {"total_tokens": 742}, "cost_usd": 0.0012, "status_code": 200}
                )
            finally:
                sse2json._client_key_tls.ctx = None
            listed = store.list_keys()["keys"][0]
            self.assertEqual(listed["consumed_tokens"], 742)
            self.assertEqual(listed["requests_total"], 1)
            self.assertEqual(listed["requests_failed"], 0)
            self.assertAlmostEqual(listed["cost_usd"], 0.0012, places=9)

            # Without a TLS context (admin bypass / open mode) nothing is
            # attributed — the owner's own traffic never consumes key quota.
            sse2json._client_key_usage_listener(
                {"usage": {"total_tokens": 5}, "cost_usd": 0.01, "status_code": 200}
            )
            listed = store.list_keys()["keys"][0]
            self.assertEqual(listed["requests_total"], 1)
            self.assertEqual(listed["consumed_tokens"], 742)
        finally:
            sse2json.CLIENT_KEYS = original


class IdleProbeAdvancedTests(unittest.TestCase):
    """Tests for idle probe cooldown clearing, network errors, and config param."""

    def _probe_cfg(self, *, fmt="chat_completions"):
        return {
            "server": {"admin_key": "admin-secret"},
            "routing": {},
            "models": {
                "provider_model_capabilities": {
                    "alpha": {
                        "status": "ok",
                        "models": ["alpha-model"],
                        "canonical_map": {"alpha-model": "alpha-model"},
                        "formats": [fmt],
                    }
                },
            },
            "providers": {
                "alpha": {
                    "base_url": "https://alpha.example",
                    "keys": ["raw-alpha-key"],
                    "enabled": True,
                    "formats": {
                        "chat_completions": {"enabled": fmt == "chat_completions", "path": "/v1/chat/completions"},
                        "responses": {"enabled": fmt == "responses", "path": "/v1/responses"},
                        "anthropic_messages": {"enabled": fmt == "anthropic_messages", "path": "/v1/messages"},
                    },
                }
            },
        }

    def test_idle_probe_success_clears_provider_cooldown(self):
        """A successful probe should clear any existing provider cooldown."""
        import time as _time
        cfg = self._probe_cfg()
        router = sse2json.UpstreamRouter(cfg)
        obs = ProxyObservability({"observability": {"history": {"enabled": False}}})

        # Put provider in cooldown manually
        router._providers_state["alpha"].cooldown_until = _time.time() + 300

        class OkClient:
            def open_stream(self, url, headers, payload, *, proxy_url=None, remaining_timeout_s=None, first_byte_timeout_s=None):
                class MockStream:
                    def readline(self, *args, **kwargs):
                        return b'data: {"choices":[{"delta":{}}]}\n'
                    def close(self):
                        pass
                return MockStream()

        rt = sse2json.RuntimeContext(cfg, router, OkClient(), obs, sse2json.AUDIT)
        with patch.object(sse2json, "CONFIG", cfg):
            healthy = sse2json._idle_probe_one_provider(rt, "alpha")

        self.assertTrue(healthy)
        # Cooldown should be cleared (report_success clears both provider and key state)
        ps = router._providers_state.get("alpha")
        self.assertIsNotNone(ps)
        self.assertEqual(ps.cooldown_until, 0.0)

        probes = obs.health_probe_summary("alpha")
        self.assertEqual(probes["last"]["outcome"], "success")
        self.assertEqual(probes["last"]["action"], "reported_success")

    def test_idle_probe_network_error_requires_two_consecutive_failures(self):
        """A single probe failure is observational; the second opens transport cooldown."""
        import socket as _socket
        cfg = self._probe_cfg()
        router = sse2json.UpstreamRouter(cfg)
        obs = ProxyObservability({"observability": {"history": {"enabled": False}}})

        class NetErrorClient:
            def open_stream(self, url, headers, payload, *, proxy_url=None, remaining_timeout_s=None, first_byte_timeout_s=None):
                raise _socket.timeout("connection timed out")

        rt = sse2json.RuntimeContext(cfg, router, NetErrorClient(), obs, sse2json.AUDIT)
        coordinator = sse2json.ProbeCoordinator(min_interval_s=0)
        with patch.object(sse2json, "CONFIG", cfg), patch.object(
            sse2json, "PROBE_COORDINATOR", coordinator
        ):
            first = sse2json._idle_probe_one_provider_impl(rt, "alpha")

            self.assertFalse(first)
            probes = obs.health_probe_summary("alpha")
            self.assertEqual(probes["last"]["action"], "observed_only")
            ks = router._keys_state.get(("alpha", 0))
            self.assertIsNotNone(ks)
            self.assertEqual(ks.cooldown_until, 0.0)

            second = sse2json._idle_probe_one_provider_impl(rt, "alpha")

        self.assertFalse(second)
        probes = obs.health_probe_summary("alpha")
        self.assertEqual(probes["last"]["outcome"], "failed")
        self.assertEqual(probes["last"]["error_type"], "network_error")
        self.assertEqual(probes["last"]["action"], "reported_failure")

        # Key should have a cooldown set by report_failure
        ks = router._keys_state.get(("alpha", 0))
        self.assertIsNotNone(ks)
        self.assertGreater(ks.cooldown_until, 0.0)

    def test_idle_probe_server_error_triggers_cooldown(self):
        """A 5xx server error during probe should trigger key cooldown."""
        cfg = self._probe_cfg()
        router = sse2json.UpstreamRouter(cfg)
        obs = ProxyObservability({"observability": {"history": {"enabled": False}}})

        class ServerErrorClient:
            def open_stream(self, url, headers, payload, *, proxy_url=None, remaining_timeout_s=None, first_byte_timeout_s=None):
                raise HTTPError(url, 503, "Service Unavailable", {}, None)

        rt = sse2json.RuntimeContext(cfg, router, ServerErrorClient(), obs, sse2json.AUDIT)
        with patch.object(sse2json, "CONFIG", cfg):
            healthy = sse2json._idle_probe_one_provider(rt, "alpha")

        self.assertFalse(healthy)
        probes = obs.health_probe_summary("alpha")
        self.assertEqual(probes["last"]["outcome"], "failed")
        self.assertEqual(probes["last"]["error_type"], "server_error")
        self.assertEqual(probes["last"]["http_status"], 503)

    def test_idle_probe_key_invalid_triggers_long_cooldown(self):
        """A 401 error during probe should trigger key_invalid with long cooldown."""
        cfg = self._probe_cfg()
        router = sse2json.UpstreamRouter(cfg)
        obs = ProxyObservability({"observability": {"history": {"enabled": False}}})

        class KeyInvalidClient:
            def open_stream(self, url, headers, payload, *, proxy_url=None, remaining_timeout_s=None, first_byte_timeout_s=None):
                raise HTTPError(url, 401, "Unauthorized", {}, None)

        rt = sse2json.RuntimeContext(cfg, router, KeyInvalidClient(), obs, sse2json.AUDIT)
        with patch.object(sse2json, "CONFIG", cfg):
            healthy = sse2json._idle_probe_one_provider(rt, "alpha")

        self.assertFalse(healthy)
        probes = obs.health_probe_summary("alpha")
        self.assertEqual(probes["last"]["error_type"], "key_invalid")
        self.assertEqual(probes["last"]["http_status"], 401)

        # Key should be disabled (key_invalid disables key)
        ks = router._keys_state.get(("alpha", 0))
        self.assertIsNotNone(ks)
        self.assertGreater(ks.cooldown_until, 0.0)

    def test_pick_probe_model_uses_config_parameter(self):
        """_pick_probe_model_with_source should use the config parameter,
        not the module-level CONFIG, when both have different model maps."""
        # Create a config with a specific model map
        cfg = {
            "models": {
                "provider_model_map": {
                    "alpha": {"cfg-model": "cfg-model"},
                },
            },
            "providers": {
                "alpha": {
                    "base_url": "https://alpha.example",
                    "keys": ["key"],
                }
            },
        }

        # Create a different CONFIG that would give a different model
        diff_cfg = {
            "models": {
                "provider_model_map": {
                    "alpha": {"diff-model": "diff-model"},
                },
            },
            "providers": {
                "alpha": {
                    "base_url": "https://alpha.example",
                    "keys": ["key"],
                }
            },
        }

        with patch.object(sse2json, "CONFIG", diff_cfg):
            # When config=cfg is passed, should use cfg's manual_map
            model, source = sse2json._pick_probe_model_with_source("alpha", config=cfg)
            self.assertEqual(model, "cfg-model")
            self.assertEqual(source, "manual_map")

            # When no config is passed, should fall back to CONFIG (diff_cfg)
            model, source = sse2json._pick_probe_model_with_source("alpha")
            self.assertEqual(model, "diff-model")
            self.assertEqual(source, "manual_map")

    def test_build_probe_plan_with_recent_model(self):
        """_build_probe_plan should list model-supporting providers first,
        then remaining providers with their own models."""
        cfg = {
            "models": {
                "provider_model_map": {
                    "alpha": {"shared-model": "alpha-shared", "alpha-only": "alpha-only"},
                    "beta": {"shared-model": "beta-shared", "beta-only": "beta-only"},
                    "gamma": {"gamma-only": "gamma-only"},
                },
            },
            "providers": {
                "alpha": {"priority": 100, "base_url": "https://alpha.example", "keys": ["key"]},
                "beta": {"priority": 50, "base_url": "https://beta.example", "keys": ["key"]},
                "gamma": {"priority": 10, "base_url": "https://gamma.example", "keys": ["key"]},
            },
        }
        router = sse2json.UpstreamRouter(cfg)
        obs = ProxyObservability({"observability": {"history": {"enabled": False}}})

        # Mock: beta recently used "shared-model"
        with patch.object(obs, 'latest_successful_model_global') as mock_global:
            mock_global.return_value = "shared-model"

            plan = sse2json._build_probe_plan(obs, cfg, router)

            # Phase 1: alpha and beta support shared-model, in priority order
            self.assertEqual(len(plan), 3)
            self.assertEqual(plan[0][0], "alpha")   # highest priority, supports shared-model
            self.assertEqual(plan[0][1], "shared-model")
            self.assertEqual(plan[0][2], "recent_success_global")
            self.assertEqual(plan[1][0], "beta")    # next priority, supports shared-model
            self.assertEqual(plan[1][1], "shared-model")
            self.assertEqual(plan[1][2], "recent_success_global")
            # Phase 2: gamma doesn't support shared-model, uses its own
            self.assertEqual(plan[2][0], "gamma")
            self.assertEqual(plan[2][1], "gamma-only")
            self.assertTrue(plan[2][2].startswith("fallback_"))

    def test_build_probe_plan_no_recent_model(self):
        """_build_probe_plan with no recent model should list all providers
        in priority order with their own default models."""
        cfg = {
            "models": {
                "provider_model_map": {
                    "alpha": {"alpha-model": "alpha-model"},
                    "beta": {"beta-model": "beta-model"},
                },
            },
            "providers": {
                "alpha": {"priority": 100, "base_url": "https://alpha.example", "keys": ["key"]},
                "beta": {"priority": 50, "base_url": "https://beta.example", "keys": ["key"]},
            },
        }
        router = sse2json.UpstreamRouter(cfg)
        obs = ProxyObservability({"observability": {"history": {"enabled": False}}})

        with patch.object(obs, 'latest_successful_model_global') as mock_global:
            mock_global.return_value = None

            plan = sse2json._build_probe_plan(obs, cfg, router)

            self.assertEqual(len(plan), 2)
            self.assertEqual(plan[0][0], "alpha")
            self.assertEqual(plan[0][1], "alpha-model")
            self.assertTrue(plan[0][2].startswith("no_recent_"))
            self.assertEqual(plan[1][0], "beta")
            self.assertEqual(plan[1][1], "beta-model")
            self.assertTrue(plan[1][2].startswith("no_recent_"))

    def test_build_probe_plan_no_provider_supports_recent_model(self):
        """When no provider supports the recent model, all providers should
        be listed with their own default models."""
        cfg = {
            "models": {
                "provider_model_map": {
                    "alpha": {"alpha-model": "alpha-model"},
                    "beta": {"beta-model": "beta-model"},
                },
            },
            "providers": {
                "alpha": {"priority": 100, "base_url": "https://alpha.example", "keys": ["key"]},
                "beta": {"priority": 50, "base_url": "https://beta.example", "keys": ["key"]},
            },
        }
        router = sse2json.UpstreamRouter(cfg)
        obs = ProxyObservability({"observability": {"history": {"enabled": False}}})

        with patch.object(obs, 'latest_successful_model_global') as mock_global:
            mock_global.return_value = "nonexistent-model"

            plan = sse2json._build_probe_plan(obs, cfg, router)

            # No provider supports "nonexistent-model", so all go to Phase 2
            self.assertEqual(len(plan), 2)
            self.assertEqual(plan[0][0], "alpha")
            self.assertEqual(plan[0][1], "alpha-model")
            self.assertTrue(plan[0][2].startswith("fallback_"))
            self.assertEqual(plan[1][0], "beta")
            self.assertEqual(plan[1][1], "beta-model")
            self.assertTrue(plan[1][2].startswith("fallback_"))

    def test_idle_probe_skips_disabled_provider(self):
        """A disabled provider should be skipped and recorded as 'skipped'."""
        cfg = self._probe_cfg()
        cfg["providers"]["alpha"]["enabled"] = False
        router = sse2json.UpstreamRouter(cfg)
        obs = ProxyObservability({"observability": {"history": {"enabled": False}}})

        class OkClient:
            def open_stream(self, url, headers, payload, *, proxy_url=None, remaining_timeout_s=None, first_byte_timeout_s=None):
                class MockStream:
                    def readline(self, *args, **kwargs):
                        return b'data: {"choices":[{"delta":{}}]}\n'
                    def close(self):
                        pass
                return MockStream()

        rt = sse2json.RuntimeContext(cfg, router, OkClient(), obs, sse2json.AUDIT)
        with patch.object(sse2json, "CONFIG", cfg):
            healthy = sse2json._idle_probe_one_provider(rt, "alpha")

        self.assertFalse(healthy)
        probes = obs.health_probe_summary("alpha")
        self.assertEqual(probes["last"]["outcome"], "skipped")
        self.assertEqual(probes["last"]["reason"], "provider disabled")

    def test_probe_event_carries_idle_tier_and_next_probe(self):
        """Probe events should include idle_tier and next_probe_in_s when
        passed from _idle_health_check_round."""
        cfg = self._probe_cfg()
        router = sse2json.UpstreamRouter(cfg)
        obs = ProxyObservability({"observability": {"history": {"enabled": False}}})

        class OkClient:
            def open_stream(self, url, headers, payload, *, proxy_url=None, remaining_timeout_s=None, first_byte_timeout_s=None):
                class MockStream:
                    def readline(self, *args, **kwargs):
                        return b'data: {"choices":[{"delta":{}}]}\n'
                    def close(self):
                        pass
                return MockStream()

        rt = sse2json.RuntimeContext(cfg, router, OkClient(), obs, sse2json.AUDIT)
        with patch.object(sse2json, "CONFIG", cfg):
            healthy = sse2json._idle_probe_one_provider(
                rt, "alpha",
                idle_tier="recent",
                next_probe_in_s=30,
            )

        self.assertTrue(healthy)
        probes = obs.health_probe_summary("alpha")
        self.assertEqual(probes["last"]["idle_tier"], "recent")
        self.assertEqual(probes["last"]["next_probe_in_s"], 30)

    def test_probe_event_without_tier_still_works(self):
        """When idle_tier is not passed (e.g. manual key-test endpoint),
        probe events should not have the field — backward compatible."""
        cfg = self._probe_cfg()
        router = sse2json.UpstreamRouter(cfg)
        obs = ProxyObservability({"observability": {"history": {"enabled": False}}})

        class OkClient:
            def open_stream(self, url, headers, payload, *, proxy_url=None, remaining_timeout_s=None, first_byte_timeout_s=None):
                class MockStream:
                    def readline(self, *args, **kwargs):
                        return b'data: {"choices":[{"delta":{}}]}\n'
                    def close(self):
                        pass
                return MockStream()

        rt = sse2json.RuntimeContext(cfg, router, OkClient(), obs, sse2json.AUDIT)
        with patch.object(sse2json, "CONFIG", cfg):
            healthy = sse2json._idle_probe_one_provider(rt, "alpha")

        self.assertTrue(healthy)
        probes = obs.health_probe_summary("alpha")
        self.assertNotIn("idle_tier", probes["last"])
        self.assertNotIn("next_probe_in_s", probes["last"])

    def test_idle_tier_info_returns_correct_tier_names(self):
        """_idle_tier_info should return correct tier name and interval."""
        # Cold start
        tier, interval = sse2json._idle_tier_info(0.0, 1000.0)
        self.assertEqual(tier, "cold_start")
        self.assertEqual(interval, sse2json._IDLE_CHECK_INTERVAL_INITIAL_S)

        # Recent (< 2 min)
        now = 10000.0
        tier, interval = sse2json._idle_tier_info(now - 60, now)
        self.assertEqual(tier, "recent")
        self.assertEqual(interval, sse2json._IDLE_CHECK_INTERVAL_RECENT_S)

        # Medium (2-10 min)
        tier, interval = sse2json._idle_tier_info(now - 300, now)
        self.assertEqual(tier, "medium")
        self.assertEqual(interval, sse2json._IDLE_CHECK_INTERVAL_MEDIUM_S)

        # Long (10-30 min)
        tier, interval = sse2json._idle_tier_info(now - 900, now)
        self.assertEqual(tier, "long")
        self.assertEqual(interval, sse2json._IDLE_CHECK_INTERVAL_LONG_S)

        # Deep (30+ min)
        tier, interval = sse2json._idle_tier_info(now - 2400, now)
        self.assertEqual(tier, "deep")
        self.assertGreaterEqual(interval, sse2json._IDLE_CHECK_INTERVAL_DEEP_S[0])
        self.assertLessEqual(interval, sse2json._IDLE_CHECK_INTERVAL_DEEP_S[1])


class IdleProbeMultiKeyTests(unittest.TestCase):
    """Tests for multi-key probing: when one key fails, the probe should
    try the next key on the same provider before giving up."""

    def _multi_key_cfg(self):
        return {
            "server": {"admin_key": "admin-secret"},
            "routing": {},
            "models": {
                "provider_model_capabilities": {
                    "alpha": {
                        "status": "ok",
                        "models": ["alpha-model"],
                        "canonical_map": {"alpha-model": "alpha-model"},
                        "formats": ["chat_completions"],
                    }
                },
            },
            "providers": {
                "alpha": {
                    "base_url": "https://alpha.example",
                    "keys": ["key-0", "key-1", "key-2"],
                    "enabled": True,
                    "formats": {
                        "chat_completions": {"enabled": True, "path": "/v1/chat/completions"},
                        "responses": {"enabled": False, "path": "/v1/responses"},
                        "anthropic_messages": {"enabled": False, "path": "/v1/messages"},
                    },
                }
            },
        }

    def test_first_key_requires_repeated_failure_before_cooldown(self):
        """Key rotation continues immediately, but one patrol cannot cool a key."""
        cfg = self._multi_key_cfg()
        router = sse2json.UpstreamRouter(cfg)
        obs = ProxyObservability({"observability": {"history": {"enabled": False}}})

        call_count = [0]

        class FailThenOkClient:
            def open_stream(self, url, headers, payload, *, proxy_url=None, remaining_timeout_s=None, first_byte_timeout_s=None):
                call_count[0] += 1
                if call_count[0] % 2 == 1:
                    raise HTTPError(url, 429, "Rate Limited", {}, None)
                class MockStream:
                    def readline(self, *args, **kwargs):
                        return b'data: {"choices":[{"delta":{}}]}\n'
                    def close(self):
                        pass
                return MockStream()

        rt = sse2json.RuntimeContext(cfg, router, FailThenOkClient(), obs, sse2json.AUDIT)
        coordinator = sse2json.ProbeCoordinator(min_interval_s=0)
        with patch.object(sse2json, "CONFIG", cfg), patch.object(
            sse2json, "PROBE_COORDINATOR", coordinator
        ):
            first = sse2json._idle_probe_one_provider_impl(rt, "alpha")
            ks0 = router._keys_state.get(("alpha", 0))
            self.assertTrue(first)
            self.assertEqual(ks0.cooldown_until, 0.0)

            healthy = sse2json._idle_probe_one_provider_impl(rt, "alpha")

        self.assertTrue(healthy, "provider should be healthy via second key")
        self.assertEqual(call_count[0], 4, "each patrol should rotate from key 0 to key 1")

        # Key 0 should be in cooldown (429 → rate_limited)
        ks0 = router._keys_state.get(("alpha", 0))
        self.assertIsNotNone(ks0)
        self.assertGreater(ks0.cooldown_until, 0.0, "key 0 should be cooled down")

        # Key 1 should NOT be in cooldown (it succeeded)
        ks1 = router._keys_state.get(("alpha", 1))
        if ks1:
            self.assertEqual(ks1.cooldown_until, 0.0, "key 1 should not be cooled down")

    def test_all_keys_require_two_failed_patrols_before_cooldown(self):
        """One all-key outage is observed; the repeated outage updates key state."""
        cfg = self._multi_key_cfg()
        router = sse2json.UpstreamRouter(cfg)
        obs = ProxyObservability({"observability": {"history": {"enabled": False}}})

        call_count = [0]

        class AllFailClient:
            def open_stream(self, url, headers, payload, *, proxy_url=None, remaining_timeout_s=None, first_byte_timeout_s=None):
                call_count[0] += 1
                raise HTTPError(url, 500, "Internal Server Error", {}, None)

        rt = sse2json.RuntimeContext(cfg, router, AllFailClient(), obs, sse2json.AUDIT)
        coordinator = sse2json.ProbeCoordinator(min_interval_s=0)
        with patch.object(sse2json, "CONFIG", cfg), patch.object(
            sse2json, "PROBE_COORDINATOR", coordinator
        ):
            first = sse2json._idle_probe_one_provider_impl(rt, "alpha")
            for i in range(3):
                self.assertEqual(router._keys_state[("alpha", i)].fails, 0)
            healthy = sse2json._idle_probe_one_provider_impl(rt, "alpha")

        self.assertFalse(first)
        self.assertFalse(healthy, "provider should be unhealthy when all keys fail")
        self.assertEqual(call_count[0], 6, "both patrols should try all 3 keys")

        # All keys should have failures recorded
        for i in range(3):
            ks = router._keys_state.get(("alpha", i))
            self.assertIsNotNone(ks, f"key {i} should have state")
            self.assertGreater(ks.fails, 0, f"key {i} should have fails recorded")

    def test_model_level_error_stops_key_iteration(self):
        """When a client_error (404) occurs with a fallback model, the probe
        should NOT try other keys — it's a model issue, not a key issue."""
        cfg = self._multi_key_cfg()
        router = sse2json.UpstreamRouter(cfg)
        obs = ProxyObservability({"observability": {"history": {"enabled": False}}})

        call_count = [0]

        class FailClient:
            def open_stream(self, url, headers, payload, *, proxy_url=None, remaining_timeout_s=None, first_byte_timeout_s=None):
                call_count[0] += 1
                raise HTTPError(url, 404, "Not Found", {}, None)

        rt = sse2json.RuntimeContext(cfg, router, FailClient(), obs, sse2json.AUDIT)
        with patch.object(sse2json, "CONFIG", cfg):
            healthy = sse2json._idle_probe_one_provider(rt, "alpha")

        self.assertFalse(healthy)
        # Should only try 1 key because 404 is a model-level rejection
        # (observed_only), not a key-level failure
        self.assertEqual(call_count[0], 1, "should stop after model-level 404")

    def test_network_error_tries_next_key(self):
        """When a network error occurs, the next key should be tried."""
        import socket as _socket
        cfg = self._multi_key_cfg()
        router = sse2json.UpstreamRouter(cfg)
        obs = ProxyObservability({"observability": {"history": {"enabled": False}}})

        call_count = [0]

        class NetErrorThenOkClient:
            def open_stream(self, url, headers, payload, *, proxy_url=None, remaining_timeout_s=None, first_byte_timeout_s=None):
                call_count[0] += 1
                if call_count[0] <= 2:
                    raise _socket.timeout("timed out")
                class MockStream:
                    def readline(self, *args, **kwargs):
                        return b'data: {"choices":[{"delta":{}}]}\n'
                    def close(self):
                        pass
                return MockStream()

        rt = sse2json.RuntimeContext(cfg, router, NetErrorThenOkClient(), obs, sse2json.AUDIT)
        with patch.object(sse2json, "CONFIG", cfg):
            healthy = sse2json._idle_probe_one_provider(rt, "alpha")

        self.assertTrue(healthy, "third key should succeed")
        self.assertEqual(call_count[0], 3, "should have tried 3 keys")

    def test_available_keys_tried_before_cooldown_keys(self):
        """Available keys should be tried before cooled-down keys."""
        import time as _time
        cfg = self._multi_key_cfg()
        router = sse2json.UpstreamRouter(cfg)
        obs = ProxyObservability({"observability": {"history": {"enabled": False}}})

        # Put key 0 in cooldown
        router._keys_state[("alpha", 0)].cooldown_until = _time.time() + 300

        call_urls = []

        class OkClient:
            def open_stream(self, url, headers, payload, *, proxy_url=None, remaining_timeout_s=None, first_byte_timeout_s=None):
                call_urls.append(url)
                class MockStream:
                    def readline(self, *args, **kwargs):
                        return b'data: {"choices":[{"delta":{}}]}\n'
                    def close(self):
                        pass
                return MockStream()

        rt = sse2json.RuntimeContext(cfg, router, OkClient(), obs, sse2json.AUDIT)
        with patch.object(sse2json, "CONFIG", cfg):
            healthy = sse2json._idle_probe_one_provider(rt, "alpha")

        self.assertTrue(healthy)
        # Key 0 is in cooldown, so key 1 (available) should be tried first
        self.assertEqual(len(call_urls), 1, "should succeed on first available key")


class IdleCheckIntervalTests(unittest.TestCase):
    """Tests for _idle_check_interval_s adaptive cadence logic."""

    def test_cold_start_returns_short_initial_delay(self):
        """When last_finished_at is 0.0 (no request ever completed), the
        interval should be the short initial delay, NOT 3-6 hours."""
        interval = sse2json._idle_check_interval_s(0.0, 1000.0)
        self.assertEqual(interval, sse2json._IDLE_CHECK_INTERVAL_INITIAL_S)
        self.assertLessEqual(interval, 60)

    def test_recent_activity_returns_30s(self):
        """Last request finished < 2 min ago → 30s cadence."""
        now = 10000.0
        last_finished = now - 60  # 1 min ago
        interval = sse2json._idle_check_interval_s(last_finished, now)
        self.assertEqual(interval, sse2json._IDLE_CHECK_INTERVAL_RECENT_S)

    def test_medium_idle_returns_60s(self):
        """Last request finished 2-10 min ago → 60s cadence."""
        now = 10000.0
        last_finished = now - 300  # 5 min ago
        interval = sse2json._idle_check_interval_s(last_finished, now)
        self.assertEqual(interval, sse2json._IDLE_CHECK_INTERVAL_MEDIUM_S)

    def test_long_idle_returns_300s(self):
        """Last request finished 10-30 min ago → 300s cadence."""
        now = 10000.0
        last_finished = now - 900  # 15 min ago
        interval = sse2json._idle_check_interval_s(last_finished, now)
        self.assertEqual(interval, sse2json._IDLE_CHECK_INTERVAL_LONG_S)

    def test_deep_idle_returns_3_to_6_hours(self):
        """Last request finished 30+ min ago → 3-6h random cadence."""
        now = 10000.0
        last_finished = now - 2400  # 40 min ago
        interval = sse2json._idle_check_interval_s(last_finished, now)
        self.assertGreaterEqual(interval, sse2json._IDLE_CHECK_INTERVAL_DEEP_S[0])
        self.assertLessEqual(interval, sse2json._IDLE_CHECK_INTERVAL_DEEP_S[1])

    def test_cold_start_not_hours(self):
        """Regression: cold start must NOT return 3-6 hours."""
        interval = sse2json._idle_check_interval_s(0.0, 1000.0)
        self.assertLess(interval, 3600, "Cold start interval should be under 1 hour")


class PatrolHealthCheckerTests(unittest.TestCase):
    """Tests for the patrol health checker (全量巡检保活)."""

    def _patrol_cfg(self, num_keys=2):
        return {
            "server": {"admin_key": "admin-secret"},
            "routing": {},
            "models": {
                "provider_model_capabilities": {
                    "alpha": {
                        "status": "ok",
                        "models": ["alpha-model"],
                        "canonical_map": {"alpha-model": "alpha-model"},
                        "formats": ["chat_completions"],
                    }
                },
            },
            "providers": {
                "alpha": {
                    "base_url": "https://alpha.example",
                    "keys": [f"key-{i}" for i in range(num_keys)],
                    "enabled": True,
                    "formats": {
                        "chat_completions": {"enabled": True, "path": "/v1/chat/completions"},
                        "responses": {"enabled": False, "path": "/v1/responses"},
                        "anthropic_messages": {"enabled": False, "path": "/v1/messages"},
                    },
                }
            },
        }

    def test_patrol_probe_success_with_stream(self):
        """Patrol probe should succeed when a valid SSE data event is received."""
        cfg = self._patrol_cfg()
        router = sse2json.UpstreamRouter(cfg)
        obs = ProxyObservability({"observability": {"history": {"enabled": False}}})

        class StreamOkClient:
            def open_stream(self, url, headers, payload, *, proxy_url=None, remaining_timeout_s=None, first_byte_timeout_s=None):
                class MockStream:
                    def __init__(self):
                        self._lines = [
                            b": keepalive\n",
                            b'data: {"choices":[{"delta":{"role":"assistant","content":""}}]}\n',
                            b'data: [DONE]\n',
                        ]
                        self._idx = 0

                    def readline(self, *args, **kwargs):
                        if self._idx >= len(self._lines):
                            return b""
                        line = self._lines[self._idx]
                        self._idx += 1
                        return line

                    def close(self):
                        pass

                return MockStream()

        rt = sse2json.RuntimeContext(cfg, router, StreamOkClient(), obs, sse2json.AUDIT)
        with patch.object(sse2json, "CONFIG", cfg):
            healthy = sse2json._patrol_probe_one_key(rt, "alpha", 0, canonical_model="alpha-model", model_source="patrol_capability")

        self.assertTrue(healthy)
        probes = obs.health_probe_summary("alpha")
        self.assertEqual(probes["last"]["outcome"], "success")
        self.assertEqual(probes["last"]["idle_tier"], "patrol")
        self.assertEqual(probes["last"]["action"], "reported_success")

    def test_patrol_probe_fails_on_http_error(self):
        """Patrol probe should report failure on HTTP error."""
        cfg = self._patrol_cfg()
        router = sse2json.UpstreamRouter(cfg)
        obs = ProxyObservability({"observability": {"history": {"enabled": False}}})

        class FailClient:
            def open_stream(self, url, headers, payload, *, proxy_url=None, remaining_timeout_s=None, first_byte_timeout_s=None):
                raise HTTPError(url, 500, "Internal Server Error", {}, None)

        rt = sse2json.RuntimeContext(cfg, router, FailClient(), obs, sse2json.AUDIT)
        with patch.object(sse2json, "CONFIG", cfg):
            healthy = sse2json._patrol_probe_one_key(rt, "alpha", 0, canonical_model="alpha-model", model_source="patrol_capability")

        self.assertFalse(healthy)
        probes = obs.health_probe_summary("alpha")
        self.assertEqual(probes["last"]["outcome"], "failed")
        self.assertEqual(probes["last"]["error_type"], "server_error")
        self.assertEqual(probes["last"]["idle_tier"], "patrol")

    def test_patrol_probe_fails_on_network_error(self):
        """Patrol probe should report network_error on connection failure."""
        import socket as _socket
        cfg = self._patrol_cfg()
        router = sse2json.UpstreamRouter(cfg)
        obs = ProxyObservability({"observability": {"history": {"enabled": False}}})

        class NetErrorClient:
            def open_stream(self, url, headers, payload, *, proxy_url=None, remaining_timeout_s=None, first_byte_timeout_s=None):
                raise _socket.timeout("connection timed out")

        rt = sse2json.RuntimeContext(cfg, router, NetErrorClient(), obs, sse2json.AUDIT)
        with patch.object(sse2json, "CONFIG", cfg):
            healthy = sse2json._patrol_probe_one_key(rt, "alpha", 0, canonical_model="alpha-model", model_source="patrol_capability")

        self.assertFalse(healthy)
        probes = obs.health_probe_summary("alpha")
        self.assertEqual(probes["last"]["error_type"], "network_error")
        self.assertEqual(probes["last"]["idle_tier"], "patrol")

    def test_patrol_probe_no_data_opens_only_compatibility_circuit_after_repeat(self):
        """Repeated first-event silence is scoped to model/format, not key health."""
        cfg = self._patrol_cfg()
        router = sse2json.UpstreamRouter(cfg)
        obs = ProxyObservability({"observability": {"history": {"enabled": False}}})

        class EmptyStreamClient:
            def open_stream(self, url, headers, payload, *, proxy_url=None, remaining_timeout_s=None, first_byte_timeout_s=None):
                class MockStream:
                    def readline(self, *args, **kwargs):
                        return b""  # immediate EOF

                    def close(self):
                        pass

                return MockStream()

        rt = sse2json.RuntimeContext(cfg, router, EmptyStreamClient(), obs, sse2json.AUDIT)
        coordinator = sse2json.ProbeCoordinator(min_interval_s=0)
        with patch.object(sse2json, "CONFIG", cfg), patch.object(
            sse2json, "PROBE_COORDINATOR", coordinator
        ):
            first = sse2json._patrol_probe_one_key_impl(
                rt, "alpha", 0, canonical_model="alpha-model", model_source="patrol_capability"
            )
            self.assertFalse(first)
            self.assertEqual(obs.health_probe_summary("alpha")["last"]["action"], "observed_only")

            healthy = sse2json._patrol_probe_one_key_impl(
                rt, "alpha", 0, canonical_model="alpha-model", model_source="patrol_capability"
            )

        self.assertFalse(healthy)
        probes = obs.health_probe_summary("alpha")
        self.assertEqual(probes["last"]["outcome"], "failed")
        self.assertEqual(probes["last"]["error_type"], "first_event_timeout")
        self.assertEqual(probes["last"]["reason"], "patrol stream opened but no data event")
        self.assertEqual(probes["last"]["action"], "reported_failure")
        self.assertEqual(router._keys_state[("alpha", 0)].cooldown_until, 0.0)
        self.assertEqual(len(router._compatibility_state), 1)

    def test_patrol_probe_skips_disabled_provider(self):
        """Patrol probe should skip disabled providers."""
        cfg = self._patrol_cfg()
        cfg["providers"]["alpha"]["enabled"] = False
        router = sse2json.UpstreamRouter(cfg)
        obs = ProxyObservability({"observability": {"history": {"enabled": False}}})

        class ShouldNotBeCalledClient:
            def open_stream(self, *args, **kwargs):
                raise AssertionError("should not be called for disabled provider")

        rt = sse2json.RuntimeContext(cfg, router, ShouldNotBeCalledClient(), obs, sse2json.AUDIT)
        with patch.object(sse2json, "CONFIG", cfg):
            healthy = sse2json._patrol_probe_one_key(rt, "alpha", 0, canonical_model="alpha-model", model_source="patrol")

        self.assertFalse(healthy)
        probes = obs.health_probe_summary("alpha")
        self.assertEqual(probes["last"]["outcome"], "skipped")
        self.assertEqual(probes["last"]["reason"], "provider disabled")

    def test_patrol_probe_uses_streaming_payload(self):
        """Patrol probe payload should have stream=True."""
        cfg = self._patrol_cfg()
        router = sse2json.UpstreamRouter(cfg)
        obs = ProxyObservability({"observability": {"history": {"enabled": False}}})
        captured_payload = {}

        class CaptureClient:
            def open_stream(self, url, headers, payload, *, proxy_url=None, remaining_timeout_s=None, first_byte_timeout_s=None):
                captured_payload["payload"] = payload
                class MockStream:
                    def readline(self, *args, **kwargs):
                        return b'data: {"choices":[{"delta":{}}]}\n'
                    def close(self):
                        pass
                return MockStream()

        rt = sse2json.RuntimeContext(cfg, router, CaptureClient(), obs, sse2json.AUDIT)
        with patch.object(sse2json, "CONFIG", cfg):
            sse2json._patrol_probe_one_key(rt, "alpha", 0, canonical_model="alpha-model", model_source="patrol_capability")

        self.assertTrue(captured_payload["payload"].get("stream", False),
                        "patrol payload must use stream=true")
        # Probe payload should use a small but valid max_tokens (not 1, which
        # some providers reject) and non-empty content (not "", which many
        # providers reject with 400).
        self.assertGreaterEqual(captured_payload["payload"].get("max_tokens", 0), 4)
        messages = captured_payload["payload"].get("messages", [])
        if messages:
            content = messages[0].get("content", "")
            self.assertTrue(content, "probe message content must not be empty")

    def test_patrol_probe_success_clears_key_cooldown(self):
        """A successful patrol probe should clear provider AND key cooldown."""
        import time as _time
        cfg = self._patrol_cfg()
        router = sse2json.UpstreamRouter(cfg)
        obs = ProxyObservability({"observability": {"history": {"enabled": False}}})

        # Set cooldown on both provider and key — simulating a key that
        # was disabled after 4 consecutive failures.
        now = _time.time()
        router._providers_state["alpha"].cooldown_until = now + 300
        ks = router._keys_state.setdefault(("alpha", 0), _KeyState())
        ks.cooldown_until = now + 300
        ks.disabled_until = now + 3600
        ks.fails = 4
        ks.transient_fails = 4

        class StreamOkClient:
            def open_stream(self, url, headers, payload, *, proxy_url=None, remaining_timeout_s=None, first_byte_timeout_s=None):
                class MockStream:
                    def readline(self, *args, **kwargs):
                        return b'data: {"choices":[{"delta":{"content":"hi"}}]}\n'
                    def close(self):
                        pass
                return MockStream()

        rt = sse2json.RuntimeContext(cfg, router, StreamOkClient(), obs, sse2json.AUDIT)
        with patch.object(sse2json, "CONFIG", cfg):
            healthy = sse2json._patrol_probe_one_key(rt, "alpha", 0, canonical_model="alpha-model", model_source="patrol_capability")

        self.assertTrue(healthy)
        ps = router._providers_state.get("alpha")
        self.assertEqual(ps.cooldown_until, 0.0, "provider cooldown should be cleared")
        # Key-level state must also be cleared — this is the critical fix.
        # Without report_success, a disabled key would stay disabled forever.
        ks = router._keys_state.get(("alpha", 0))
        self.assertIsNotNone(ks)
        self.assertEqual(ks.cooldown_until, 0.0, "key cooldown should be cleared")
        self.assertEqual(ks.disabled_until, 0.0, "key disabled should be cleared")
        self.assertEqual(ks.fails, 0, "key fails should be reset")
        self.assertEqual(ks.transient_fails, 0, "key transient_fails should be reset")

    def test_patrol_probe_http_error_requires_two_consecutive_failures(self):
        """A single patrol failure is observational; a repeat opens the circuit."""
        cfg = self._patrol_cfg()
        router = sse2json.UpstreamRouter(cfg)
        obs = ProxyObservability({"observability": {"history": {"enabled": False}}})

        class FailClient:
            def open_stream(self, url, headers, payload, *, proxy_url=None, remaining_timeout_s=None, first_byte_timeout_s=None):
                raise HTTPError(url, 429, "Rate Limited", {}, None)

        rt = sse2json.RuntimeContext(cfg, router, FailClient(), obs, sse2json.AUDIT)
        coordinator = sse2json.ProbeCoordinator(min_interval_s=0)
        with patch.object(sse2json, "CONFIG", cfg), patch.object(
            sse2json, "PROBE_COORDINATOR", coordinator
        ):
            first = sse2json._patrol_probe_one_key_impl(
                rt, "alpha", 0, canonical_model="alpha-model", model_source="patrol_capability"
            )
            ks = router._keys_state.get(("alpha", 0))
            self.assertFalse(first)
            self.assertIsNotNone(ks)
            self.assertEqual(ks.cooldown_until, 0.0)

            healthy = sse2json._patrol_probe_one_key_impl(
                rt, "alpha", 0, canonical_model="alpha-model", model_source="patrol_capability"
            )

        self.assertFalse(healthy)
        # The repeated 429 now affects the key.
        ks = router._keys_state.get(("alpha", 0))
        self.assertIsNotNone(ks)
        self.assertGreater(ks.cooldown_until, 0.0, "key should be cooled down after 429")

    def test_patrol_probe_records_key_index(self):
        """Patrol probe events should record the key_index being probed."""
        cfg = self._patrol_cfg(num_keys=3)
        router = sse2json.UpstreamRouter(cfg)
        obs = ProxyObservability({"observability": {"history": {"enabled": False}}})

        class StreamOkClient:
            def open_stream(self, url, headers, payload, *, proxy_url=None, remaining_timeout_s=None, first_byte_timeout_s=None):
                class MockStream:
                    def readline(self, *args, **kwargs):
                        return b'data: {"choices":[{"delta":{}}]}\n'
                    def close(self):
                        pass
                return MockStream()

        rt = sse2json.RuntimeContext(cfg, router, StreamOkClient(), obs, sse2json.AUDIT)
        with patch.object(sse2json, "CONFIG", cfg):
            sse2json._patrol_probe_one_key(rt, "alpha", 2, canonical_model="alpha-model", model_source="patrol_capability")

        probes = obs.health_probe_summary("alpha")
        self.assertEqual(probes["last"]["key_index"], 2)
        self.assertEqual(probes["last"]["idle_tier"], "patrol")


class ModelPricingEndpointTests(unittest.TestCase):
    def setUp(self):
        self._original_audit = sse2json.AUDIT
        sse2json.AUDIT = sse2json.AdminAuditStore({"observability": {"audit": {"enabled": False}}})
        sse2json.OBSERVABILITY.reset()
        self.server = HTTPServer(("127.0.0.1", 0), sse2json.Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base_url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.cfg = {"server": {"admin_key": "admin-secret"}, "providers": {}, "models": {}}

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        sse2json.OBSERVABILITY.reset()
        sse2json.AUDIT = self._original_audit

    def _get(self, path):
        req = Request(self.base_url + path, headers={"X-Admin-Key": "admin-secret"}, method="GET")
        try:
            with urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read())
        except HTTPError as e:
            try:
                return e.code, json.loads(e.read())
            finally:
                e.close()

    def test_model_pricing_returns_cached_prices_without_network(self):
        # Patch the aa singleton's index/cache to avoid touching real files.
        import artificial_analysis_api
        aa = artificial_analysis_api.aa
        # fast_resolve builds its lookup from _index._models; seed it so the
        # test model resolves without the slow per-query resolver.
        with patch.object(sse2json, "CONFIG", self.cfg), \
             patch.object(aa._index, "_models", {"deepseek-v4-flash": "DeepSeek V4 Flash"}), \
             patch.object(aa._index, "load_local", lambda: None), \
             patch.object(aa._cache, "get", side_effect=lambda slug: {"pricing": {"input": 0.14, "output": 0.28, "cache_hit": 0.014}} if slug == "deepseek-v4-flash" else None) as get_mock, \
             patch.object(aa._cache, "list_slugs", return_value=[]):
            status, body = self._get("/-/admin/model-pricing?models=deepseek-v4-flash,unknown-model")

        self.assertEqual(status, 200)
        pricing = body["pricing"]
        self.assertTrue(pricing["deepseek-v4-flash"]["available"])
        self.assertEqual(pricing["deepseek-v4-flash"]["input"], 0.14)
        self.assertEqual(pricing["deepseek-v4-flash"]["output"], 0.28)
        # unknown-model resolves to None -> available False
        self.assertFalse(pricing["unknown-model"]["available"])
        # cache.get is read-only, no network fetcher invoked.
        get_mock.assert_called()

    def test_model_pricing_requires_admin_auth(self):
        with patch.object(sse2json, "CONFIG", self.cfg):
            req = Request(self.base_url + "/-/admin/model-pricing", method="GET")
            try:
                urlopen(req, timeout=5)
                self.fail("expected auth failure")
            except HTTPError as e:
                self.assertIn(e.code, (401, 403))
                e.close()

    def test_model_pricing_uses_cached_slug_when_index_is_stale(self):
        import admin_routes
        import artificial_analysis_api

        aa = artificial_analysis_api.aa
        admin_routes._MODEL_PRICING_CACHE.clear()
        with patch.object(sse2json, "CONFIG", self.cfg), \
             patch.object(aa._index, "_models", {}), \
             patch.object(aa._index, "load_local", lambda: False), \
             patch.object(aa._cache, "list_slugs", return_value=["deepseek-v4-flash"]), \
             patch.object(aa._cache, "get", side_effect=lambda slug: {
                 "pricing": {"input": 0.14, "output": 0.28, "cache_hit": 0.014}
             } if slug == "deepseek-v4-flash" else None):
            status, body = self._get("/-/admin/model-pricing?models=DeepSeek%20V4%20Flash")

        self.assertEqual(status, 200)
        entry = body["pricing"]["DeepSeek V4 Flash"]
        self.assertTrue(entry["available"])
        self.assertEqual(entry["slug"], "deepseek-v4-flash")

    def test_model_pricing_without_query_returns_cached_catalog(self):
        import admin_routes
        import artificial_analysis_api

        aa = artificial_analysis_api.aa
        admin_routes._MODEL_PRICING_CACHE.clear()
        with patch.object(sse2json, "CONFIG", self.cfg), \
             patch.object(aa._index, "_models", {"deepseek-v4-flash": "DeepSeek V4 Flash"}), \
             patch.object(aa._index, "load_local", lambda: True), \
             patch.object(aa._cache, "list_slugs", return_value=["deepseek-v4-flash", "qwen3-8-flash-next"]), \
             patch.object(aa._cache, "get", side_effect=lambda slug: {
                 "pricing": {"input": 0.14, "output": 0.28, "cache_hit": 0.014}
             } if slug == "deepseek-v4-flash" else None):
            status, body = self._get("/-/admin/model-pricing")

        self.assertEqual(status, 200)
        self.assertTrue(body["pricing"]["deepseek-v4-flash"]["available"])
        self.assertFalse(body["pricing"]["qwen3-8-flash-next"]["available"])


if __name__ == "__main__":
    unittest.main()


