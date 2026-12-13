import unittest

import model_registry
from proxy_utils import key_fingerprint


class FakeRouter:
    def __init__(self, provider="alpha"):
        self.provider = provider

    def first_healthy_key(self, provider):
        return f"{provider}-key"

    def first_healthy_provider(self):
        return self.provider


class FakeRouterWithKeyEntry(FakeRouter):
    def __init__(self, entry, provider="alpha"):
        super().__init__(provider)
        self.entry = entry

    def first_healthy_key_entry(self, provider):
        return 0, self.entry


class FakeUpstreamClient:
    def __init__(self, responses):
        self.responses = responses
        self.calls = []

    def fetch_models(self, base_url, models_path, headers, timeout_s=10, proxy_url=None):
        self.calls.append(
            {
                "base_url": base_url,
                "models_path": models_path,
                "headers": headers,
                "timeout_s": timeout_s,
                "proxy_url": proxy_url,
            }
        )
        response = self.responses.get(base_url)
        if isinstance(response, Exception):
            raise response
        return response


class KeyAwareFakeUpstreamClient(FakeUpstreamClient):
    def fetch_models(self, base_url, models_path, headers, timeout_s=10, proxy_url=None):
        self.calls.append(
            {
                "base_url": base_url,
                "models_path": models_path,
                "headers": headers,
                "timeout_s": timeout_s,
                "proxy_url": proxy_url,
            }
        )
        return self.responses.get(headers.get("Authorization"))


def registry_config(models_source="union"):
    return {
        "models": {
            "models_source": models_source,
            "provider_model_map": {},
            "provider_model_capabilities": {},
        },
        "providers": {
            "alpha": {
                "base_url": "https://alpha.example",
                "models_path": "/v1/models",
                "keys": ["alpha-key"],
                "enabled": True,
            },
            "beta": {
                "base_url": "https://beta.example",
                "models_path": "/v1/models",
                "keys": ["beta-key"],
                "enabled": True,
            },
        },
        "proxy": {},
    }


class ModelRegistryTests(unittest.TestCase):
    def setUp(self):
        model_registry.clear_cache()

    def tearDown(self):
        model_registry.clear_cache()

    def test_created_at_handles_millisecond_epochs_and_never_raises(self):
        # A provider (senseaudio) once returned millisecond `created` values;
        # fromtimestamp() blew past datetime's year 9999 limit and aborted the
        # whole provider's model discovery with "year 58409 is out of range".
        self.assertEqual(
            model_registry._created_at_from_model({"created": 1_843_000_000_000}),
            "2028-05-27T08:26:40Z",
        )
        self.assertEqual(
            model_registry._created_at_from_model({"created": 1_788_902_206}),
            "2026-09-09T05:16:46Z",
        )
        self.assertEqual(model_registry._created_at_from_model({"created": 1e17}), "")
        self.assertEqual(model_registry._created_at_from_model({"created": "abc"}), "")
        self.assertEqual(model_registry._created_at_from_model({}), "")

    def test_empty_key_model_filter_is_unrestricted_and_uses_discovery(self):
        cfg = registry_config("union")
        cfg["providers"]["alpha"]["keys"] = [
            {
                "key": "alpha-key",
                "proxy": "http://127.0.0.1:9000",
                "models": {},
            }
        ]

        self.assertIsNone(
            model_registry.key_supports_provider_model(
                cfg, "alpha", 0, "agnes-2.0-flash", "agnes-2.0-flash"
            )
        )

        cfg["models"]["provider_key_model_capabilities"] = {
            "alpha": {
                key_fingerprint("alpha-key"): {
                    "status": "ok",
                    "models": ["agnes-2.0-flash"],
                    "canonical_map": {"agnes-2.0-flash": "agnes-2.0-flash"},
                }
            }
        }
        self.assertTrue(
            model_registry.key_supports_provider_model(
                cfg, "alpha", 0, "agnes-2.0-flash", "agnes-2.0-flash"
            )
        )

    def test_resolve_key_provider_model_prefers_key_own_catalog(self):
        cfg = registry_config("union")
        cfg["providers"]["alpha"]["keys"] = [
            {"key": "alpha-key-a", "models": {"shared-model": "manual-raw-a"}},
            "alpha-key-b",
        ]
        cfg["models"]["provider_key_model_capabilities"] = {
            "alpha": {
                key_fingerprint("alpha-key-a"): {
                    "status": "ok",
                    "models": ["discovered-raw-a"],
                    "canonical_map": {"shared-model": "discovered-raw-a"},
                },
                key_fingerprint("alpha-key-b"): {
                    "status": "ok",
                    "models": ["discovered-raw-b"],
                    "canonical_map": {"shared-model": "discovered-raw-b"},
                },
            }
        }

        # Manual per-key dict map outranks the key's discovered catalog.
        self.assertEqual(
            model_registry.resolve_key_provider_model(cfg, "alpha", 0, "shared-model"),
            "manual-raw-a",
        )
        self.assertEqual(
            model_registry.resolve_key_provider_model(cfg, "alpha", 1, "shared-model"),
            "discovered-raw-b",
        )

        # Normalized canonical variants (vendor prefix / case) still resolve.
        cfg["models"]["provider_key_model_capabilities"]["alpha"][
            key_fingerprint("alpha-key-b")
        ]["canonical_map"] = {"vendor/shared-model": "variant-raw-b"}
        self.assertEqual(
            model_registry.resolve_key_provider_model(cfg, "alpha", 1, "shared-model"),
            "variant-raw-b",
        )

    def test_resolve_key_provider_model_falls_back_when_key_has_no_catalog(self):
        cfg = registry_config("union")
        cfg["providers"]["alpha"]["keys"] = ["plain-key", "stale-key"]
        cfg["models"]["provider_key_model_capabilities"] = {
            "alpha": {
                key_fingerprint("stale-key"): {
                    "status": "error",
                    "models": [],
                    "canonical_map": {},
                    "error": "boom",
                },
            }
        }

        # Plain string key without caps → caller falls back to provider level.
        self.assertEqual(
            model_registry.resolve_key_provider_model(cfg, "alpha", 0, "shared-model"), ""
        )
        # Error-status caps contribute nothing.
        self.assertEqual(
            model_registry.resolve_key_provider_model(cfg, "alpha", 1, "shared-model"), ""
        )
        # Out-of-range key index and empty canonical are rejected.
        self.assertEqual(
            model_registry.resolve_key_provider_model(cfg, "alpha", 9, "shared-model"), ""
        )
        self.assertEqual(
            model_registry.resolve_key_provider_model(cfg, "alpha", 0, "  "), ""
        )

    def test_union_fetch_records_capabilities_without_mutating_provider_model_map(self):
        cfg = registry_config("union")
        cfg["models"]["provider_model_map"] = {"alpha": {"manual-model": "alpha-real"}}
        client = FakeUpstreamClient(
            {
                "https://alpha.example": {"data": [{"id": "deepseek-v4-flash"}]},
                "https://beta.example": {"data": [{"id": "v4-flash"}]},
            }
        )

        result = model_registry.fetch_upstream_models(cfg, FakeRouter(), client)

        self.assertEqual([m["id"] for m in result["data"]], ["deepseek-v4-flash", "v4-flash"])
        self.assertEqual(model_registry.union_model_ids(), {"deepseek-v4-flash", "v4-flash"})
        self.assertEqual(cfg["models"]["provider_model_map"], {"alpha": {"manual-model": "alpha-real"}})

        caps = cfg["models"]["provider_model_capabilities"]
        self.assertEqual(caps["alpha"]["status"], "ok")
        self.assertEqual(caps["alpha"]["canonical_map"]["deepseek-v4-flash"], "deepseek-v4-flash")
        self.assertEqual(caps["beta"]["canonical_map"]["v4-flash"], "v4-flash")
        self.assertNotIn("deepseek-v4-flash", caps["beta"]["canonical_map"])

    def test_fetch_upstream_models_proxy_bypass_matches_routing(self):
        # Discovery must agree with real routing: a docker-internal upstream
        # goes direct even when the key carries a public-egress proxy, while
        # a public upstream still uses it.
        cfg = registry_config("union")
        cfg["providers"]["alpha"]["base_url"] = "http://opencode2api-opencode2api-1:9090"
        cfg["providers"]["alpha"]["keys"] = [
            {"key": "alpha-key", "proxy": "http://proxy-pool-manager:8002"},
        ]
        internal_client = FakeUpstreamClient(
            {"http://opencode2api-opencode2api-1:9090": {"data": [{"id": "m1"}]}}
        )

        model_registry.fetch_upstream_models(cfg, FakeRouter(), internal_client, only_provider="alpha")

        self.assertEqual(internal_client.calls[0]["proxy_url"], None)

        cfg["providers"]["alpha"]["base_url"] = "https://alpha.example"
        public_client = FakeUpstreamClient({"https://alpha.example": {"data": [{"id": "m1"}]}})

        model_registry.fetch_upstream_models(cfg, FakeRouter(), public_client, only_provider="alpha")

        self.assertEqual(public_client.calls[0]["proxy_url"], "http://proxy-pool-manager:8002")

    def test_provider_refresh_discovers_and_merges_each_key_model_catalog(self):
        cfg = registry_config("union")
        cfg["providers"]["alpha"]["keys"] = ["alpha-key-a", "alpha-key-b"]
        client = KeyAwareFakeUpstreamClient(
            {
                "Bearer alpha-key-a": {"data": [{"id": "model-high"}]},
                "Bearer alpha-key-b": {"data": [{"id": "model-low"}]},
            }
        )

        model_registry.fetch_upstream_models(
            cfg,
            FakeRouter(),
            client,
            only_provider="alpha",
        )

        key_caps = cfg["models"]["provider_key_model_capabilities"]["alpha"]
        self.assertEqual(len(key_caps), 2)
        self.assertEqual(
            {tuple(entry["models"]) for entry in key_caps.values()},
            {("model-high",), ("model-low",)},
        )
        self.assertNotIn("alpha-key-a", str(key_caps))
        self.assertNotIn("alpha-key-b", str(key_caps))
        self.assertEqual(
            cfg["models"]["provider_model_capabilities"]["alpha"]["canonical_map"],
            {"model-high": "model-high", "model-low": "model-low"},
        )

    def test_conflicting_model_override_is_stable_across_key_discovery_order(self):
        for keys in (
            ["alpha-free-key", "alpha-paid-key"],
            ["alpha-paid-key", "alpha-free-key"],
        ):
            with self.subTest(keys=keys):
                cfg = registry_config("union")
                cfg["providers"]["alpha"]["keys"] = keys
                cfg["models"]["provider_model_map"] = {
                    "alpha": {"deepseek-v4-flash": "deepseek-v4-flash-free"}
                }
                cfg["models"]["provider_model_disabled"] = {
                    "alpha": {"deepseek-v4-flash": True}
                }
                client = KeyAwareFakeUpstreamClient(
                    {
                        "Bearer alpha-free-key": {
                            "data": [{"id": "deepseek-v4-flash-free"}]
                        },
                        "Bearer alpha-paid-key": {
                            "data": [{"id": "deepseek-v4-flash"}]
                        },
                    }
                )

                model_registry.fetch_upstream_models(
                    cfg, FakeRouter(), client, only_provider="alpha"
                )

                self.assertEqual(
                    model_registry.resolve_provider_model_candidates(
                        cfg, "alpha", "deepseek-v4-flash"
                    ),
                    ["deepseek-v4-flash-free"],
                )
                free_index = keys.index("alpha-free-key")
                paid_index = keys.index("alpha-paid-key")
                self.assertTrue(
                    model_registry.key_supports_provider_model(
                        cfg,
                        "alpha",
                        free_index,
                        "deepseek-v4-flash",
                        "deepseek-v4-flash-free",
                    )
                )
                self.assertFalse(
                    model_registry.key_supports_provider_model(
                        cfg,
                        "alpha",
                        paid_index,
                        "deepseek-v4-flash",
                        "deepseek-v4-flash-free",
                    )
                )

    def test_union_refresh_discovers_every_key_catalog(self):
        cfg = registry_config("union")
        cfg["providers"]["alpha"]["keys"] = ["alpha-key-a", "alpha-key-b"]
        client = KeyAwareFakeUpstreamClient(
            {
                "Bearer alpha-key-a": {"data": [{"id": "model-high"}]},
                "Bearer alpha-key-b": {"data": [{"id": "model-low"}]},
                "Bearer beta-key": {"data": [{"id": "beta-model"}]},
            }
        )

        result = model_registry.fetch_upstream_models(cfg, FakeRouter(), client)

        self.assertEqual(
            [item["id"] for item in result["data"]],
            ["model-high", "model-low", "beta-model"],
        )
        self.assertEqual(
            {tuple(entry["models"]) for entry in cfg["models"]["provider_key_model_capabilities"]["alpha"].values()},
            {("model-high",), ("model-low",)},
        )
        self.assertEqual(len(client.calls), 3)

    def test_union_fetch_merges_safe_vendor_slash_ids(self):
        cfg = registry_config("union")
        client = FakeUpstreamClient(
            {
                "https://alpha.example": {"data": [{"id": "deepseek-v4-flash"}]},
                "https://beta.example": {"data": [{"id": "deepseek-ai/DeepSeek-V4-Flash"}]},
            }
        )

        result = model_registry.fetch_upstream_models(cfg, FakeRouter(), client)

        self.assertEqual([m["id"] for m in result["data"]], ["deepseek-v4-flash"])
        self.assertEqual(
            cfg["models"]["provider_model_capabilities"]["beta"]["canonical_map"]["deepseek-v4-flash"],
            "deepseek-ai/DeepSeek-V4-Flash",
        )

    def test_union_fetch_records_vendor_variant_map(self):
        cfg = registry_config("union")
        client = FakeUpstreamClient(
            {
                "https://alpha.example": {
                    "data": [
                        {"id": "runware/deepseek-v4-flash-0731"},
                        {"id": "sail/deepseek-v4-flash-0731"},
                        {"id": "deepinfra/deepseek-v4-flash-0731"},
                    ]
                },
                "https://beta.example": {"data": [{"id": "beta-model"}]},
            }
        )

        result = model_registry.fetch_upstream_models(cfg, FakeRouter(), client)

        # Vendor copies collapse into ONE canonical catalog entry ...
        self.assertEqual([m["id"] for m in result["data"]].count("deepseek-v4-flash-0731"), 1)
        # ... while every sibling copy is recorded 1-to-many for failover
        # (primary/shortest first, then by length).
        self.assertEqual(
            cfg["models"]["provider_model_capabilities"]["alpha"]["variant_map"]["deepseek-v4-flash-0731"],
            [
                "sail/deepseek-v4-flash-0731",
                "runware/deepseek-v4-flash-0731",
                "deepinfra/deepseek-v4-flash-0731",
            ],
        )

    def test_variant_candidates_add_sibling_copies_after_primary(self):
        cfg = registry_config("union")
        cfg["models"]["provider_model_capabilities"] = {
            "alpha": {
                "status": "ok",
                "models": ["sail/deepseek-v4-flash-0731", "runware/deepseek-v4-flash-0731"],
                "canonical_map": {"deepseek-v4-flash-0731": "sail/deepseek-v4-flash-0731"},
                "variant_map": {
                    "deepseek-v4-flash-0731": [
                        "sail/deepseek-v4-flash-0731",
                        "runware/deepseek-v4-flash-0731",
                    ]
                },
            },
        }

        self.assertEqual(
            model_registry.resolve_provider_model_candidates(cfg, "alpha", "deepseek-v4-flash-0731"),
            ["sail/deepseek-v4-flash-0731", "runware/deepseek-v4-flash-0731"],
        )

    def test_canonical_stays_visible_when_only_primary_copy_is_disabled(self):
        cfg = registry_config("union")
        cfg["models"]["provider_model_capabilities"] = {
            "alpha": {
                "status": "ok",
                "models": ["sail/deepseek-v4-flash-0731", "runware/deepseek-v4-flash-0731"],
                "canonical_map": {"deepseek-v4-flash-0731": "sail/deepseek-v4-flash-0731"},
                "variant_map": {
                    "deepseek-v4-flash-0731": [
                        "sail/deepseek-v4-flash-0731",
                        "runware/deepseek-v4-flash-0731",
                    ]
                },
            },
        }
        cfg["models"]["provider_model_disabled"] = {"alpha": {"sail/deepseek-v4-flash-0731": True}}

        payload = model_registry.rebuild_models_union_snapshot(cfg)
        ids = [item["id"] for item in payload["data"]]
        self.assertIn("deepseek-v4-flash-0731", ids)
        self.assertEqual(
            model_registry.resolve_provider_model_candidates(cfg, "alpha", "deepseek-v4-flash-0731"),
            ["runware/deepseek-v4-flash-0731"],
        )

    def test_canonical_hidden_when_canonical_or_all_copies_disabled(self):
        cfg = registry_config("union")
        cfg["models"]["provider_model_capabilities"] = {
            "alpha": {
                "status": "ok",
                "models": ["sail/deepseek-v4-flash-0731", "runware/deepseek-v4-flash-0731"],
                "canonical_map": {"deepseek-v4-flash-0731": "sail/deepseek-v4-flash-0731"},
                "variant_map": {
                    "deepseek-v4-flash-0731": [
                        "sail/deepseek-v4-flash-0731",
                        "runware/deepseek-v4-flash-0731",
                    ]
                },
            },
        }

        cfg["models"]["provider_model_disabled"] = {"alpha": {"deepseek-v4-flash-0731": True}}
        ids = [item["id"] for item in model_registry.rebuild_models_union_snapshot(cfg)["data"]]
        self.assertNotIn("deepseek-v4-flash-0731", ids)

        cfg["models"]["provider_model_disabled"] = {
            "alpha": {"sail/deepseek-v4-flash-0731": True, "runware/deepseek-v4-flash-0731": True}
        }
        ids = [item["id"] for item in model_registry.rebuild_models_union_snapshot(cfg)["data"]]
        self.assertNotIn("deepseek-v4-flash-0731", ids)

    def test_union_fetch_normalizes_safe_case_and_separator_variants(self):
        cfg = registry_config("union")
        client = FakeUpstreamClient(
            {
                "https://alpha.example": {"data": [{"id": "deepseek-v4-flash"}]},
                "https://beta.example": {"data": [{"id": "deepseek-ai/DeepSeek_V4 Flash"}]},
            }
        )

        result = model_registry.fetch_upstream_models(cfg, FakeRouter(), client)

        self.assertEqual([m["id"] for m in result["data"]], ["deepseek-v4-flash"])
        self.assertEqual(
            cfg["models"]["provider_model_capabilities"]["beta"]["canonical_map"]["deepseek-v4-flash"],
            "deepseek-ai/DeepSeek_V4 Flash",
        )

    def test_resolve_provider_model_prefers_manual_then_auto_capabilities(self):
        cfg = registry_config("union")
        cfg["models"]["provider_model_map"] = {"alpha": {"deepseek-v4-flash": "manual-alpha-model"}}
        cfg["models"]["provider_model_capabilities"] = {
            "alpha": {
                "status": "ok",
                "models": ["auto-alpha-model"],
                "canonical_map": {"deepseek-v4-flash": "auto-alpha-model"},
            },
            "beta": {
                "status": "ok",
                "models": ["deepseek-ai/DeepSeek-V4-Flash"],
                "canonical_map": {"deepseek-v4-flash": "deepseek-ai/DeepSeek-V4-Flash"},
            },
        }

        self.assertEqual(
            model_registry.resolve_provider_model(cfg, "alpha", "deepseek-v4-flash"),
            "manual-alpha-model",
        )
        self.assertEqual(
            model_registry.resolve_provider_model(cfg, "beta", "deepseek-v4-flash"),
            "deepseek-ai/DeepSeek-V4-Flash",
        )
        self.assertEqual(model_registry.resolve_provider_model(cfg, "beta", "unknown-model"), "unknown-model")

    def test_manual_provider_model_map_hides_auto_name_for_same_raw_model(self):
        cfg = registry_config("union")
        cfg["models"]["provider_model_map"] = {"alpha": {"client-alpha": "alpha/raw"}}
        cfg["models"]["provider_model_capabilities"] = {
            "alpha": {
                "status": "ok",
                "models": ["alpha/raw"],
                "canonical_map": {"auto-alpha": "alpha/raw"},
            },
        }

        payload = model_registry.rebuild_models_union_snapshot(cfg)
        ids = [item["id"] for item in payload["data"]]

        self.assertIn("client-alpha", ids)
        self.assertNotIn("auto-alpha", ids)
        self.assertTrue(model_registry.provider_supports_model(cfg, "alpha", "client-alpha"))
        self.assertFalse(model_registry.provider_supports_model(cfg, "alpha", "auto-alpha"))
        self.assertEqual(model_registry.resolve_provider_model(cfg, "alpha", "client-alpha"), "alpha/raw")

    def test_failed_union_fetch_records_error_without_exposing_keys(self):
        cfg = registry_config("union")
        client = FakeUpstreamClient(
            {
                "https://alpha.example": {"data": [{"id": "deepseek-v4-flash"}]},
                "https://beta.example": RuntimeError("network failed for beta-key"),
            }
        )

        result = model_registry.fetch_upstream_models(cfg, FakeRouter(), client)

        self.assertEqual([m["id"] for m in result["data"]], ["deepseek-v4-flash"])
        beta_cap = cfg["models"]["provider_model_capabilities"]["beta"]
        self.assertEqual(beta_cap["status"], "error")
        self.assertNotIn("beta-key", beta_cap.get("error", ""))

    def test_models_fetch_falls_back_to_origin_when_base_url_has_path(self):
        cfg = registry_config("union")
        cfg["providers"]["alpha"]["base_url"] = "https://alpha.example/anthropic"
        client = FakeUpstreamClient(
            {
                "https://alpha.example/anthropic": None,
                "https://alpha.example": {"data": [{"id": "deepseek-v4-pro"}]},
                "https://beta.example": {"data": [{"id": "gpt-5.5"}]},
            }
        )

        result = model_registry.fetch_upstream_models(cfg, FakeRouter(), client)

        self.assertIn("deepseek-v4-pro", [m["id"] for m in result["data"]])
        self.assertIn("gpt-5.5", [m["id"] for m in result["data"]])
        self.assertEqual(
            [c["base_url"] for c in client.calls if c["models_path"] == "/v1/models"][:2],
            ["https://alpha.example/anthropic", "https://alpha.example"],
        )

    def test_provider_refresh_records_only_selected_provider(self):
        cfg = registry_config("union")
        client = FakeUpstreamClient(
            {
                "https://alpha.example": {"data": [{"id": "alpha-model"}]},
                "https://beta.example": {"data": [{"id": "beta-model"}]},
            }
        )

        result = model_registry.fetch_upstream_models(cfg, FakeRouter(), client, only_provider="alpha")

        self.assertEqual([m["id"] for m in result["data"]], ["alpha-model"])
        self.assertEqual([c["base_url"] for c in client.calls], ["https://alpha.example"])
        self.assertEqual(cfg["models"]["provider_model_capabilities"]["alpha"]["status"], "ok")
        self.assertNotIn("beta", cfg["models"]["provider_model_capabilities"])
        self.assertEqual(model_registry.union_model_ids(), {"alpha-model"})

    def test_provider_refresh_error_records_attempted_model_urls(self):
        cfg = registry_config("union")
        cfg["providers"]["alpha"]["base_url"] = "https://alpha.example/anthropic"
        client = FakeUpstreamClient(
            {
                "https://alpha.example/anthropic": RuntimeError("network failed for alpha-key"),
                "https://alpha.example": RuntimeError("HTTP 404"),
            }
        )

        model_registry.fetch_upstream_models(cfg, FakeRouter(), client, only_provider="alpha")

        cap = cfg["models"]["provider_model_capabilities"]["alpha"]
        self.assertEqual(cap["status"], "error")
        self.assertIn("https://alpha.example/anthropic/v1/models", cap["error"])
        self.assertIn("https://alpha.example/v1/models", cap["error"])
        self.assertNotIn("alpha-key", cap["error"])

    def test_static_models_fallback_records_live_fetch_error(self):
        cfg = registry_config("union")
        cfg["providers"]["alpha"]["base_url"] = "https://alpha.example/anthropic"
        cfg["providers"]["alpha"]["static_models"] = ["manual-model"]
        client = FakeUpstreamClient(
            {
                "https://alpha.example/anthropic": RuntimeError("network failed for alpha-key"),
                "https://alpha.example": RuntimeError("HTTP 404"),
            }
        )

        result = model_registry.fetch_upstream_models(cfg, FakeRouter(), client, only_provider="alpha")

        self.assertEqual([m["id"] for m in result["data"]], ["manual-model"])
        self.assertEqual(
            [c["base_url"] for c in client.calls],
            ["https://alpha.example/anthropic", "https://alpha.example"],
        )
        cap = cfg["models"]["provider_model_capabilities"]["alpha"]
        self.assertEqual(cap["status"], "ok")
        self.assertIn("using static_models fallback", cap["error"])
        self.assertIn("https://alpha.example/anthropic/v1/models", cap["error"])
        self.assertIn("https://alpha.example/v1/models", cap["error"])
        self.assertNotIn("alpha-key", cap["error"])

    def test_first_healthy_provider_fetches_and_caches_models(self):
        cfg = registry_config("first_healthy_provider")
        client = FakeUpstreamClient({"https://alpha.example": {"data": [{"id": "alpha-model"}]}})

        first = model_registry.fetch_upstream_models(cfg, FakeRouter("alpha"), client)
        second = model_registry.fetch_upstream_models(cfg, FakeRouter("alpha"), client)

        self.assertEqual(first["data"][0]["id"], "alpha-model")
        self.assertEqual(second["data"][0]["id"], "alpha-model")
        self.assertEqual(len(client.calls), 1)

    def test_models_from_capabilities_union_does_not_require_upstream_fetch(self):
        cfg = registry_config("union")
        cfg["models"]["provider_model_capabilities"] = {
            "alpha": {
                "status": "ok",
                "models": ["alpha/raw"],
                "canonical_map": {"alpha-model": "alpha/raw"},
                "formats": ["chat_completions"],
            },
            "beta": {
                "status": "ok",
                "models": ["beta/raw"],
                "canonical_map": {"beta-model": "beta/raw"},
                "formats": ["responses"],
            },
        }

        result = model_registry.models_from_capabilities(cfg, FakeRouter())

        self.assertEqual([m["id"] for m in result["data"]], ["alpha-model", "beta-model"])
        self.assertEqual(model_registry.union_model_ids(), {"alpha-model", "beta-model"})
        self.assertEqual(
            [m["id"] for m in cfg["models"]["models_union_snapshot"]["payload"]["data"]],
            ["alpha-model", "beta-model"],
        )

    def test_disabled_provider_model_is_excluded_only_for_that_provider(self):
        cfg = registry_config("union")
        cfg["models"]["provider_model_capabilities"] = {
            "alpha": {
                "status": "ok",
                "models": ["alpha/raw"],
                "canonical_map": {"shared-model": "alpha/raw"},
                "formats": ["chat_completions"],
            },
            "beta": {
                "status": "ok",
                "models": ["beta/raw"],
                "canonical_map": {"shared-model": "beta/raw"},
                "formats": ["chat_completions"],
            },
        }
        cfg["models"]["provider_model_disabled"] = {"alpha": {"shared-model": True}}

        result = model_registry.models_from_capabilities(cfg, FakeRouter())

        self.assertEqual([m["id"] for m in result["data"]], ["shared-model"])
        self.assertEqual(model_registry.union_model_ids(), {"shared-model"})

    def test_disabled_provider_model_removed_when_no_provider_remains(self):
        cfg = registry_config("union")
        cfg["models"]["provider_model_capabilities"] = {
            "alpha": {
                "status": "ok",
                "models": ["alpha/raw"],
                "canonical_map": {"shared-model": "alpha/raw"},
                "formats": ["chat_completions"],
            },
            "beta": {
                "status": "ok",
                "models": ["beta/raw"],
                "canonical_map": {"shared-model": "beta/raw"},
                "formats": ["chat_completions"],
            },
        }
        cfg["models"]["provider_model_disabled"] = {
            "alpha": {"shared-model": True},
            "beta": {"shared-model": True},
        }

        result = model_registry.models_from_capabilities(cfg, FakeRouter())

        self.assertNotIn("shared-model", [m["id"] for m in result["data"]])
        self.assertNotIn("shared-model", model_registry.union_model_ids())

    def test_disabled_raw_provider_id_hides_automatic_canonical_model(self):
        cfg = registry_config("union")
        cfg["models"]["provider_model_capabilities"] = {
            "alpha": {
                "status": "ok",
                "models": ["Vendor/Conflict-Model"],
                "canonical_map": {"conflict-model": "Vendor/Conflict-Model"},
                "formats": ["chat_completions"],
            }
        }
        cfg["models"]["provider_model_disabled"] = {
            "alpha": {"Vendor/Conflict-Model": True}
        }

        result = model_registry.models_from_capabilities(cfg, FakeRouter())

        self.assertNotIn("conflict-model", [model["id"] for model in result["data"]])

    def test_models_from_capabilities_reads_current_persisted_union_snapshot(self):
        cfg = registry_config("union")
        cfg["models"]["provider_model_capabilities"] = {
            "alpha": {
                "status": "ok",
                "fetched_at": 123,
                "models": ["alpha/raw"],
                "canonical_map": {"alpha-model": "alpha/raw"},
                "formats": ["chat_completions"],
            }
        }
        first = model_registry.models_from_capabilities(cfg, FakeRouter())
        model_registry.clear_cache()

        second = model_registry.models_from_capabilities(cfg, FakeRouter())

        self.assertEqual([m["id"] for m in first["data"]], ["alpha-model"])
        self.assertEqual([m["id"] for m in second["data"]], ["alpha-model"])

    def test_provider_refresh_error_removes_stale_model_from_union_snapshot(self):
        cfg = registry_config("union")
        cfg["models"]["provider_model_capabilities"] = {
            "alpha": {
                "status": "ok",
                "fetched_at": 123,
                "models": ["alpha/raw"],
                "canonical_map": {"alpha-model": "alpha/raw"},
                "formats": ["chat_completions"],
            },
            "beta": {
                "status": "ok",
                "fetched_at": 123,
                "models": ["beta/raw"],
                "canonical_map": {"beta-model": "beta/raw"},
                "formats": ["chat_completions"],
            },
        }
        model_registry.rebuild_models_union_snapshot(cfg, FakeRouter())
        client = FakeUpstreamClient({"https://alpha.example": RuntimeError("network failed for alpha-key")})

        model_registry.fetch_upstream_models(cfg, FakeRouter(), client, only_provider="alpha")
        result = model_registry.models_from_capabilities(cfg, FakeRouter())

        self.assertEqual(cfg["models"]["provider_model_capabilities"]["alpha"]["status"], "error")
        # A failed refresh keeps the last-known model list (the chat endpoint
        # may still work; discovery flakiness must not make models vanish from
        # /v1/models — that was the root of "models disappear for no reason").
        # The stale list is replaced by the next SUCCESSFUL discovery instead.
        model_ids = [m["id"] for m in result["data"]]
        self.assertIn("alpha-model", model_ids)
        # Healthy provider beta still contributes its models.
        self.assertIn("beta-model", model_ids)
        self.assertNotIn("alpha-key", cfg["models"]["provider_model_capabilities"]["alpha"]["error"])

    def test_failed_refresh_prunes_key_capabilities_of_removed_keys(self):
        # Key-level snapshots are keyed by fingerprint. A refresh that fails for
        # every key must still publish the pruned snapshot, otherwise entries
        # for deleted or rotated keys survive forever and the console keeps
        # offering a key that no longer exists.
        cfg = registry_config("union")
        live_fp = key_fingerprint("alpha-key")
        orphan_fp = key_fingerprint("rotated-away-key")
        cfg["models"]["provider_key_model_capabilities"] = {
            "alpha": {
                orphan_fp: {
                    "status": "ok",
                    "key_index": 0,
                    "fetched_at": 1,
                    "models": ["alpha/raw"],
                    "canonical_map": {"alpha-model": "alpha/raw"},
                },
                live_fp: {
                    "status": "ok",
                    "key_index": 0,
                    "fetched_at": 1,
                    "models": ["alpha/raw"],
                    "canonical_map": {"alpha-model": "alpha/raw"},
                },
            }
        }
        client = FakeUpstreamClient({"https://alpha.example": RuntimeError("401 invalid key")})

        model_registry.fetch_upstream_models(cfg, FakeRouter(), client, only_provider="alpha")

        key_caps = cfg["models"]["provider_key_model_capabilities"]["alpha"]
        self.assertNotIn(orphan_fp, key_caps)
        self.assertIn(live_fp, key_caps)
        self.assertEqual(key_caps[live_fp]["status"], "stale")

    def test_models_from_capabilities_includes_configured_models(self):
        cfg = registry_config("union")
        cfg["providers"]["alpha"]["static_models"] = ["manual-alpha"]
        cfg["models"]["provider_model_map"] = {"beta": {"mapped-beta": "raw-beta"}}
        cfg["models"]["routes"] = {"routed-model": {"providers": ["alpha"]}}

        result = model_registry.models_from_capabilities(cfg, FakeRouter())

        self.assertEqual([m["id"] for m in result["data"]], ["manual-alpha", "mapped-beta", "routed-model"])

    def test_disabled_raw_model_does_not_hide_same_named_manual_alias(self):
        cfg = registry_config("union")
        cfg["models"]["provider_model_map"] = {
            "alpha": {"conflict-model": "conflict-model-free"}
        }
        cfg["models"]["provider_model_disabled"] = {
            "alpha": {"conflict-model": True}
        }
        cfg["models"]["provider_model_capabilities"] = {
            "alpha": {
                "status": "ok",
                "models": ["conflict-model", "conflict-model-free"],
                "canonical_map": {
                    "conflict-model": "conflict-model",
                    "conflict-model-free": "conflict-model-free",
                },
            }
        }

        result = model_registry.models_from_capabilities(cfg, FakeRouter())

        self.assertIn("conflict-model", [model["id"] for model in result["data"]])

    def test_disabled_manual_mapping_target_is_not_advertised_via_auto_name(self):
        cfg = registry_config("union")
        cfg["models"]["provider_model_map"] = {
            "alpha": {"conflict-model": "conflict-model-free"}
        }
        cfg["models"]["provider_model_disabled"] = {
            "alpha": {"conflict-model-free": True}
        }
        cfg["models"]["provider_model_capabilities"] = {
            "alpha": {
                "status": "ok",
                "models": ["conflict-model", "conflict-model-free"],
                "canonical_map": {
                    "conflict-model": "conflict-model",
                    "conflict-model-free": "conflict-model-free",
                },
            }
        }

        result = model_registry.models_from_capabilities(cfg, FakeRouter())

        self.assertNotIn("conflict-model", [model["id"] for model in result["data"]])

    def test_models_from_capabilities_includes_provider_variant_aliases(self):
        cfg = registry_config("union")
        cfg["models"]["provider_model_capabilities"] = {
            "alpha": {
                "status": "ok",
                "fetched_at": 123,
                "models": ["grok-4.3-high", "grok-4.3-low"],
                "canonical_map": {
                    "grok-4.3-high": "grok-4.3-high",
                    "grok-4.3-low": "grok-4.3-low",
                },
            }
        }
        cfg["models"]["provider_model_variants"] = {
            "alpha": {
                "grok-4.3": [
                    {"model": "grok-4.3-high", "priority": 100},
                    {"model": "grok-4.3-low", "priority": 10},
                ]
            }
        }

        result = model_registry.models_from_capabilities(cfg, FakeRouter())

        self.assertIn("grok-4.3", [m["id"] for m in result["data"]])

    def test_models_fetch_uses_key_proxy_before_provider_and_global_proxy(self):
        cfg = registry_config("union")
        cfg["proxy"] = "http://127.0.0.1:7000"
        cfg["providers"]["alpha"]["proxy"] = "http://127.0.0.1:8000"
        cfg["providers"]["alpha"]["keys"] = [
            {"key": "alpha-key-object", "proxy": "http://127.0.0.1:9000"}
        ]
        client = FakeUpstreamClient({"https://alpha.example": {"data": [{"id": "alpha-model"}]}})

        result = model_registry.fetch_upstream_models(
            cfg,
            FakeRouterWithKeyEntry({"key": "alpha-key-object", "proxy": "http://127.0.0.1:9000"}),
            client,
        )

        self.assertEqual(result["data"][0]["id"], "alpha-model")
        self.assertEqual(client.calls[0]["headers"]["Authorization"], "Bearer alpha-key-object")
        self.assertEqual(client.calls[0]["proxy_url"], "http://127.0.0.1:9000")

    def test_client_key_model_catalog_groups_by_provider_and_keeps_unassigned_ids(self):
        cfg = registry_config("union")
        cfg["models"]["provider_model_capabilities"] = {
            "alpha": {
                "status": "ok",
                "models": ["alpha/raw"],
                "canonical_map": {"alpha-model": "alpha/raw"},
            },
            "beta": {
                "status": "ok",
                "models": ["beta/raw"],
                "canonical_map": {"beta-model": "beta/raw"},
            },
        }
        cfg["models"]["provider_model_map"] = {"alpha": {"manual-alpha": "alpha/manual"}}
        cfg["models"]["client_model_map"] = {"alias-model": "alpha-model"}

        catalog = model_registry.client_key_model_catalog(cfg, FakeRouter())

        self.assertEqual(
            catalog["models"],
            ["alpha-model", "beta-model", "manual-alpha", "alias-model"],
        )
        by_name = {item["name"]: item for item in catalog["providers"]}
        self.assertTrue(by_name["alpha"]["enabled"])
        self.assertEqual(by_name["alpha"]["models"], ["alpha-model", "manual-alpha"])
        self.assertEqual(by_name["beta"]["models"], ["beta-model"])
        # A global alias belongs to no single provider: it stays in `models`
        # only, so the picker can put it in a separate "other" group.
        self.assertNotIn(
            "alias-model",
            [mid for item in catalog["providers"] for mid in item["models"]],
        )

    def test_models_fetch_proxy_falls_back_to_provider_then_global(self):
        cfg = registry_config("union")
        cfg["proxy"] = "http://127.0.0.1:7000"
        cfg["providers"]["alpha"]["proxy"] = "http://127.0.0.1:8000"
        client = FakeUpstreamClient({"https://alpha.example": {"data": [{"id": "alpha-model"}]}})

        model_registry.fetch_upstream_models(cfg, FakeRouterWithKeyEntry("alpha-key-string"), client)
        self.assertEqual(client.calls[0]["proxy_url"], "http://127.0.0.1:8000")

        model_registry.clear_cache()
        cfg["providers"]["alpha"]["proxy"] = {}
        client = FakeUpstreamClient({"https://alpha.example": {"data": [{"id": "alpha-model"}]}})
        model_registry.fetch_upstream_models(cfg, FakeRouterWithKeyEntry("alpha-key-string"), client)
        self.assertEqual(client.calls[0]["proxy_url"], "http://127.0.0.1:7000")

    def test_group_scoped_disabled_static_models_and_batch_aliases(self):
        cfg = registry_config("union")
        keys = ["key-k1", "key-k2", "key-k3"]
        fps = [model_registry.key_fingerprint(k) for k in keys]
        cfg["providers"]["alpha"]["keys"] = keys
        cfg["providers"]["beta"]["enabled"] = False
        cfg["providers"]["alpha"]["static_models"] = ["global-static"]
        cfg["providers"]["alpha"]["key_groups"] = [
            {"id": "g1", "name": "Basic", "key_ids": [fps[0][:10]]},
            {
                "id": "g2",
                "name": "Fast",
                "key_ids": [fps[1][:10]],
                "alias_suffix": "-fast",
                "hide_default": True,
                "disabled_models": ["m-off-g2"],
                "static_models": ["g2-static"],
            },
            {
                "id": "g3",
                "name": "Custom",
                "key_ids": [fps[2][:10]],
                "disabled_models": ["m-off-all"],
            },
        ]
        cfg["models"]["provider_model_capabilities"] = {
            "alpha": {
                "status": "ok",
                "models": ["m-shared", "m-off-g2", "m-off-all", "collision-model-fast"],
                "canonical_map": {
                    "m-shared": "m-shared",
                    "m-off-g2": "m-off-g2",
                    "m-off-all": "m-off-all",
                    "collision-model": "collision-model",
                    "collision-model-fast": "collision-model-fast",
                },
            }
        }
        cfg["models"]["provider_key_model_capabilities"] = {
            "alpha": {
                fps[0]: {"status": "ok", "models": ["m-shared", "m-off-g2", "m-off-all", "collision-model"], "canonical_map": {}},
                fps[1]: {"status": "ok", "models": ["m-shared", "m-off-g2", "m-off-all", "collision-model", "collision-model-fast"], "canonical_map": {}},
                fps[2]: {"status": "ok", "models": ["m-shared", "m-off-all"], "canonical_map": {}},
            }
        }
        # Also disable m-off-all in g1 and g2 so every supporting group disabled it.
        cfg["providers"]["alpha"]["key_groups"][0]["disabled_models"] = ["m-off-all"]
        cfg["providers"]["alpha"]["key_groups"][1]["disabled_models"].append("m-off-all")
        model_registry.clear_cache()

        # Group-scoped static_models isolation: g2-static is only on key 1, not key 0 or 2.
        self.assertTrue(model_registry.key_supports_provider_model(cfg, "alpha", 1, "g2-static", "g2-static"))
        self.assertFalse(model_registry.key_supports_provider_model(cfg, "alpha", 0, "g2-static", "g2-static"))
        self.assertTrue(model_registry.key_supports_provider_model(cfg, "alpha", 0, "global-static", "global-static"))
        # Group-scoped disabled_models: m-off-g2 disabled on key 1 only.
        self.assertFalse(model_registry.key_supports_provider_model(cfg, "alpha", 1, "m-off-g2", "m-off-g2"))
        self.assertTrue(model_registry.key_supports_provider_model(cfg, "alpha", 0, "m-off-g2", "m-off-g2"))

        payload = model_registry.models_from_capabilities(cfg, FakeRouter())
        ids = [m["id"] for m in payload["data"]]
        self.assertIn("m-shared", ids)
        self.assertIn("m-shared-fast", ids)
        self.assertNotIn("g2-static", ids)
        self.assertIn("g2-static-fast", ids)
        self.assertIn("m-off-g2", ids)
        self.assertNotIn("m-off-g2-fast", ids)
        self.assertNotIn("m-off-all", ids)
        self.assertNotIn("m-off-all-fast", ids)

        # Collision: g2's rule wants "collision-model-fast", which is already a real model -> skipped safely.
        table = model_registry.resolve_group_alias_table(cfg)
        self.assertTrue(any(c["candidate_alias"] == "collision-model-fast" and c["reason"] == "collision" for c in table["conflicts"]))
        self.assertNotIn("collision-model-fast", table["by_alias"])

        # g2 has hide_default=True: g2 excludes default "g2-static" while g2-static has live "g2-static-fast",
        # so default "g2-static" is hidden when only g2 supports it, while m-shared stays visible via g1/g3.
        self.assertTrue(model_registry.group_excludes_default(cfg, "alpha", "g2", "g2-static"))
        self.assertFalse(model_registry.group_excludes_default(cfg, "alpha", "g1", "m-shared"))
        self.assertTrue(model_registry.default_hidden(cfg, "alpha", "g2-static"))
        self.assertFalse(model_registry.default_hidden(cfg, "alpha", "m-shared"))

        # Provider-wide hide_all_defaults hides default "m-shared" when it has any live alias.
        cfg["providers"]["alpha"]["hide_all_defaults"] = True
        model_registry.clear_cache()
        self.assertTrue(model_registry.default_hidden(cfg, "alpha", "m-shared"))
        ids_hidden = [m["id"] for m in model_registry.models_from_capabilities(cfg, FakeRouter())["data"]]
        self.assertNotIn("m-shared", ids_hidden)
        self.assertIn("m-shared-fast", ids_hidden)


if __name__ == "__main__":
    unittest.main()
