import unittest
from unittest.mock import patch

from proxy_utils import key_fingerprint
from router import Attempt, UpstreamRouter, _google_attempt_url
from routing_trace import RoutingTrace


def base_config():
    return {
        "routing": {
            "default_provider_pool": ["alpha", "beta", "disabled"],
            "provider_select": "round_robin",
            "max_attempts": 4,
        },
        "retry": {
            "cooldown_s": {},
            "respect_retry_after": True,
        },
        "models": {
            "routes": {},
            "provider_model_map": {},
        },
        "providers": {
            "alpha": {
                "base_url": "https://alpha.example",
                "chat_completions_path": "/v1/chat/completions",
                "keys": ["alpha-key"],
                "enabled": True,
            },
            "beta": {
                "base_url": "https://beta.example",
                "chat_completions_path": "/chat",
                "keys": ["beta-key-1", "beta-key-2"],
                "headers": {"X-Static": "configured"},
                "forward_client_headers": ["X-Trace"],
                "enabled": True,
            },
            "disabled": {
                "base_url": "https://disabled.example",
                "keys": ["disabled-key"],
                "enabled": False,
            },
        },
        "proxy": {},
        "observability": {"log_key_mask": {"prefix": 6, "suffix": 2}},
    }


class RouterTests(unittest.TestCase):
    def test_snapshot_exposes_effective_runtime_priority_override(self):
        cfg = base_config()
        cfg["providers"]["alpha"]["priority"] = 10
        router = UpstreamRouter(cfg)

        before = router.snapshot()["providers"]["alpha"]
        router.update_provider_priority("alpha", 90)
        after = router.snapshot()["providers"]["alpha"]

        self.assertEqual(before["priority"], 10)
        self.assertEqual(before["configured_priority"], 10)
        self.assertFalse(before["priority_override_active"])
        self.assertEqual(after["priority"], 90)
        self.assertEqual(after["configured_priority"], 10)
        self.assertTrue(after["priority_override_active"])

    def test_temporary_top_priority_lifo_order_and_restore(self):
        cfg = base_config()
        cfg["routing"]["provider_select"] = "priority_failover"
        cfg["routing"]["max_attempts"] = 6
        cfg["providers"]["alpha"]["priority"] = 10
        cfg["providers"]["beta"]["priority"] = 80
        cfg["providers"]["gamma"] = {
            "base_url": "https://gamma.example",
            "keys": ["gamma-key"],
            "enabled": True,
            "priority": 40,
            "formats": {"chat_completions": {"enabled": True, "path": "/v1/chat/completions"}},
        }
        cfg["routing"]["default_provider_pool"] = ["alpha", "beta", "gamma"]
        router = UpstreamRouter(cfg)

        # Pin alpha first -> alpha becomes #1 (above beta=80)
        info_a = router.set_provider_top_priority("alpha", True)
        self.assertTrue(info_a["top_priority"])
        self.assertEqual(info_a["top_priority_rank"], 1)
        self.assertGreater(info_a["priority"], 80)
        order1 = [a.provider for a in router.iter_attempts("any-model", False, "req-top-1")]
        self.assertEqual(order1[0], "alpha")

        # Pin gamma next -> gamma becomes #1, alpha becomes #2, beta remains normal
        info_g = router.set_provider_top_priority("gamma", True)
        self.assertEqual(info_g["top_priority_rank"], 1)
        snap = router.snapshot()["providers"]
        self.assertEqual(snap["gamma"]["top_priority_rank"], 1)
        self.assertEqual(snap["alpha"]["top_priority_rank"], 2)
        self.assertFalse(snap["beta"]["top_priority_active"])
        self.assertGreater(snap["gamma"]["priority"], snap["alpha"]["priority"])
        order2 = [a.provider for a in router.iter_attempts("any-model", False, "req-top-2")]
        self.assertEqual(order2[:2], ["gamma", "alpha"])

        # Unpin gamma -> gamma restores configured priority 40; alpha becomes #1 again
        off_g = router.set_provider_top_priority("gamma", False)
        self.assertFalse(off_g["top_priority"])
        self.assertEqual(off_g["priority"], 40)
        self.assertEqual(off_g["configured_priority"], 40)
        snap2 = router.snapshot()["providers"]
        self.assertFalse(snap2["gamma"]["top_priority_active"])
        self.assertFalse(snap2["gamma"]["priority_override_active"])
        self.assertEqual(snap2["alpha"]["top_priority_rank"], 1)
        order3 = [a.provider for a in router.iter_attempts("any-model", False, "req-top-3")]
        self.assertEqual(order3[0], "alpha")

        # Unpin alpha -> restores configured priority 10; beta (80) wins again
        off_a = router.set_provider_top_priority("alpha", False)
        self.assertEqual(off_a["priority"], 10)
        order4 = [a.provider for a in router.iter_attempts("any-model", False, "req-top-4")]
        self.assertEqual(order4[0], "beta")

        # Pinning the already-highest provider (beta=80) must still raise above its own 80
        info_b = router.set_provider_top_priority("beta", True)
        self.assertGreater(info_b["priority"], 80)
        self.assertEqual(info_b["top_priority_rank"], 1)

    def test_temporary_top_priority_overrides_explicit_route_auto_penalty_and_rr(self):
        cfg = base_config()
        cfg["routing"]["provider_select"] = "auto"
        cfg["routing"]["max_attempts"] = 4
        cfg["providers"]["alpha"]["priority"] = 5
        cfg["providers"]["beta"]["priority"] = 90
        cfg["models"]["routes"] = {
            "gpt-5": {
                "providers": [
                    {"name": "beta", "priority": 500},
                    {"name": "alpha", "priority": 1},
                ]
            }
        }
        router = UpstreamRouter(cfg)
        # Degrade alpha health score heavily in auto mode (-20 penalty)
        router.update_health_scores({"providers": {"alpha": {"score": 10}, "beta": {"score": 99}}})
        router.set_provider_top_priority("alpha", True)

        # Must beat explicit model route priority (500) AND auto health penalty
        order = [a.provider for a in router.iter_attempts("gpt-5", False, "req-top-route")]
        self.assertEqual(order[0], "alpha")
        preview = router.model_routing_overview("gpt-5", ["alpha", "beta"])["providers"]
        self.assertEqual(preview["alpha"]["priority_source"], "top_priority")
        self.assertGreater(preview["alpha"]["effective_priority"], preview["beta"]["effective_priority"])

        # Preserved across migrate_state_from hot reload, NOT serialized into dump_state
        dumped = router.dump_state()
        self.assertNotIn("pinned_top", dumped)
        reloaded = UpstreamRouter(cfg)
        reloaded.migrate_state_from(router)
        self.assertTrue(reloaded.snapshot()["providers"]["alpha"]["top_priority_active"])
        fresh_restart = UpstreamRouter(cfg)
        fresh_restart.load_state(dumped)
        self.assertFalse(fresh_restart.snapshot()["providers"]["alpha"]["top_priority_active"])

        # Also takes precedence in round_robin mode
        cfg["routing"]["provider_select"] = "round_robin"
        rr_router = UpstreamRouter(cfg)
        rr_router.set_provider_top_priority("alpha", True)
        for idx in range(3):
            rr_order = [a.provider for a in rr_router.iter_attempts("any-model", False, f"req-rr-{idx}")]
            self.assertEqual(rr_order[0], "alpha")

        # Manual numeric priority override clears top_priority pin cleanly
        rr_router.update_provider_priority("alpha", 77)
        snap_after = rr_router.snapshot()["providers"]["alpha"]
        self.assertFalse(snap_after["top_priority_active"])
        self.assertEqual(snap_after["priority"], 77)

    def test_priority_failover_prefers_high_priority_provider_and_orders_keys_as_fallbacks(self):
        cfg = base_config()
        cfg["routing"]["provider_select"] = "priority_failover"
        cfg["routing"]["default_provider_pool"] = ["alpha", "beta"]
        cfg["routing"]["max_attempts"] = 4
        cfg["providers"]["alpha"]["priority"] = 10
        cfg["providers"]["beta"]["priority"] = 80
        router = UpstreamRouter(cfg)

        first = list(router.iter_attempts("any-model", False, "req-priority-1"))
        second = list(router.iter_attempts("any-model", False, "req-priority-2"))

        self.assertEqual([a.provider for a in first], ["beta", "beta", "alpha"])
        self.assertEqual([a.key_index for a in first[:2]], [0, 1])
        self.assertEqual([a.provider for a in second], ["beta", "beta", "alpha"])
        self.assertEqual([a.key_index for a in second[:2]], [0, 1])

    def test_successive_requests_keep_primary_key_when_it_is_available(self):
        cfg = base_config()
        cfg["routing"]["provider_select"] = "priority_failover"
        cfg["routing"]["default_provider_pool"] = ["beta"]
        cfg["routing"]["max_attempts"] = 2
        cfg["providers"]["alpha"]["enabled"] = False
        router = UpstreamRouter(cfg)

        first = next(router.iter_attempts("any-model", False, "req-primary-key-1"))
        router.report_success(first)
        second = next(router.iter_attempts("any-model", False, "req-primary-key-2"))

        self.assertEqual(first.key_index, 0)
        self.assertEqual(second.key_index, 0)
        self.assertEqual(first.key, "beta-key-1")
        self.assertEqual(second.key, "beta-key-1")

    def test_priority_failover_uses_route_priority_override(self):
        cfg = base_config()
        cfg["routing"]["provider_select"] = "priority_failover"
        cfg["routing"]["max_attempts"] = 3
        cfg["providers"]["alpha"]["priority"] = 100
        cfg["providers"]["beta"]["priority"] = 10
        cfg["models"]["routes"] = {
            "priority-model": {
                "providers": [
                    {"name": "alpha", "priority": 1},
                    {"name": "beta", "priority": 200},
                ],
                "provider_select": "priority_failover",
            }
        }
        router = UpstreamRouter(cfg)

        attempts = list(router.iter_attempts("priority-model", False, "req-route-priority"))

        self.assertEqual([a.provider for a in attempts], ["beta", "beta", "alpha"])

    def test_priority_failover_skips_unavailable_primary_provider(self):
        cfg = base_config()
        cfg["routing"]["provider_select"] = "priority_failover"
        cfg["routing"]["default_provider_pool"] = ["alpha", "beta"]
        cfg["providers"]["alpha"]["priority"] = 100
        cfg["providers"]["beta"]["priority"] = 10
        router = UpstreamRouter(cfg)
        first = list(router.iter_attempts("any-model", False, "req-primary"))[0]
        router.report_failure(first, error_type="server_error", http_status=500)
        router.clear_key_state("alpha")
        router._cooldown_provider("alpha", reason="test")

        attempts = list(router.iter_attempts("any-model", False, "req-fallback"))

        self.assertEqual([a.provider for a in attempts], ["beta", "beta"])

    def test_round_robin_rotates_enabled_providers(self):
        router = UpstreamRouter(base_config())

        attempts = list(router.iter_attempts("any-model", False, "req-1"))

        self.assertEqual([a.provider for a in attempts], ["alpha", "beta", "beta"])
        self.assertEqual(attempts[0].provider_model, "any-model")
        self.assertEqual(attempts[1].url, "https://beta.example/chat")

    def test_route_round_robin_ignores_provider_weights(self):
        cfg = base_config()
        cfg["routing"]["max_attempts"] = 4
        cfg["providers"]["alpha"]["keys"] = ["alpha-key-1", "alpha-key-2"]
        cfg["models"]["routes"] = {
            "weighted-model": {
                "providers": [
                    {"name": "alpha", "weight": 1},
                    {"name": "beta", "weight": 2},
                ],
                "provider_select": "round_robin",
            }
        }
        router = UpstreamRouter(cfg)

        attempts = list(router.iter_attempts("weighted-model", False, "req-route-rr"))

        self.assertEqual([a.provider for a in attempts], ["alpha", "beta", "alpha", "beta"])

    def test_route_weighted_rr_uses_provider_weights(self):
        cfg = base_config()
        cfg["routing"]["max_attempts"] = 4
        cfg["providers"]["alpha"]["keys"] = ["alpha-key-1", "alpha-key-2"]
        cfg["models"]["routes"] = {
            "weighted-model": {
                "providers": [
                    {"name": "alpha", "weight": 1},
                    {"name": "beta", "weight": 2},
                ],
                "provider_select": "weighted_rr",
            }
        }
        router = UpstreamRouter(cfg)

        attempts = list(router.iter_attempts("weighted-model", False, "req-route-weighted"))

        self.assertEqual([a.provider for a in attempts], ["alpha", "beta", "beta", "alpha"])

    def test_random_provider_select_is_stable_per_request(self):
        cfg = base_config()
        cfg["routing"]["default_provider_pool"] = ["alpha", "beta", "gamma"]
        cfg["routing"]["provider_select"] = "random"
        cfg["routing"]["max_attempts"] = 3
        cfg["providers"]["gamma"] = {
            "base_url": "https://gamma.example",
            "keys": ["gamma-key"],
            "enabled": True,
        }
        router = UpstreamRouter(cfg)

        attempts = list(router.iter_attempts("any-model", False, "req-random"))

        self.assertEqual([a.provider for a in attempts], ["beta", "gamma", "alpha"])

    def test_provider_model_map_rewrites_provider_model(self):
        cfg = base_config()
        cfg["routing"]["default_provider_pool"] = ["beta"]
        cfg["routing"]["max_attempts"] = 3
        cfg["providers"]["alpha"]["enabled"] = False
        cfg["models"]["provider_model_map"] = {
            "beta": {"canonical-model": "beta-real-model"},
        }
        router = UpstreamRouter(cfg)

        attempts = list(
            router.iter_attempts(
                "canonical-model",
                False,
                "req-2",
                client_headers={"X-Trace": "trace-id"},
            )
        )

        self.assertEqual([a.provider for a in attempts], ["beta", "beta"])
        self.assertEqual([a.key for a in attempts], ["beta-key-1", "beta-key-2"])
        self.assertTrue(all(a.provider_model == "beta-real-model" for a in attempts))
        self.assertEqual(attempts[0].headers["Authorization"], "Bearer beta-key-1")
        self.assertEqual(attempts[0].headers["X-Static"], "configured")
        self.assertEqual(attempts[0].headers["X-Trace"], "trace-id")

    def test_provider_model_variants_expand_one_canonical_model_by_priority(self):
        cfg = base_config()
        cfg["routing"]["default_provider_pool"] = ["alpha"]
        cfg["routing"]["max_attempts"] = 3
        cfg["providers"]["alpha"]["keys"] = ["alpha-key"]
        cfg["providers"]["beta"]["enabled"] = False
        cfg["models"]["provider_model_variants"] = {
            "alpha": {
                "grok-4.3": [
                    {"model": "grok-4.3-low", "priority": 10},
                    {"model": "grok-4.3-high", "priority": 100},
                    {"model": "grok-4.3-console", "priority": 50},
                ]
            }
        }

        attempts = list(UpstreamRouter(cfg).iter_attempts("grok-4.3", False, "req-variants"))

        self.assertEqual(
            [attempt.provider_model for attempt in attempts],
            ["grok-4.3-high", "grok-4.3-console", "grok-4.3-low"],
        )

    def test_provider_model_variants_remain_routable_with_strict_discovery(self):
        cfg = base_config()
        cfg["routing"]["default_provider_pool"] = ["alpha"]
        cfg["routing"]["provider_select"] = "priority_failover"
        cfg["providers"]["beta"]["enabled"] = False
        cfg["models"]["provider_model_capabilities"] = {
            "alpha": {
                "status": "ok",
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
                    {"model": "grok-4.3-low", "priority": 10},
                    {"model": "grok-4.3-high", "priority": 100},
                ]
            }
        }

        attempts = list(UpstreamRouter(cfg).iter_attempts("grok-4.3", False, "req-strict-variants"))

        self.assertEqual(
            [attempt.provider_model for attempt in attempts],
            ["grok-4.3-high", "grok-4.3-low"],
        )

    def test_static_model_remains_routable_with_strict_key_discovery(self):
        cfg = base_config()
        cfg["routing"]["default_provider_pool"] = ["alpha"]
        cfg["providers"]["alpha"]["static_models"] = ["manual-static-model"]
        cfg["providers"]["beta"]["enabled"] = False
        cfg["models"]["provider_model_capabilities"] = {
            "alpha": {
                "status": "ok",
                "models": ["discovered-model"],
                "canonical_map": {"discovered-model": "discovered-model"},
            }
        }
        cfg["models"]["provider_key_model_capabilities"] = {
            "alpha": {
                key_fingerprint("alpha-key"): {
                    "status": "ok",
                    "models": ["discovered-model"],
                    "canonical_map": {"discovered-model": "discovered-model"},
                }
            }
        }

        attempts = list(
            UpstreamRouter(cfg).iter_attempts("manual-static-model", False, "req-static-model")
        )

        self.assertEqual(len(attempts), 1)
        self.assertEqual(attempts[0].provider_model, "manual-static-model")

    def test_static_model_overrides_key_model_filter_and_preserves_key_proxy(self):
        cfg = base_config()
        cfg["routing"]["default_provider_pool"] = ["alpha"]
        cfg["providers"]["alpha"]["static_models"] = ["grok-4.2"]
        cfg["providers"]["alpha"]["keys"] = [
            {
                "key": "alpha-key",
                "proxy": "http://127.0.0.1:9000",
                "models": {"other-model": "other-model"},
            }
        ]
        cfg["providers"]["beta"]["enabled"] = False

        attempts = list(
            UpstreamRouter(cfg).iter_attempts("grok-4.2", False, "req-static-key-filter")
        )

        self.assertEqual(len(attempts), 1)
        self.assertEqual(attempts[0].provider, "alpha")
        self.assertEqual(attempts[0].key_index, 0)
        self.assertEqual(attempts[0].provider_model, "grok-4.2")
        self.assertEqual(attempts[0].proxy_url, "http://127.0.0.1:9000")

    def test_static_model_provider_is_considered_with_explicit_route(self):
        cfg = base_config()
        cfg["providers"]["alpha"]["static_models"] = ["grok-4.2"]
        cfg["models"]["routes"] = {
            "grok-4.2": {
                "providers": [{"name": "beta", "priority": 1}],
                "provider_select": "priority_failover",
            }
        }

        attempts = list(
            UpstreamRouter(cfg).iter_attempts("grok-4.2", False, "req-static-explicit-route")
        )

        self.assertIn("alpha", [attempt.provider for attempt in attempts])

    def test_model_variant_priority_precedes_key_order(self):
        cfg = base_config()
        cfg["routing"]["provider_select"] = "priority_failover"
        cfg["routing"]["default_provider_pool"] = ["alpha"]
        cfg["routing"]["max_attempts"] = 4
        cfg["providers"]["alpha"]["keys"] = ["alpha-key-a", "alpha-key-b"]
        cfg["providers"]["beta"]["enabled"] = False
        cfg["models"]["provider_model_variants"] = {
            "alpha": {
                "grok-4.3": [
                    {"model": "grok-4.3-low", "priority": 10},
                    {"model": "grok-4.3-high", "priority": 100},
                ]
            }
        }

        attempts = list(UpstreamRouter(cfg).iter_attempts("grok-4.3", False, "req-variant-keys"))

        self.assertEqual(
            [(attempt.provider_model, attempt.key_index) for attempt in attempts],
            [
                ("grok-4.3-high", 0),
                ("grok-4.3-high", 1),
                ("grok-4.3-low", 0),
                ("grok-4.3-low", 1),
            ],
        )

    def test_key_model_maps_bind_each_raw_model_to_a_supporting_key(self):
        cfg = base_config()
        cfg["routing"]["default_provider_pool"] = ["alpha"]
        cfg["routing"]["max_attempts"] = 4
        cfg["providers"]["alpha"]["keys"] = [
            {"key": "alpha-high-key", "models": {"grok-4.3": "grok-4.3-high"}},
            {"key": "alpha-low-key", "models": {"grok-4.3": "grok-4.3-low"}},
        ]
        cfg["providers"]["beta"]["enabled"] = False

        attempts = list(UpstreamRouter(cfg).iter_attempts("grok-4.3", False, "req-key-models"))

        self.assertEqual(
            [(attempt.key_index, attempt.provider_model) for attempt in attempts],
            [(0, "grok-4.3-high"), (1, "grok-4.3-low")],
        )

    def test_discovered_key_capabilities_route_only_to_supporting_key(self):
        cfg = base_config()
        cfg["routing"]["default_provider_pool"] = ["alpha"]
        cfg["providers"]["alpha"]["keys"] = ["alpha-high-key", "alpha-low-key"]
        cfg["providers"]["beta"]["enabled"] = False
        cfg["models"]["provider_model_capabilities"] = {
            "alpha": {
                "status": "ok",
                "models": ["grok-4.3-high", "grok-4.3-low"],
                "canonical_map": {
                    "grok-4.3-high": "grok-4.3-high",
                    "grok-4.3-low": "grok-4.3-low",
                },
            }
        }
        cfg["models"]["provider_key_model_capabilities"] = {
            "alpha": {
                key_fingerprint("alpha-high-key"): {
                    "status": "ok",
                    "models": ["grok-4.3-high"],
                    "canonical_map": {"grok-4.3-high": "grok-4.3-high"},
                },
                key_fingerprint("alpha-low-key"): {
                    "status": "ok",
                    "models": ["grok-4.3-low"],
                    "canonical_map": {"grok-4.3-low": "grok-4.3-low"},
                },
            }
        }

        attempts = list(UpstreamRouter(cfg).iter_attempts("grok-4.3-high", False, "req-key-caps"))

        self.assertEqual(
            [(attempt.key_index, attempt.provider_model) for attempt in attempts],
            [(0, "grok-4.3-high")],
        )

    def test_discovered_key_capabilities_split_one_canonical_across_keys(self):
        cfg = base_config()
        cfg["routing"]["default_provider_pool"] = ["alpha"]
        cfg["providers"]["alpha"]["keys"] = ["alpha-key-a", "alpha-key-b"]
        cfg["providers"]["beta"]["enabled"] = False
        cfg["models"]["provider_model_capabilities"] = {
            "alpha": {
                "status": "ok",
                "models": ["raw-a", "raw-b"],
                "canonical_map": {"shared-model": "raw-a"},
                "variant_map": {"shared-model": ["raw-a", "raw-b"]},
            }
        }
        cfg["models"]["provider_key_model_capabilities"] = {
            "alpha": {
                key_fingerprint("alpha-key-a"): {
                    "status": "ok",
                    "models": ["raw-a"],
                    "canonical_map": {"shared-model": "raw-a"},
                },
                key_fingerprint("alpha-key-b"): {
                    "status": "ok",
                    "models": ["raw-b"],
                    "canonical_map": {"shared-model": "raw-b"},
                },
            }
        }

        attempts = list(
            UpstreamRouter(cfg).iter_attempts("shared-model", False, "req-shared-canonical")
        )

        # One canonical, two keys with different raw ids: each candidate raw
        # must route ONLY to the key whose own catalog carries it.
        self.assertEqual(
            [(attempt.key_index, attempt.provider_model) for attempt in attempts],
            [(0, "raw-a"), (1, "raw-b")],
        )

    def test_manual_provider_mapping_and_paid_disable_survive_multi_key_discovery(self):
        cfg = base_config()
        cfg["routing"]["default_provider_pool"] = ["alpha"]
        cfg["routing"]["provider_select"] = "priority_failover"
        cfg["providers"]["alpha"]["keys"] = ["alpha-free-key", "alpha-paid-key"]
        cfg["providers"]["beta"]["enabled"] = False
        cfg["models"]["provider_model_map"] = {
            "alpha": {"renamed-model": "upstream-model-free"}
        }
        cfg["models"]["provider_model_disabled"] = {
            "alpha": {"upstream-model-paid": True}
        }
        cfg["models"]["provider_model_capabilities"] = {
            "alpha": {
                "status": "ok",
                "models": ["upstream-model-free", "upstream-model-paid"],
                "canonical_map": {
                    "renamed-model": "upstream-model-paid",
                    "upstream-model-free": "upstream-model-free",
                },
            }
        }
        cfg["models"]["provider_key_model_capabilities"] = {
            "alpha": {
                key_fingerprint("alpha-free-key"): {
                    "status": "ok",
                    "models": ["upstream-model-free"],
                    "canonical_map": {"upstream-model-free": "upstream-model-free"},
                },
                key_fingerprint("alpha-paid-key"): {
                    "status": "ok",
                    "models": ["upstream-model-paid"],
                    "canonical_map": {"renamed-model": "upstream-model-paid"},
                },
            }
        }

        attempts = list(
            UpstreamRouter(cfg).iter_attempts(
                "renamed-model", False, "req-manual-map-multi-key"
            )
        )

        self.assertEqual(
            [(attempt.key_index, attempt.provider_model) for attempt in attempts],
            [(0, "upstream-model-free")],
        )

    def test_disabled_raw_model_does_not_disable_same_named_manual_alias(self):
        cfg = base_config()
        cfg["routing"]["default_provider_pool"] = ["alpha"]
        cfg["routing"]["provider_select"] = "priority_failover"
        cfg["providers"]["alpha"]["keys"] = ["alpha-key-a", "alpha-key-b"]
        cfg["providers"]["beta"]["enabled"] = False
        cfg["models"]["provider_model_map"] = {
            "alpha": {"deepseek-v4-flash": "deepseek-v4-flash-free"}
        }
        cfg["models"]["provider_model_disabled"] = {
            "alpha": {"deepseek-v4-flash": True}
        }
        cfg["models"]["provider_model_capabilities"] = {
            "alpha": {
                "status": "ok",
                "models": ["deepseek-v4-flash", "deepseek-v4-flash-free"],
                "canonical_map": {
                    "deepseek-v4-flash": "deepseek-v4-flash",
                    "deepseek-v4-flash-free": "deepseek-v4-flash-free",
                },
            }
        }
        cfg["models"]["provider_key_model_capabilities"] = {
            "alpha": {
                key_fingerprint(key): {
                    "status": "ok",
                    "models": ["deepseek-v4-flash", "deepseek-v4-flash-free"],
                    "canonical_map": {
                        "deepseek-v4-flash": "deepseek-v4-flash",
                        "deepseek-v4-flash-free": "deepseek-v4-flash-free",
                    },
                }
                for key in cfg["providers"]["alpha"]["keys"]
            }
        }

        attempts = list(
            UpstreamRouter(cfg).iter_attempts(
                "deepseek-v4-flash", False, "req-conflicting-model-identities"
            )
        )

        self.assertEqual(
            [(attempt.key_index, attempt.provider_model) for attempt in attempts],
            [
                (0, "deepseek-v4-flash-free"),
                (1, "deepseek-v4-flash-free"),
            ],
        )

    def test_same_key_routes_same_named_manual_alias_to_free_raw_model(self):
        cfg = base_config()
        cfg["routing"]["default_provider_pool"] = ["alpha"]
        cfg["routing"]["provider_select"] = "priority_failover"
        cfg["providers"]["alpha"]["keys"] = ["alpha-key"]
        cfg["providers"]["beta"]["enabled"] = False
        cfg["models"]["provider_model_map"] = {
            "alpha": {"deepseek-v4-flash": "deepseek-v4-flash-free"}
        }
        cfg["models"]["provider_model_disabled"] = {
            "alpha": {"deepseek-v4-flash": True}
        }
        capability = {
            "status": "ok",
            "models": ["deepseek-v4-flash", "deepseek-v4-flash-free"],
            "canonical_map": {
                "deepseek-v4-flash": "deepseek-v4-flash",
                "deepseek-v4-flash-free": "deepseek-v4-flash-free",
            },
        }
        cfg["models"]["provider_model_capabilities"] = {"alpha": capability}
        cfg["models"]["provider_key_model_capabilities"] = {
            "alpha": {key_fingerprint("alpha-key"): capability}
        }

        attempts = list(
            UpstreamRouter(cfg).iter_attempts(
                "deepseek-v4-flash", False, "req-single-key-conflicting-models"
            )
        )

        self.assertEqual(
            [(attempt.key_index, attempt.provider_model) for attempt in attempts],
            [(0, "deepseek-v4-flash-free")],
        )

    def test_same_named_manual_alias_routes_without_discovery_capabilities(self):
        cfg = base_config()
        cfg["routing"]["default_provider_pool"] = ["alpha", "beta"]
        cfg["routing"]["provider_select"] = "priority_failover"
        cfg["providers"]["alpha"]["keys"] = ["alpha-key"]
        cfg["providers"]["alpha"]["priority"] = 100
        cfg["providers"]["beta"]["enabled"] = True
        cfg["providers"]["beta"]["keys"] = ["beta-key"]
        cfg["providers"]["beta"]["priority"] = 90
        cfg["models"]["provider_model_map"] = {
            "alpha": {"deepseek-v4-flash": "deepseek-v4-flash-free"},
            "beta": {"deepseek-v4-flash": "deepseek-v4-flash"},
        }
        cfg["models"]["provider_model_disabled"] = {
            "alpha": {"deepseek-v4-flash": True}
        }
        cfg["models"]["provider_model_capabilities"] = {}
        cfg["models"]["provider_key_model_capabilities"] = {}

        attempts = list(
            UpstreamRouter(cfg).iter_attempts(
                "deepseek-v4-flash", False, "req-no-discovery-conflicting-models"
            )
        )

        self.assertEqual(
            [
                (attempt.provider, attempt.key_index, attempt.provider_model)
                for attempt in attempts
            ],
            [
                ("alpha", 0, "deepseek-v4-flash-free"),
                ("beta", 0, "deepseek-v4-flash"),
            ],
        )

    def test_explicit_route_keeps_same_named_manual_alias_routable(self):
        cfg = base_config()
        cfg["routing"]["provider_select"] = "priority_failover"
        cfg["providers"]["alpha"]["keys"] = ["alpha-key"]
        cfg["models"]["routes"] = {
            "deepseek-v4-flash": {
                "providers": [{"name": "alpha", "priority": 100}],
                "provider_select": "priority_failover",
            }
        }
        cfg["models"]["provider_model_map"] = {
            "alpha": {"deepseek-v4-flash": "deepseek-v4-flash-free"}
        }
        cfg["models"]["provider_model_disabled"] = {
            "alpha": {"deepseek-v4-flash": True}
        }
        cfg["models"]["provider_model_capabilities"] = {
            "alpha": {
                "status": "ok",
                "models": ["deepseek-v4-flash", "deepseek-v4-flash-free"],
                "canonical_map": {
                    "deepseek-v4-flash": "deepseek-v4-flash",
                    "deepseek-v4-flash-free": "deepseek-v4-flash-free",
                },
            }
        }
        cfg["models"]["provider_key_model_capabilities"] = {
            "alpha": {
                key_fingerprint("alpha-key"): {
                    "status": "ok",
                    "models": ["deepseek-v4-flash", "deepseek-v4-flash-free"],
                    "canonical_map": {
                        "deepseek-v4-flash": "deepseek-v4-flash",
                        "deepseek-v4-flash-free": "deepseek-v4-flash-free",
                    },
                }
            }
        }

        attempts = list(
            UpstreamRouter(cfg).iter_attempts(
                "deepseek-v4-flash", False, "req-explicit-conflicting-identities"
            )
        )

        self.assertEqual(
            [attempt.provider_model for attempt in attempts],
            ["deepseek-v4-flash-free"],
        )

    def test_routing_trace_records_rejected_and_selected_key_candidates(self):
        cfg = base_config()
        cfg["routing"]["default_provider_pool"] = ["alpha"]
        cfg["providers"]["alpha"]["keys"] = [
            {"key": "alpha-other-key", "models": {"other": "other"}},
            {"key": "alpha-target-key", "models": {"target": "target-raw"}},
        ]
        cfg["providers"]["beta"]["enabled"] = False
        trace = RoutingTrace()

        attempts = list(
            UpstreamRouter(cfg).iter_attempts(
                "target",
                False,
                "req-trace",
                routing_trace=trace,
            )
        )

        self.assertEqual([(attempt.key_index, attempt.provider_model) for attempt in attempts], [(1, "target-raw")])
        events = trace.snapshot()
        self.assertTrue(any(event["code"] == "model_unsupported_by_key" and event["key_index"] == 0 for event in events))
        self.assertTrue(any(event["code"] == "selected" and event["key_index"] == 1 for event in events))
        self.assertNotIn("alpha-target-key", str(events))

    def test_key_proxy_with_empty_model_filter_remains_routable(self):
        cfg = base_config()
        cfg["routing"]["default_provider_pool"] = ["alpha"]
        cfg["providers"]["alpha"]["keys"] = [
            {
                "key": "alpha-key",
                "proxy": "http://127.0.0.1:9000",
                "models": {},
            }
        ]
        cfg["providers"]["beta"]["enabled"] = False

        attempts = list(
            UpstreamRouter(cfg).iter_attempts(
                "agnes-2.0-flash", False, "req-key-proxy-empty-models"
            )
        )

        self.assertEqual(len(attempts), 1)
        self.assertEqual(attempts[0].provider, "alpha")
        self.assertEqual(attempts[0].provider_model, "agnes-2.0-flash")
        self.assertEqual(attempts[0].proxy_url, "http://127.0.0.1:9000")

    def test_rejected_key_candidate_is_traced_only_once(self):
        cfg = base_config()
        cfg["routing"]["default_provider_pool"] = ["alpha"]
        cfg["routing"]["max_attempts"] = 6
        cfg["providers"]["alpha"]["keys"] = [
            {"key": "alpha-key", "models": {"other-model": "other-model"}}
        ]
        cfg["providers"]["beta"]["enabled"] = False
        trace = RoutingTrace()

        attempts = list(
            UpstreamRouter(cfg).iter_attempts(
                "agnes-2.0-flash",
                False,
                "req-rejected-key-once",
                routing_trace=trace,
            )
        )

        self.assertEqual(attempts, [])
        rejected = [
            event
            for event in trace.snapshot()
            if event["code"] == "model_unsupported_by_key"
        ]
        self.assertEqual(len(rejected), 1)

    def test_iter_attempts_does_not_repeat_same_provider_key_format_in_one_request(self):
        cfg = base_config()
        cfg["routing"]["default_provider_pool"] = ["alpha", "beta"]
        cfg["routing"]["max_attempts"] = 6
        cfg["providers"]["beta"]["keys"] = ["beta-key-1"]
        router = UpstreamRouter(cfg)

        attempts = list(router.iter_attempts("any-model", False, "req-no-duplicate-candidate"))

        self.assertEqual([a.provider for a in attempts], ["alpha", "beta"])
        self.assertEqual(
            [(a.provider, a.key_index, a.upstream_format) for a in attempts],
            [("alpha", 0, "chat_completions"), ("beta", 0, "chat_completions")],
        )

    def test_iter_attempts_allows_same_provider_with_different_keys(self):
        cfg = base_config()
        cfg["routing"]["default_provider_pool"] = ["beta"]
        cfg["routing"]["max_attempts"] = 4
        cfg["providers"]["alpha"]["enabled"] = False
        router = UpstreamRouter(cfg)

        attempts = list(router.iter_attempts("any-model", False, "req-multi-key"))

        self.assertEqual([a.provider for a in attempts], ["beta", "beta"])
        self.assertEqual([a.key_index for a in attempts], [0, 1])

    def test_request_local_fallback_uses_next_key_without_global_rotation(self):
        cfg = base_config()
        cfg["routing"]["provider_select"] = "priority_failover"
        cfg["routing"]["default_provider_pool"] = ["beta"]
        cfg["routing"]["max_attempts"] = 2
        cfg["providers"]["alpha"]["enabled"] = False
        router = UpstreamRouter(cfg)

        attempts = router.iter_attempts("any-model", False, "req-local-fallback")
        first = next(attempts)
        second = next(attempts)
        next_request_first = next(router.iter_attempts("any-model", False, "req-after-local-fallback"))

        self.assertEqual(first.key_index, 0)
        self.assertEqual(second.key_index, 1)
        self.assertEqual(next_request_first.key_index, 0)

    def test_allowed_providers_pins_attempts_and_fails_closed(self):
        cfg = base_config()
        router = UpstreamRouter(cfg)

        open_providers = {
            a.provider for a in router.iter_attempts("any-model", False, "req-open")
        }
        self.assertIn("alpha", open_providers)
        self.assertIn("beta", open_providers)

        pinned = list(
            router.iter_attempts(
                "any-model", False, "req-pinned", allowed_providers={"alpha"},
            )
        )
        self.assertTrue(pinned, "the allowed provider still gets candidates")
        self.assertEqual({a.provider for a in pinned}, {"alpha"})

        # The pinned provider has no usable key: fail closed. The unrestricted
        # beta provider must NOT take over (that is the whole point of a
        # provider-scoped client key).
        blocked_cfg = base_config()
        blocked_cfg["providers"]["alpha"]["keys"] = []
        blocked = UpstreamRouter(blocked_cfg)
        self.assertEqual(
            list(
                blocked.iter_attempts(
                    "any-model", False, "req-no-key", allowed_providers={"alpha"},
                )
            ),
            [],
        )
        self.assertEqual(
            list(
                router.iter_attempts(
                    "any-model", False, "req-unknown", allowed_providers={"omega"},
                )
            ),
            [],
        )

    def test_allowed_providers_none_preserves_default_routing(self):
        # Regression guard: the client-key scope filter must be completely
        # inert for every unscoped request. Fix the provider order so the
        # candidate streams can be compared exactly, not just as a set.
        cfg = base_config()
        cfg["routing"]["provider_select"] = "priority_failover"
        cfg["routing"]["default_provider_pool"] = ["alpha", "beta"]
        cfg["providers"]["alpha"]["priority"] = 1
        cfg["providers"]["beta"]["priority"] = 2
        router = UpstreamRouter(cfg)

        def stream(request_id, **kwargs):
            return [
                (a.provider, a.key_index, a.provider_model, a.upstream_format)
                for a in router.iter_attempts("any-model", False, request_id, **kwargs)
            ]

        default_stream = stream("req-default")
        none_stream = stream("req-none", allowed_providers=None)
        self.assertEqual(none_stream, default_stream)
        self.assertEqual(
            {item[0] for item in default_stream},
            {"alpha", "beta"},
            "unscoped routing must still consider both providers",
        )

    def test_attempts_include_upstream_format_and_format_specific_url(self):
        cfg = base_config()
        cfg["routing"]["default_provider_pool"] = ["alpha", "beta"]
        cfg["providers"]["alpha"]["formats"] = {
            "chat_completions": {"enabled": False, "path": "/v1/chat/completions"},
            "responses": {"enabled": True, "path": "/v1/responses"},
            "anthropic_messages": {"enabled": False, "path": "/v1/messages"},
        }
        cfg["providers"]["beta"]["formats"] = {
            "chat_completions": {"enabled": True, "path": "/chat"},
            "responses": {"enabled": False, "path": "/v1/responses"},
            "anthropic_messages": {"enabled": False, "path": "/v1/messages"},
        }
        router = UpstreamRouter(cfg)

        attempts = list(
            router.iter_attempts(
                "any-model",
                False,
                "req-3",
                client_format="responses",
                allowed_upstream_formats=["responses", "chat_completions"],
            )
        )

        self.assertEqual(attempts[0].provider, "alpha")
        self.assertEqual(attempts[0].upstream_format, "responses")
        self.assertEqual(attempts[0].url, "https://alpha.example/v1/responses")
        self.assertEqual(attempts[1].provider, "beta")
        self.assertEqual(attempts[1].upstream_format, "chat_completions")
        self.assertEqual(attempts[1].url, "https://beta.example/chat")

    def test_format_filter_blocks_unavailable_upstream_formats(self):
        cfg = base_config()
        cfg["routing"]["default_provider_pool"] = ["alpha", "beta"]
        router = UpstreamRouter(cfg)

        attempts = list(
            router.iter_attempts(
                "any-model",
                False,
                "req-4",
                client_format="responses",
                allowed_upstream_formats=["responses"],
            )
        )

        self.assertEqual(attempts, [])

    def test_router_prefers_native_format_before_fallback(self):
        cfg = base_config()
        cfg["routing"]["default_provider_pool"] = ["beta", "alpha"]
        cfg["providers"]["alpha"]["formats"] = {
            "chat_completions": {"enabled": False, "path": "/v1/chat/completions"},
            "responses": {"enabled": True, "path": "/v1/responses"},
            "anthropic_messages": {"enabled": False, "path": "/v1/messages"},
        }
        cfg["providers"]["beta"]["formats"] = {
            "chat_completions": {"enabled": True, "path": "/chat"},
            "responses": {"enabled": False, "path": "/v1/responses"},
            "anthropic_messages": {"enabled": False, "path": "/v1/messages"},
        }
        router = UpstreamRouter(cfg)

        attempts = list(
            router.iter_attempts(
                "any-model",
                False,
                "req-5",
                client_format="responses",
                allowed_upstream_formats=["responses", "chat_completions"],
            )
        )

        self.assertEqual(attempts[0].provider, "alpha")
        self.assertEqual(attempts[0].upstream_format, "responses")
        self.assertEqual(attempts[1].provider, "beta")
        self.assertEqual(attempts[1].upstream_format, "chat_completions")

    def _native_fallback_cfg(self, *, alpha_native, beta_fallback, alpha_prio, beta_prio, format_preference="priority_first"):
        cfg = base_config()
        cfg["routing"]["provider_select"] = "priority_failover"
        cfg["routing"]["default_provider_pool"] = ["alpha", "beta"]
        cfg["routing"]["format_preference"] = format_preference
        cfg["routing"]["max_attempts"] = 4
        cfg["providers"]["alpha"]["priority"] = alpha_prio
        cfg["providers"]["beta"]["priority"] = beta_prio
        cfg["providers"]["alpha"]["formats"] = {
            "chat_completions": {"enabled": alpha_native == "chat", "path": "/v1/chat/completions"},
            "responses": {"enabled": alpha_native == "responses", "path": "/v1/responses"},
            "anthropic_messages": {"enabled": False, "path": "/v1/messages"},
        }
        cfg["providers"]["beta"]["formats"] = {
            "chat_completions": {"enabled": beta_fallback == "chat", "path": "/v1/chat/completions"},
            "responses": {"enabled": beta_fallback == "responses", "path": "/v1/responses"},
            "anthropic_messages": {"enabled": False, "path": "/v1/messages"},
        }
        return cfg

    def test_priority_first_lets_high_priority_fallback_beat_low_priority_native(self):
        # client requests responses. alpha is native (responses, prio 10),
        # beta is fallback (chat_completions, prio 80). Under priority_first
        # the high-priority fallback beta must come BEFORE the low-priority
        # native alpha, even though alpha matches the client format natively.
        cfg = self._native_fallback_cfg(
            alpha_native="responses", beta_fallback="chat", alpha_prio=10, beta_prio=80,
        )
        router = UpstreamRouter(cfg)
        attempts = list(
            router.iter_attempts(
                "any-model", False, "req-prio-first",
                client_format="responses",
                allowed_upstream_formats=["responses", "chat_completions"],
            )
        )
        # beta has 2 keys in base_config, so it occupies the first two attempts
        # (priority_failover expands by key count), then alpha.
        self.assertEqual([a.provider for a in attempts[:3]], ["beta", "beta", "alpha"])
        self.assertEqual(attempts[0].upstream_format, "chat_completions")
        self.assertEqual(attempts[2].upstream_format, "responses")

    def test_priority_first_native_is_tiebreaker_at_equal_priority(self):
        # Equal priority: native (alpha, responses) beats fallback (beta, chat).
        cfg = self._native_fallback_cfg(
            alpha_native="responses", beta_fallback="chat", alpha_prio=50, beta_prio=50,
        )
        router = UpstreamRouter(cfg)
        attempts = list(
            router.iter_attempts(
                "any-model", False, "req-tie",
                client_format="responses",
                allowed_upstream_formats=["responses", "chat_completions"],
            )
        )
        self.assertEqual([a.provider for a in attempts[:3]], ["alpha", "beta", "beta"])
        self.assertEqual(attempts[0].upstream_format, "responses")

    def test_native_first_setting_preserves_legacy_grouping(self):
        # With format_preference=native_first, all native precede all fallback
        # regardless of priority (legacy behavior).
        cfg = self._native_fallback_cfg(
            alpha_native="responses", beta_fallback="chat", alpha_prio=10, beta_prio=80,
            format_preference="native_first",
        )
        router = UpstreamRouter(cfg)
        attempts = list(
            router.iter_attempts(
                "any-model", False, "req-native-first",
                client_format="responses",
                allowed_upstream_formats=["responses", "chat_completions"],
            )
        )
        # alpha (native responses, prio 10) comes before beta (fallback, prio 80).
        self.assertEqual([a.provider for a in attempts[:3]], ["alpha", "beta", "beta"])
        self.assertEqual(attempts[0].upstream_format, "responses")
        self.assertEqual(attempts[1].upstream_format, "chat_completions")

    def test_priority_first_retries_other_formats_for_same_high_priority_provider(self):
        cfg = base_config()
        cfg["routing"].update({
            "provider_select": "priority_failover",
            "default_provider_pool": ["alpha", "beta"],
            "format_preference": "priority_first",
        })
        cfg["providers"]["alpha"]["priority"] = 80
        cfg["providers"]["alpha"]["formats"] = {
            "chat_completions": {"enabled": True, "path": "/v1/chat/completions"},
            "responses": {"enabled": True, "path": "/v1/responses"},
            "anthropic_messages": {"enabled": False, "path": "/v1/messages"},
        }
        cfg["providers"]["beta"]["priority"] = 70
        cfg["providers"]["beta"]["keys"] = ["beta-key-1"]
        cfg["providers"]["beta"]["formats"] = {
            "chat_completions": {"enabled": False, "path": "/v1/chat/completions"},
            "responses": {"enabled": True, "path": "/v1/responses"},
            "anthropic_messages": {"enabled": False, "path": "/v1/messages"},
        }

        attempts = list(
            UpstreamRouter(cfg).iter_attempts(
                "any-model",
                False,
                "req-multi-format-priority",
                client_format="responses",
                allowed_upstream_formats=["responses", "chat_completions"],
            )
        )

        self.assertEqual(
            [(a.provider, a.upstream_format) for a in attempts],
            [
                ("alpha", "responses"),
                ("alpha", "chat_completions"),
                ("beta", "responses"),
            ],
        )
        self.assertEqual(attempts[0].url, "https://alpha.example/v1/responses")
        self.assertEqual(attempts[1].url, "https://alpha.example/v1/chat/completions")

    def test_native_first_keeps_all_native_candidates_before_same_provider_fallback(self):
        cfg = base_config()
        cfg["routing"].update({
            "provider_select": "priority_failover",
            "default_provider_pool": ["alpha", "beta"],
            "format_preference": "native_first",
        })
        cfg["providers"]["alpha"]["priority"] = 80
        cfg["providers"]["alpha"]["formats"] = {
            "chat_completions": {"enabled": True, "path": "/v1/chat/completions"},
            "responses": {"enabled": True, "path": "/v1/responses"},
            "anthropic_messages": {"enabled": False, "path": "/v1/messages"},
        }
        cfg["providers"]["beta"]["priority"] = 70
        cfg["providers"]["beta"]["keys"] = ["beta-key-1"]
        cfg["providers"]["beta"]["formats"] = {
            "chat_completions": {"enabled": False, "path": "/v1/chat/completions"},
            "responses": {"enabled": True, "path": "/v1/responses"},
            "anthropic_messages": {"enabled": False, "path": "/v1/messages"},
        }

        attempts = list(
            UpstreamRouter(cfg).iter_attempts(
                "any-model",
                False,
                "req-multi-format-native",
                client_format="responses",
                allowed_upstream_formats=["responses", "chat_completions"],
            )
        )

        self.assertEqual(
            [(a.provider, a.upstream_format) for a in attempts],
            [
                ("alpha", "responses"),
                ("beta", "responses"),
                ("alpha", "chat_completions"),
            ],
        )

    def test_attempt_proxy_priority_key_provider_global(self):
        cfg = base_config()
        cfg["routing"]["default_provider_pool"] = ["alpha"]
        cfg["proxy"] = "http://127.0.0.1:7000"
        cfg["providers"]["alpha"]["proxy"] = "http://127.0.0.1:8000"
        cfg["providers"]["alpha"]["keys"] = [
            {"key": "alpha-key", "proxy": "http://127.0.0.1:9000"},
        ]
        router = UpstreamRouter(cfg)

        attempts = list(router.iter_attempts("any-model", False, "req-proxy-key"))

        self.assertEqual(attempts[0].key, "alpha-key")
        self.assertEqual(attempts[0].headers["Authorization"], "Bearer alpha-key")
        self.assertEqual(attempts[0].proxy_url, "http://127.0.0.1:9000")

    def test_attempt_proxy_falls_back_to_provider_then_global(self):
        cfg = base_config()
        cfg["routing"]["default_provider_pool"] = ["alpha"]
        cfg["proxy"] = "http://127.0.0.1:7000"
        cfg["providers"]["alpha"]["proxy"] = "http://127.0.0.1:8000"
        router = UpstreamRouter(cfg)

        provider_attempt = list(router.iter_attempts("any-model", False, "req-proxy-provider"))[0]
        self.assertEqual(provider_attempt.proxy_url, "http://127.0.0.1:8000")

        cfg["providers"]["alpha"]["proxy"] = {}
        router = UpstreamRouter(cfg)
        global_attempt = list(router.iter_attempts("any-model", False, "req-proxy-global"))[0]
        self.assertEqual(global_attempt.proxy_url, "http://127.0.0.1:7000")

    def test_attempt_proxy_bypassed_for_internal_upstream(self):
        # key/provider/global proxy all exist, but the upstream is a
        # docker-internal single-label host that public-egress proxies cannot
        # reach (502) — traffic must go direct instead.
        cfg = base_config()
        cfg["routing"]["default_provider_pool"] = ["alpha"]
        cfg["proxy"] = "http://127.0.0.1:7000"
        cfg["providers"]["alpha"]["base_url"] = "http://opencode2api-opencode2api-1:9090/v1"
        cfg["providers"]["alpha"]["proxy"] = "http://proxy-pool-manager:8002"
        cfg["providers"]["alpha"]["keys"] = [
            {"key": "alpha-key", "proxy": "http://proxy-pool-manager:8002"},
        ]
        router = UpstreamRouter(cfg)

        attempts = list(router.iter_attempts("any-model", False, "req-proxy-internal"))

        self.assertEqual(attempts[0].key, "alpha-key")
        self.assertIsNone(attempts[0].proxy_url)

    def test_default_pool_includes_enabled_providers_not_listed_in_stale_pool(self):
        cfg = base_config()
        cfg["routing"]["default_provider_pool"] = ["alpha"]
        cfg["providers"]["gamma"] = {
            "base_url": "https://gamma.example",
            "keys": ["gamma-key"],
            "enabled": True,
            "formats": {
                "chat_completions": {"enabled": False, "path": "/v1/chat/completions"},
                "responses": {"enabled": True, "path": "/v1/responses"},
                "anthropic_messages": {"enabled": False, "path": "/v1/messages"},
            },
        }
        router = UpstreamRouter(cfg)

        attempts = list(
            router.iter_attempts(
                "any-model",
                False,
                "req-6",
                client_format="responses",
                allowed_upstream_formats=["responses"],
            )
        )

        self.assertEqual([a.provider for a in attempts], ["gamma"])

    def test_aux_endpoints_use_declared_provider_format_paths(self):
        cfg = base_config()
        cfg["providers"]["alpha"]["formats"] = {
            "chat_completions": {"enabled": True, "path": "/v1/chat/completions"},
            "embeddings": {"enabled": True, "path": "/v2/embed"},
            "rerank": {"enabled": True, "path": "/v2/rerank"},
        }
        router = UpstreamRouter(cfg)

        embeddings = list(
            router.iter_attempts(
                "any-model",
                False,
                "req-aux-embed",
                client_format="embeddings",
                allowed_upstream_formats=["embeddings", "chat_completions"],
            )
        )
        self.assertEqual(embeddings[0].provider, "alpha")
        self.assertEqual(embeddings[0].upstream_format, "embeddings")
        self.assertEqual(embeddings[0].url, "https://alpha.example/v2/embed")

        rerank = list(
            router.iter_attempts(
                "any-model",
                False,
                "req-aux-rerank",
                client_format="rerank",
                allowed_upstream_formats=["rerank", "chat_completions"],
            )
        )
        self.assertEqual(rerank[0].upstream_format, "rerank")
        self.assertEqual(rerank[0].url, "https://alpha.example/v2/rerank")

    def test_aux_endpoints_fall_back_to_chat_only_providers(self):
        cfg = base_config()
        # No provider declares embeddings; chat-only providers must still serve
        # the auxiliary endpoint at its conventional path.
        router = UpstreamRouter(cfg)

        attempts = list(
            router.iter_attempts(
                "any-model",
                False,
                "req-aux-fallback",
                client_format="embeddings",
                allowed_upstream_formats=["embeddings", "chat_completions"],
            )
        )

        self.assertTrue(attempts)
        self.assertEqual(attempts[0].upstream_format, "chat_completions")
        self.assertTrue(attempts[0].url.endswith("/v1/chat/completions"))

    def test_explicit_model_route_appends_discovered_supporting_providers(self):
        cfg = base_config()
        cfg["providers"]["gamma"] = {
            "base_url": "https://gamma.example",
            "keys": ["gamma-key"],
            "enabled": True,
            "formats": {
                "chat_completions": {"enabled": False, "path": "/v1/chat/completions"},
                "responses": {"enabled": True, "path": "/v1/responses"},
                "anthropic_messages": {"enabled": False, "path": "/v1/messages"},
            },
        }
        cfg["models"]["routes"] = {"any-model": {"providers": ["alpha"]}}
        cfg["models"]["provider_model_capabilities"] = {
            "gamma": {
                "status": "ok",
                "models": ["any-model"],
                "canonical_map": {"any-model": "any-model"},
            }
        }
        router = UpstreamRouter(cfg)

        attempts = list(
            router.iter_attempts(
                "any-model",
                False,
                "req-7",
                client_format="responses",
                allowed_upstream_formats=["responses"],
            )
        )

        self.assertEqual([a.provider for a in attempts], ["gamma"])

    def test_explicit_model_route_is_authoritative_over_incomplete_discovery(self):
        cfg = base_config()
        cfg["routing"]["provider_select"] = "priority_failover"
        cfg["routing"]["default_provider_pool"] = ["alpha", "beta"]
        cfg["providers"]["alpha"]["priority"] = 100
        cfg["providers"]["beta"]["priority"] = 1
        cfg["models"]["routes"] = {
            "target-model": {
                "providers": [{"name": "alpha", "priority": 200}],
                "provider_select": "priority_failover",
            }
        }
        cfg["models"]["provider_model_capabilities"] = {
            "alpha": {
                "status": "ok",
                "models": ["different-model"],
                "canonical_map": {"different-model": "different-model"},
            },
            "beta": {
                "status": "ok",
                "models": ["target-model"],
                "canonical_map": {"target-model": "target-model"},
            },
        }
        router = UpstreamRouter(cfg)

        attempts = list(router.iter_attempts("target-model", False, "req-explicit-authoritative"))

        self.assertTrue(attempts)
        self.assertEqual(attempts[0].provider, "alpha")
    def test_explicit_model_route_does_not_append_unknown_capability_providers(self):
        cfg = base_config()
        cfg["providers"]["gamma"] = {
            "base_url": "https://gamma.example",
            "keys": ["gamma-key"],
            "enabled": True,
            "formats": {
                "chat_completions": {"enabled": False, "path": "/v1/chat/completions"},
                "responses": {"enabled": True, "path": "/v1/responses"},
                "anthropic_messages": {"enabled": False, "path": "/v1/messages"},
            },
        }
        cfg["models"]["routes"] = {"any-model": {"providers": ["alpha"]}}
        router = UpstreamRouter(cfg)

        attempts = list(
            router.iter_attempts(
                "any-model",
                False,
                "req-7b",
                client_format="responses",
                allowed_upstream_formats=["responses"],
            )
        )

        self.assertEqual(attempts, [])

    def test_stale_provider_model_map_for_missing_provider_does_not_filter_pool(self):
        cfg = base_config()
        cfg["routing"]["default_provider_pool"] = ["alpha", "missing-provider", "beta"]
        cfg["models"]["provider_model_map"] = {
            "missing-provider": {"canonical-model": "real-model"},
        }
        router = UpstreamRouter(cfg)

        attempts = list(router.iter_attempts("canonical-model", False, "req-8"))

        self.assertEqual([a.provider for a in attempts], ["alpha", "beta", "beta"])

    def test_provider_model_map_does_not_hide_new_unknown_provider(self):
        cfg = base_config()
        cfg["routing"]["default_provider_pool"] = ["beta", "gamma"]
        cfg["routing"]["max_attempts"] = 3
        cfg["providers"]["alpha"]["enabled"] = False
        cfg["providers"]["gamma"] = {
            "base_url": "https://gamma.example",
            "keys": ["gamma-key"],
            "enabled": True,
        }
        cfg["models"]["provider_model_map"] = {
            "beta": {"deepseek-v4-flash": "beta-deepseek-v4-flash"},
        }
        router = UpstreamRouter(cfg)

        attempts = list(router.iter_attempts("deepseek-v4-flash", False, "req-new-provider"))

        self.assertEqual([a.provider for a in attempts], ["beta", "gamma", "beta"])
        self.assertEqual(attempts[0].provider_model, "beta-deepseek-v4-flash")
        self.assertEqual(attempts[1].provider_model, "deepseek-v4-flash")

    def test_auto_provider_capabilities_filter_to_supporting_provider(self):
        cfg = base_config()
        cfg["routing"]["default_provider_pool"] = ["alpha", "beta"]
        cfg["models"]["provider_model_capabilities"] = {
            "alpha": {
                "status": "ok",
                "models": ["deepseek-v4-flash"],
                "canonical_map": {"deepseek-v4-flash": "deepseek-v4-flash"},
            },
            "beta": {
                "status": "ok",
                "models": ["gpt-5.5"],
                "canonical_map": {"gpt-5.5": "gpt-5.5"},
            },
        }
        router = UpstreamRouter(cfg)

        attempts = list(router.iter_attempts("deepseek-v4-flash", False, "req-9"))

        self.assertEqual([a.provider for a in attempts], ["alpha"])
        self.assertTrue(all(a.provider_model == "deepseek-v4-flash" for a in attempts))

    def test_partial_capabilities_do_not_route_target_model_to_unknown_or_mismatched_providers(self):
        cfg = base_config()
        cfg["routing"]["default_provider_pool"] = ["rawchat", "gamma", "alpha"]
        cfg["routing"]["max_attempts"] = 4
        cfg["providers"]["gamma"] = {
            "base_url": "https://gamma.example",
            "keys": ["gamma-key"],
            "enabled": True,
        }
        cfg["models"]["assume_supports_unknown_models"] = True
        cfg["models"]["provider_model_capabilities"] = {
            "rawchat": {
                "status": "ok",
                "models": ["gpt-5.5"],
                "canonical_map": {"gpt-5.5": "gpt-5.5"},
            },
            "alpha": {
                "status": "ok",
                "models": ["deepseek-v4-flash"],
                "canonical_map": {"deepseek-v4-flash": "deepseek-v4-flash"},
            },
        }
        router = UpstreamRouter(cfg)

        attempts = list(router.iter_attempts("deepseek-v4-flash", False, "req-partial-caps"))

        self.assertEqual([a.provider for a in attempts], ["alpha"])

    def test_provider_can_explicitly_allow_unknown_model_after_capability_filter_is_active(self):
        cfg = base_config()
        cfg["routing"]["default_provider_pool"] = ["gamma", "alpha"]
        cfg["providers"]["gamma"] = {
            "base_url": "https://gamma.example",
            "keys": ["gamma-key"],
            "enabled": True,
            "assume_supports_unknown_models": True,
        }
        cfg["models"]["provider_model_capabilities"] = {
            "alpha": {
                "status": "ok",
                "models": ["deepseek-v4-flash"],
                "canonical_map": {"deepseek-v4-flash": "deepseek-v4-flash"},
            },
        }
        router = UpstreamRouter(cfg)

        attempts = list(router.iter_attempts("deepseek-v4-flash", False, "req-explicit-unknown"))

        self.assertEqual([a.provider for a in attempts], ["gamma", "alpha"])

    def test_auto_provider_capabilities_use_provider_model_name(self):
        cfg = base_config()
        cfg["routing"]["default_provider_pool"] = ["alpha", "beta"]
        cfg["models"]["provider_model_capabilities"] = {
            "alpha": {
                "status": "ok",
                "models": ["gpt-5.5"],
                "canonical_map": {"gpt-5.5": "gpt-5.5"},
            },
            "beta": {
                "status": "ok",
                "models": ["vendor/gpt-5.5"],
                "canonical_map": {"gpt-5.5": "vendor/gpt-5.5"},
            },
        }
        router = UpstreamRouter(cfg)

        attempts = list(router.iter_attempts("gpt-5.5", False, "req-10"))

        self.assertEqual([a.provider for a in attempts], ["alpha", "beta", "beta"])
        self.assertEqual(attempts[1].provider_model, "vendor/gpt-5.5")

    def test_manual_provider_model_map_overrides_auto_capabilities(self):
        cfg = base_config()
        cfg["routing"]["default_provider_pool"] = ["alpha", "beta"]
        cfg["models"]["provider_model_map"] = {
            "beta": {"deepseek-v4-flash": "manual-beta-model"},
        }
        cfg["models"]["provider_model_capabilities"] = {
            "alpha": {
                "status": "ok",
                "models": ["deepseek-v4-flash"],
                "canonical_map": {"deepseek-v4-flash": "deepseek-v4-flash"},
            },
            "beta": {
                "status": "ok",
                "models": ["gpt-5.5"],
                "canonical_map": {"gpt-5.5": "gpt-5.5"},
            },
        }
        router = UpstreamRouter(cfg)

        attempts = list(router.iter_attempts("deepseek-v4-flash", False, "req-11"))

        self.assertEqual([a.provider for a in attempts], ["alpha", "beta", "beta"])
        beta_attempts = [a for a in attempts if a.provider == "beta"]
        self.assertTrue(all(a.provider_model == "manual-beta-model" for a in beta_attempts))

    def test_provider_model_disabled_excludes_provider_for_that_model(self):
        cfg = base_config()
        cfg["routing"]["default_provider_pool"] = ["alpha", "beta"]
        cfg["models"]["provider_model_capabilities"] = {
            "alpha": {
                "status": "ok",
                "models": ["deepseek-v4-flash"],
                "canonical_map": {"deepseek-v4-flash": "deepseek-v4-flash"},
            },
            "beta": {
                "status": "ok",
                "models": ["vendor/deepseek-v4-flash"],
                "canonical_map": {"deepseek-v4-flash": "vendor/deepseek-v4-flash"},
            },
        }
        cfg["models"]["provider_model_disabled"] = {"alpha": {"deepseek-v4-flash": True}}
        router = UpstreamRouter(cfg)

        attempts = list(router.iter_attempts("deepseek-v4-flash", False, "req-disabled-model"))

        self.assertTrue(attempts)
        self.assertEqual({a.provider for a in attempts}, {"beta"})
        self.assertTrue(all(a.provider_model == "vendor/deepseek-v4-flash" for a in attempts))

    def test_unknown_capability_state_falls_back_by_default(self):
        cfg = base_config()
        cfg["routing"]["default_provider_pool"] = ["alpha", "beta"]
        cfg["models"]["provider_model_capabilities"] = {
            "alpha": {
                "status": "error",
                "models": [],
                "canonical_map": {},
            },
        }
        router = UpstreamRouter(cfg)

        attempts = list(router.iter_attempts("unknown-model", False, "req-12"))

        self.assertEqual([a.provider for a in attempts], ["alpha", "beta", "beta"])

    def test_unknown_capability_state_can_be_strict(self):
        cfg = base_config()
        cfg["routing"]["default_provider_pool"] = ["alpha", "beta"]
        cfg["models"]["assume_supports_unknown_models"] = False
        cfg["models"]["provider_model_capabilities"] = {
            "alpha": {
                "status": "error",
                "models": [],
                "canonical_map": {},
            },
            "beta": {
                "status": "ok",
                "models": ["gpt-5.5"],
                "canonical_map": {"gpt-5.5": "gpt-5.5"},
            },
        }
        router = UpstreamRouter(cfg)

        attempts = list(router.iter_attempts("unknown-model", False, "req-13"))

        self.assertEqual(attempts, [])

    def test_snapshot_exposes_key_state_without_raw_keys(self):
        router = UpstreamRouter(base_config())

        snap = router.snapshot()

        self.assertIn("alpha", snap["providers"])
        alpha_key = snap["providers"]["alpha"]["keys"][0]
        self.assertEqual(alpha_key["index"], 0)
        self.assertTrue(alpha_key["available"])
        self.assertIn("key_id", alpha_key)
        self.assertNotIn("alpha-key", str(snap))
        self.assertTrue(snap["providers"]["alpha"]["formats"]["chat_completions"]["enabled"])

    def test_compatibility_circuit_survives_state_dump_and_load(self):
        cfg = base_config()
        cfg["routing"]["provider_select"] = "priority_failover"
        cfg["providers"]["alpha"]["priority"] = 100
        cfg["providers"]["beta"]["priority"] = 10
        original = UpstreamRouter(cfg)
        failed = next(original.iter_attempts(
            "any-model", False, "req-persist", compatibility_profile="tools"
        ))
        original.report_failure(failed, error_type="provider_compat", http_status=400)

        restored = UpstreamRouter(cfg)
        restored.load_state(original.dump_state())

        attempts = list(restored.iter_attempts(
            "any-model", False, "req-restored", compatibility_profile="tools"
        ))
        self.assertNotEqual(attempts[0].provider, "alpha")
        self.assertEqual(restored.snapshot()["compatibility_circuits"]["active"], 1)

    def test_model_mapping_change_drops_stale_raw_model_compatibility_circuit(self):
        old_cfg = base_config()
        old_cfg["routing"]["default_provider_pool"] = ["alpha"]
        old_cfg["providers"]["beta"]["enabled"] = False
        old_cfg["models"]["provider_model_map"] = {"alpha": {"alias": "wrong-raw"}}
        old_router = UpstreamRouter(old_cfg)
        failed = next(old_router.iter_attempts("alias", False, "req-old"))
        old_router.report_failure(failed, error_type="provider_compat", http_status=422)

        new_cfg = base_config()
        new_cfg["routing"]["default_provider_pool"] = ["alpha"]
        new_cfg["providers"]["beta"]["enabled"] = False
        new_cfg["models"]["provider_model_map"] = {"alpha": {"alias": "correct-raw"}}
        new_router = UpstreamRouter(new_cfg)
        new_router.migrate_state_from(old_router)

        self.assertEqual(new_router.snapshot()["compatibility_circuits"]["active"], 0)
        self.assertEqual(next(new_router.iter_attempts("alias", False, "req-new")).provider_model, "correct-raw")

        restarted_router = UpstreamRouter(new_cfg)
        restarted_router.load_state(old_router.dump_state())
        self.assertEqual(restarted_router.snapshot()["compatibility_circuits"]["active"], 0)

    def test_runtime_provider_disable_enable_controls_attempts(self):
        cfg = base_config()
        cfg["routing"]["default_provider_pool"] = ["alpha", "beta"]
        router = UpstreamRouter(cfg)

        self.assertTrue(router.set_provider_enabled("alpha", False))
        disabled_attempts = list(router.iter_attempts("any-model", False, "req-disable-provider"))

        self.assertEqual([a.provider for a in disabled_attempts], ["beta", "beta"])
        snap = router.snapshot()
        self.assertFalse(snap["providers"]["alpha"]["enabled"])
        self.assertTrue(snap["providers"]["alpha"]["config_enabled"])
        self.assertFalse(snap["providers"]["alpha"]["runtime_enabled"])
        self.assertTrue(cfg["providers"]["alpha"]["enabled"])

        self.assertTrue(router.set_provider_enabled("alpha", True))
        enabled_attempts = list(router.iter_attempts("any-model", False, "req-enable-provider"))

        self.assertIn("alpha", [a.provider for a in enabled_attempts])
        self.assertIn("beta", [a.provider for a in enabled_attempts])

    def test_runtime_provider_disable_is_not_bypassed_by_empty_fallback(self):
        cfg = base_config()
        cfg["routing"]["default_provider_pool"] = ["alpha", "beta"]
        router = UpstreamRouter(cfg)

        self.assertTrue(router.set_provider_enabled("alpha", False))
        self.assertTrue(router.set_provider_enabled("beta", False))

        attempts = list(router.iter_attempts("any-model", False, "req-disable-all"))

        self.assertEqual(attempts, [])

    def test_runtime_key_disable_enable_and_clear_state(self):
        cfg = base_config()
        cfg["routing"]["default_provider_pool"] = ["beta"]
        cfg["providers"]["alpha"]["enabled"] = False
        router = UpstreamRouter(cfg)

        self.assertTrue(router.set_key_enabled("beta", 0, False))
        disabled_key_attempts = list(router.iter_attempts("any-model", False, "req-disable-key"))

        self.assertEqual([a.key_index for a in disabled_key_attempts], [1])
        snap = router.snapshot()
        self.assertFalse(snap["providers"]["beta"]["keys"][0]["runtime_enabled"])
        self.assertFalse(snap["providers"]["beta"]["keys"][0]["available"])

        self.assertTrue(router.set_key_enabled("beta", 0, True))
        failed_attempt = Attempt(
            request_id="req-failed-key",
            attempt_no=1,
            provider="beta",
            key_index=0,
            key="beta-key-1",
            url="https://beta.example/chat",
            headers={},
            provider_model="any-model",
            upstream_format="chat_completions",
        )
        router.report_failure(failed_attempt, error_type="rate_limited", retry_after_s=30)
        snap = router.snapshot()
        self.assertGreaterEqual(snap["providers"]["beta"]["keys"][0]["cooldown_remaining_s"], 0)
        self.assertFalse(snap["providers"]["beta"]["keys"][0]["available"])

        self.assertTrue(router.clear_key_state("beta", 0))
        snap = router.snapshot()
        self.assertEqual(snap["providers"]["beta"]["keys"][0]["cooldown_remaining_s"], 0)
        self.assertEqual(snap["providers"]["beta"]["keys"][0]["disabled_remaining_s"], 0)
        self.assertEqual(snap["providers"]["beta"]["keys"][0]["fails"], 0)
        self.assertTrue(snap["providers"]["beta"]["keys"][0]["available"])

    def test_cooldown_key_is_skipped_for_next_available_key(self):
        cfg = base_config()
        cfg["routing"]["default_provider_pool"] = ["beta"]
        cfg["routing"]["max_attempts"] = 2
        cfg["providers"]["alpha"]["enabled"] = False
        router = UpstreamRouter(cfg)
        failed_attempt = Attempt(
            request_id="req-key-cooldown-skip",
            attempt_no=1,
            provider="beta",
            key_index=0,
            key="beta-key-1",
            url="https://beta.example/chat",
            headers={},
            provider_model="any-model",
            upstream_format="chat_completions",
        )
        router.report_failure(failed_attempt, error_type="rate_limited", http_status=429, retry_after_s=30)

        attempts = list(router.iter_attempts("any-model", False, "req-key-cooldown-skip-next"))

        self.assertEqual([a.key_index for a in attempts], [1])
        self.assertEqual([a.key for a in attempts], ["beta-key-2"])

    def test_provider_snapshot_unavailable_when_all_keys_are_unavailable(self):
        cfg = base_config()
        cfg["routing"]["default_provider_pool"] = ["beta"]
        cfg["providers"]["alpha"]["enabled"] = False
        router = UpstreamRouter(cfg)

        self.assertTrue(router.set_key_enabled("beta", 0, False))
        self.assertTrue(router.set_key_enabled("beta", 1, False))

        snap = router.snapshot()
        self.assertFalse(snap["providers"]["beta"]["available"])
        self.assertEqual(snap["providers"]["beta"]["available_key_count"], 0)
        self.assertEqual(snap["providers"]["beta"]["key_count"], 2)

    def test_quota_or_balance_cools_key_long_enough_to_skip_repeated_attempts(self):
        cfg = base_config()
        cfg["routing"]["default_provider_pool"] = ["beta"]
        cfg["routing"]["max_attempts"] = 2
        cfg["providers"]["alpha"]["enabled"] = False
        router = UpstreamRouter(cfg)
        failed_attempt = Attempt(
            request_id="req-quota",
            attempt_no=1,
            provider="beta",
            key_index=0,
            key="beta-key-1",
            url="https://beta.example/chat",
            headers={},
            provider_model="any-model",
            upstream_format="chat_completions",
        )

        action = router.report_failure(failed_attempt, error_type="quota_or_balance", http_status=402)

        snap = router.snapshot()
        self.assertEqual(action["scope"], "key")
        self.assertEqual(action["action"], "cooldown")
        self.assertGreaterEqual(action["cooldown_s"], 3600)
        self.assertEqual(action["key_id"], router.key_id("beta-key-1"))
        self.assertGreaterEqual(snap["providers"]["beta"]["keys"][0]["cooldown_remaining_s"], 1800)
        self.assertTrue(snap["providers"]["beta"]["keys"][0]["has_failure"])
        attempts = list(router.iter_attempts("any-model", False, "req-quota-next"))
        self.assertEqual([a.key_index for a in attempts], [1])

    def test_key_invalid_starts_with_cooldown_before_disable(self):
        cfg = base_config()
        router = UpstreamRouter(cfg)
        failed_attempt = Attempt(
            request_id="req-key-invalid",
            attempt_no=1,
            provider="alpha",
            key_index=0,
            key="alpha-key",
            url="https://alpha.example/v1/chat/completions",
            headers={},
            provider_model="any-model",
            upstream_format="chat_completions",
        )

        router.report_failure(failed_attempt, error_type="key_invalid", http_status=401)
        first = router.snapshot()["providers"]["alpha"]["keys"][0]
        self.assertGreaterEqual(first["cooldown_remaining_s"], 45)
        self.assertLess(first["disabled_remaining_s"], 1)
        self.assertTrue(first["has_failure"])

        router.report_failure(failed_attempt, error_type="key_invalid", http_status=401)
        second = router.snapshot()["providers"]["alpha"]["keys"][0]
        self.assertGreaterEqual(second["cooldown_remaining_s"], 45)
        self.assertLess(second["disabled_remaining_s"], 1)

        router.report_failure(failed_attempt, error_type="key_invalid", http_status=401)
        router.report_failure(failed_attempt, error_type="key_invalid", http_status=401)
        disabled = router.snapshot()["providers"]["alpha"]["keys"][0]
        self.assertGreaterEqual(disabled["disabled_remaining_s"], 3500)
        self.assertFalse(disabled["available"])

    def test_credential_failures_escalate_to_one_six_twenty_four_hours(self):
        cfg = base_config()
        cfg["retry"]["credential_failure_ladder_s"] = [3600, 21600, 86400]
        router = UpstreamRouter(cfg)
        failed = next(router.iter_attempts("any-model", False, "req-credential"))

        router.report_failure(failed, error_type="quota_or_balance", http_status=403)
        first = router.snapshot()["providers"][failed.provider]["keys"][failed.key_index]
        self.assertGreaterEqual(first["cooldown_remaining_s"], 3500)

        router.report_failure(failed, error_type="quota_or_balance", http_status=403)
        second = router.snapshot()["providers"][failed.provider]["keys"][failed.key_index]
        self.assertGreaterEqual(second["cooldown_remaining_s"], 21500)

        router.report_failure(failed, error_type="quota_or_balance", http_status=403)
        third = router.snapshot()["providers"][failed.provider]["keys"][failed.key_index]
        self.assertGreaterEqual(third["cooldown_remaining_s"], 86300)
        self.assertEqual(third["credential_fails"], 3)

    def test_runtime_controls_reject_unknown_provider_or_key(self):
        router = UpstreamRouter(base_config())

        self.assertFalse(router.set_provider_enabled("missing", False))
        self.assertFalse(router.clear_provider_cooldown("missing"))
        self.assertFalse(router.set_key_enabled("alpha", 9, False))
        self.assertFalse(router.clear_key_state("alpha", 9))

    def test_model_level_client_error_does_not_cool_down_shared_key(self):
        router = UpstreamRouter(base_config())
        failed_attempt = Attempt(
            request_id="req-model-not-found",
            attempt_no=1,
            provider="alpha",
            key_index=0,
            key="alpha-key",
            url="https://alpha.example/v1/chat/completions",
            headers={},
            provider_model="missing-model",
            upstream_format="chat_completions",
        )

        router.report_failure(failed_attempt, error_type="client_error", http_status=404)

        key_state = router.snapshot()["providers"]["alpha"]["keys"][0]
        self.assertEqual(key_state["fails"], 0)
        self.assertEqual(key_state["cooldown_remaining_s"], 0)
        self.assertFalse(key_state["has_failure"])
        self.assertTrue(key_state["available"])
        attempts = list(router.iter_attempts("other-supported-model", False, "req-after-model-not-found"))
        self.assertIn("alpha", [attempt.provider for attempt in attempts])

    def test_provider_compat_failure_does_not_cool_down_key(self):
        router = UpstreamRouter(base_config())
        failed_attempt = Attempt(
            request_id="req-provider-compat",
            attempt_no=1,
            provider="alpha",
            key_index=0,
            key="alpha-key",
            url="https://alpha.example/v1/chat/completions",
            headers={},
            provider_model="any-model",
            upstream_format="chat_completions",
        )

        router.report_failure(failed_attempt, error_type="provider_compat", http_status=400)

        snap = router.snapshot()
        key_state = snap["providers"]["alpha"]["keys"][0]
        self.assertEqual(key_state["fails"], 0)
        self.assertEqual(key_state["cooldown_remaining_s"], 0)
        self.assertFalse(key_state["has_failure"])
        self.assertTrue(key_state["available"])

    def test_provider_compat_failure_does_not_advance_transient_ladder(self):
        cfg = base_config()
        cfg["retry"]["key_failure_ladder_s"] = [10, 60, 3600]
        router = UpstreamRouter(cfg)
        failed_attempt = Attempt(
            request_id="req-provider-compat-ladder",
            attempt_no=1,
            provider="alpha",
            key_index=0,
            key="alpha-key",
            url="https://alpha.example/v1/chat/completions",
            headers={},
            provider_model="any-model",
            upstream_format="chat_completions",
        )

        router.report_failure(failed_attempt, error_type="provider_compat", http_status=400)
        router.report_failure(failed_attempt, error_type="server_error", http_status=502)

        key_state = router.snapshot()["providers"]["alpha"]["keys"][0]
        self.assertEqual(key_state["fails"], 1)
        self.assertEqual(key_state["transient_fails"], 1)
        self.assertGreaterEqual(key_state["cooldown_remaining_s"], 8)
        self.assertLessEqual(key_state["cooldown_remaining_s"], 10)

    def test_empty_visible_output_failure_does_not_cool_down_key(self):
        router = UpstreamRouter(base_config())
        failed_attempt = Attempt(
            request_id="req-empty-visible-output",
            attempt_no=1,
            provider="alpha",
            key_index=0,
            key="alpha-key",
            url="https://alpha.example/v1/chat/completions",
            headers={},
            provider_model="any-model",
            upstream_format="chat_completions",
        )

        router.report_failure(failed_attempt, error_type="empty_visible_output", http_status=200)

        snap = router.snapshot()
        key_state = snap["providers"]["alpha"]["keys"][0]
        self.assertEqual(key_state["fails"], 0)
        self.assertEqual(key_state["cooldown_remaining_s"], 0)
        self.assertFalse(key_state["has_failure"])
        self.assertTrue(key_state["available"])

    def test_provider_compat_uses_profile_scoped_circuit(self):
        cfg = base_config()
        cfg["routing"]["provider_select"] = "priority_failover"
        cfg["providers"]["alpha"]["priority"] = 100
        cfg["providers"]["beta"]["priority"] = 10
        router = UpstreamRouter(cfg)
        failed = next(router.iter_attempts(
            "any-model", False, "req-tools", compatibility_profile="tools"
        ))

        router.report_failure(failed, error_type="provider_compat", http_status=400)

        same_profile = list(router.iter_attempts(
            "any-model", False, "req-tools-next", compatibility_profile="tools"
        ))
        plain = list(router.iter_attempts(
            "any-model", False, "req-plain", compatibility_profile="plain"
        ))
        self.assertNotEqual(same_profile[0].provider, "alpha")
        self.assertEqual(plain[0].provider, "alpha")
        circuits = router.snapshot()["compatibility_circuits"]
        self.assertEqual(circuits["active"], 1)
        entry = circuits["entries"][0]
        self.assertEqual(entry["provider"], "alpha")
        self.assertEqual(entry["canonical_model"], "any-model")
        self.assertEqual(entry["provider_model"], "any-model")
        self.assertEqual(entry["upstream_format"], "chat_completions")
        self.assertEqual(entry["compatibility_profile"], "tools")
        self.assertEqual(entry["key_id"], router.key_id("alpha-key"))
        self.assertNotIn("alpha-key", str(circuits))

    def test_compatibility_failures_use_10_60_3600_ladder_without_key_cooldown(self):
        cfg = base_config()
        cfg["retry"]["compatibility_failure_ladder_s"] = [10, 60, 3600]
        router = UpstreamRouter(cfg)
        failed = next(router.iter_attempts(
            "any-model", False, "req-compat", compatibility_profile="tools"
        ))

        for _ in range(3):
            router.report_failure(failed, error_type="client_error", http_status=422)

        snap = router.snapshot()
        key_state = snap["providers"][failed.provider]["keys"][failed.key_index]
        self.assertEqual(key_state["fails"], 0)
        self.assertTrue(key_state["available"])
        self.assertGreaterEqual(snap["compatibility_circuits"]["nearest_recovery_s"], 3500)

    def test_probe_success_does_not_clear_user_compatibility_circuit(self):
        router = UpstreamRouter(base_config())
        failed = next(router.iter_attempts(
            "any-model", False, "req-user", compatibility_profile="tools"
        ))
        router.report_failure(failed, error_type="provider_compat", http_status=400)
        probe = Attempt(
            request_id="probe", attempt_no=1, provider=failed.provider,
            key_index=failed.key_index, key=failed.key, url=failed.url, headers={},
            provider_model=failed.provider_model, upstream_format=failed.upstream_format,
            canonical_model=failed.canonical_model, compatibility_profile="health_probe",
        )

        router.report_success(probe)

        attempts = list(router.iter_attempts(
            "any-model", False, "req-user-next", compatibility_profile="tools"
        ))
        self.assertNotEqual(attempts[0].provider, failed.provider)

    def test_report_failure_uses_retry_after_for_rate_limit_key_cooldown(self):
        router = UpstreamRouter(base_config())
        failed_attempt = Attempt(
            request_id="req-rate-limit",
            attempt_no=1,
            provider="alpha",
            key_index=0,
            key="alpha-key",
            url="https://alpha.example/v1/chat/completions",
            headers={},
            provider_model="any-model",
            upstream_format="chat_completions",
        )

        router.report_failure(failed_attempt, error_type="rate_limited", http_status=429, retry_after_s=42)

        snap = router.snapshot()
        key_state = snap["providers"]["alpha"]["keys"][0]
        self.assertGreaterEqual(key_state["cooldown_remaining_s"], 35)
        self.assertLessEqual(key_state["cooldown_remaining_s"], 42)
        self.assertFalse(key_state["available"])
        self.assertEqual(snap["providers"]["alpha"]["cooldown_remaining_s"], 0)

    def test_network_failure_cools_key_not_provider_by_default(self):
        router = UpstreamRouter(base_config())
        failed_attempt = Attempt(
            request_id="req-network",
            attempt_no=1,
            provider="alpha",
            key_index=0,
            key="alpha-key",
            url="https://alpha.example/v1/chat/completions",
            headers={},
            provider_model="any-model",
            upstream_format="chat_completions",
        )

        router.report_failure(failed_attempt, error_type="network_error")

        snap = router.snapshot()
        key_state = snap["providers"]["alpha"]["keys"][0]
        self.assertGreaterEqual(key_state["cooldown_remaining_s"], 1)
        self.assertEqual(snap["providers"]["alpha"]["cooldown_remaining_s"], 0)
        self.assertFalse(key_state["available"])

    def test_transient_failures_use_key_failure_ladder(self):
        cfg = base_config()
        cfg["retry"]["key_failure_ladder_s"] = [10, 60, 3600]
        router = UpstreamRouter(cfg)
        failed_attempt = Attempt(
            request_id="req-ladder",
            attempt_no=1,
            provider="alpha",
            key_index=0,
            key="alpha-key",
            url="https://alpha.example/v1/chat/completions",
            headers={},
            provider_model="any-model",
            upstream_format="chat_completions",
        )

        router.report_failure(failed_attempt, error_type="server_error", http_status=502)
        first = router.snapshot()["providers"]["alpha"]["keys"][0]
        self.assertGreaterEqual(first["cooldown_remaining_s"], 8)
        self.assertLessEqual(first["cooldown_remaining_s"], 10)
        self.assertEqual(first["disabled_remaining_s"], 0)

        router.report_failure(failed_attempt, error_type="server_error", http_status=502)
        router.report_failure(failed_attempt, error_type="server_error", http_status=502)
        third = router.snapshot()["providers"]["alpha"]["keys"][0]
        self.assertGreaterEqual(third["cooldown_remaining_s"], 3500)
        self.assertEqual(third["disabled_remaining_s"], 0)

        router.report_failure(failed_attempt, error_type="server_error", http_status=502)
        disabled = router.snapshot()["providers"]["alpha"]["keys"][0]
        self.assertGreaterEqual(disabled["disabled_remaining_s"], 3500)
        self.assertFalse(disabled["available"])

    def test_skip_cooldown_keeps_provider_eligible_after_failures(self):
        cfg = base_config()
        cfg["retry"]["key_failure_ladder_s"] = [10, 60, 3600]
        cfg["providers"]["alpha"]["skip_cooldown"] = True
        router = UpstreamRouter(cfg)
        failed_attempt = Attempt(
            request_id="req-skip-cooldown",
            attempt_no=1,
            provider="alpha",
            key_index=0,
            key="alpha-key",
            url="https://alpha.example/v1/chat/completions",
            headers={},
            provider_model="any-model",
            upstream_format="chat_completions",
        )

        # Enough failures to cool a normal provider down and then disable it.
        for _ in range(5):
            result = router.report_failure(failed_attempt, error_type="server_error", http_status=502)

        provider = router.snapshot()["providers"]["alpha"]
        self.assertEqual(provider["keys"][0]["cooldown_remaining_s"], 0)
        self.assertEqual(provider["keys"][0]["disabled_remaining_s"], 0)
        self.assertEqual(provider["cooldown_remaining_s"], 0)
        self.assertTrue(provider["keys"][0]["available"])
        # Failures are still counted so health scores and statistics stay truthful.
        self.assertEqual(provider["keys"][0]["fails"], 5)
        self.assertEqual(result["action"], "observed")

    def test_skip_cooldown_still_applies_credential_ladder(self):
        # A dead credential is not "cooling down": 401/402 must keep their ladder.
        cfg = base_config()
        cfg["providers"]["alpha"]["skip_cooldown"] = True
        router = UpstreamRouter(cfg)
        failed_attempt = Attempt(
            request_id="req-skip-cooldown-cred",
            attempt_no=1,
            provider="alpha",
            key_index=0,
            key="alpha-key",
            url="https://alpha.example/v1/chat/completions",
            headers={},
            provider_model="any-model",
            upstream_format="chat_completions",
        )

        router.report_failure(failed_attempt, error_type="key_invalid", http_status=401)

        key_state = router.snapshot()["providers"]["alpha"]["keys"][0]
        self.assertGreaterEqual(key_state["cooldown_remaining_s"], 3500)

    def test_transient_key_cooldown_falls_back_then_returns_to_priority_provider(self):
        cfg = base_config()
        cfg["routing"]["provider_select"] = "priority_failover"
        cfg["routing"]["default_provider_pool"] = ["alpha", "beta"]
        cfg["routing"]["max_attempts"] = 3
        cfg["providers"]["alpha"]["priority"] = 100
        cfg["providers"]["beta"]["priority"] = 10
        cfg["retry"]["key_failure_ladder_s"] = [10, 60, 3600]
        router = UpstreamRouter(cfg)
        first = list(router.iter_attempts("any-model", False, "req-priority-before"))[0]

        router.report_failure(first, error_type="server_error", http_status=502)
        fallback = list(router.iter_attempts("any-model", False, "req-priority-fallback"))
        router.clear_key_state("alpha", 0)
        router.clear_provider_cooldown("alpha")
        recovered = list(router.iter_attempts("any-model", False, "req-priority-recovered"))

        self.assertEqual([a.provider for a in fallback], ["beta", "beta"])
        self.assertEqual(recovered[0].provider, "alpha")

    def test_first_event_timeout_uses_60s_minimum_cooldown_and_escalates(self):
        cfg = base_config()
        cfg["retry"]["key_failure_ladder_s"] = [10, 60, 3600]
        router = UpstreamRouter(cfg)
        failed_attempt = Attempt(
            request_id="req-fet",
            attempt_no=1,
            provider="alpha",
            key_index=0,
            key="alpha-key",
            url="https://alpha.example/v1/chat/completions",
            headers={},
            provider_model="qwen3.8-flash",
            upstream_format="chat_completions",
        )

        res1 = router.report_failure(failed_attempt, error_type="first_event_timeout")
        first = router.snapshot()["providers"]["alpha"]["keys"][0]
        self.assertGreaterEqual(res1["cooldown_s"], 60)
        self.assertGreaterEqual(first["cooldown_remaining_s"], 55)
        self.assertEqual(first["disabled_remaining_s"], 0)

        router.report_failure(failed_attempt, error_type="first_event_timeout")
        router.report_failure(failed_attempt, error_type="first_event_timeout")
        third = router.snapshot()["providers"]["alpha"]["keys"][0]
        self.assertGreaterEqual(third["cooldown_remaining_s"], 3500)

    def test_stale_inflight_success_does_not_clear_newer_failure_cooldown(self):
        import time

        cfg = base_config()
        cfg["retry"]["key_failure_ladder_s"] = [10, 60, 3600]
        router = UpstreamRouter(cfg)
        t0 = time.time() - 5.0
        attempt_a = Attempt(
            request_id="req-a",
            attempt_no=1,
            provider="alpha",
            key_index=0,
            key="alpha-key",
            url="https://alpha.example/v1/chat/completions",
            headers={},
            provider_model="qwen3.8-flash",
            upstream_format="chat_completions",
            created_at=t0,
        )
        attempt_b = Attempt(
            request_id="req-b",
            attempt_no=1,
            provider="alpha",
            key_index=0,
            key="alpha-key",
            url="https://alpha.example/v1/chat/completions",
            headers={},
            provider_model="qwen3.8-flash",
            upstream_format="chat_completions",
            created_at=t0 + 1.0,
        )

        router.report_failure(attempt_b, error_type="first_event_timeout")
        # Attempt A started before attempt B failed; its late success must not wipe cooldown.
        router.report_success(attempt_a, latency_ms=2700)
        after_stale = router.snapshot()["providers"]["alpha"]["keys"][0]
        self.assertFalse(after_stale["available"])
        self.assertGreaterEqual(after_stale["cooldown_remaining_s"], 55)
        self.assertEqual(after_stale["transient_fails"], 1)

        # A newer attempt started after the failure clears cooldown when it succeeds.
        attempt_c = Attempt(
            request_id="req-c",
            attempt_no=1,
            provider="alpha",
            key_index=0,
            key="alpha-key",
            url="https://alpha.example/v1/chat/completions",
            headers={},
            provider_model="qwen3.8-flash",
            upstream_format="chat_completions",
            created_at=time.time() + 1.0,
        )
        router.report_success(attempt_c, latency_ms=2700)
        after_fresh = router.snapshot()["providers"]["alpha"]["keys"][0]
        self.assertTrue(after_fresh["available"])
        self.assertEqual(after_fresh["cooldown_remaining_s"], 0)
        self.assertEqual(after_fresh["transient_fails"], 0)

    def test_configured_failure_policy_changes_router_cooldown_scope(self):
        cfg = base_config()
        cfg["retry"]["failure_policies"] = {
            "server_error": {
                "cooldown_scope": "provider",
                "provider_cooldown_s": 20,
                "cooldown_s": 99,
                "disables_key": False,
            }
        }
        router = UpstreamRouter(cfg)
        failed_attempt = Attempt(
            request_id="req-configured-policy",
            attempt_no=1,
            provider="alpha",
            key_index=0,
            key="alpha-key",
            url="https://alpha.example/v1/chat/completions",
            headers={},
            provider_model="any-model",
            upstream_format="chat_completions",
        )

        router.report_failure(failed_attempt, error_type="server_error", http_status=502)

        snap = router.snapshot()
        key_state = snap["providers"]["alpha"]["keys"][0]
        self.assertEqual(key_state["fails"], 1)
        self.assertEqual(key_state["cooldown_remaining_s"], 0)
        self.assertGreaterEqual(snap["providers"]["alpha"]["cooldown_remaining_s"], 15)
        self.assertFalse(snap["providers"]["alpha"]["available"])

    def test_clear_provider_cooldown_also_clears_compatibility_circuits(self):
        """clear_provider_cooldown must also clear compatibility circuits for that provider."""
        router = UpstreamRouter(base_config())
        failed = next(router.iter_attempts(
            "any-model", False, "req-1", compatibility_profile="tools"
        ))
        # Open a compatibility circuit
        for _ in range(3):
            router.report_failure(failed, error_type="client_error", http_status=422)

        snap = router.snapshot()
        self.assertGreater(snap["compatibility_circuits"]["active"], 0)

        # Clear provider cooldown — should also clear compatibility circuits
        self.assertTrue(router.clear_provider_cooldown(failed.provider))
        snap = router.snapshot()
        self.assertEqual(snap["compatibility_circuits"]["active"], 0)

        # The candidate should now be available again
        attempts = list(router.iter_attempts(
            "any-model", False, "req-2", compatibility_profile="tools"
        ))
        self.assertTrue(any(a.provider == failed.provider for a in attempts))

    def test_clear_provider_cooldown_restores_all_key_states(self):
        """clear_provider_cooldown must reset key cooldowns, credential disables and failure counters.

        Console provider cards derive their cooldown/unavailable state from
        key-level state, so the operator-facing clear action must restore
        keys as well, not only the (rarely set) provider-level cooldown.
        """
        router = UpstreamRouter(base_config())
        failed = next(router.iter_attempts("any-model", False, "req-1"))

        router.report_failure(failed, error_type="key_invalid", http_status=401)
        snap = router.snapshot()
        key_state = snap["providers"]["alpha"]["keys"][0]
        self.assertTrue(
            key_state["cooldown_remaining_s"] > 0 or key_state["disabled_remaining_s"] > 0,
            "key_invalid must leave the key cooling or disabled before the clear",
        )
        self.assertGreater(key_state["fails"], 0)
        self.assertGreater(key_state["credential_fails"], 0)

        self.assertTrue(router.clear_provider_cooldown("alpha"))
        snap = router.snapshot()
        self.assertTrue(snap["providers"]["alpha"]["available"])
        key_state = snap["providers"]["alpha"]["keys"][0]
        self.assertEqual(key_state["cooldown_remaining_s"], 0)
        self.assertEqual(key_state["disabled_remaining_s"], 0)
        self.assertEqual(key_state["fails"], 0)
        self.assertEqual(key_state["transient_fails"], 0)
        self.assertEqual(key_state["credential_fails"], 0)

    def test_clear_provider_cooldown_keeps_runtime_enabled_flag(self):
        """The clear action restores failure state, not the operator enable/disable toggle."""
        router = UpstreamRouter(base_config())
        router.set_provider_enabled("alpha", False)

        self.assertTrue(router.clear_provider_cooldown("alpha"))
        snap = router.snapshot()
        self.assertFalse(snap["providers"]["alpha"]["runtime_enabled"])
        self.assertFalse(snap["providers"]["alpha"]["available"])

    def test_clear_key_state_also_clears_compatibility_circuits(self):
        """clear_key_state must also clear compatibility circuits for that key."""
        router = UpstreamRouter(base_config())
        failed = next(router.iter_attempts(
            "any-model", False, "req-1", compatibility_profile="tools"
        ))
        # Open a compatibility circuit
        for _ in range(3):
            router.report_failure(failed, error_type="provider_compat", http_status=400)

        snap = router.snapshot()
        self.assertGreater(snap["compatibility_circuits"]["active"], 0)

        # Clear key state — should also clear compatibility circuits
        self.assertTrue(router.clear_key_state(failed.provider, failed.key_index))
        snap = router.snapshot()
        self.assertEqual(snap["compatibility_circuits"]["active"], 0)

    def test_clear_compatibility_circuits_filtered_by_provider(self):
        """clear_compatibility_circuits with provider filter only clears that provider."""
        router = UpstreamRouter(base_config())
        alpha_attempt = next(router.iter_attempts(
            "any-model", False, "req-a", compatibility_profile="tools"
        ))
        # Force a beta attempt
        router.report_failure(alpha_attempt, error_type="client_error", http_status=422)
        router.report_failure(alpha_attempt, error_type="client_error", http_status=422)
        router.report_failure(alpha_attempt, error_type="client_error", http_status=422)

        beta_attempts = [a for a in router.iter_attempts(
            "any-model", False, "req-b", compatibility_profile="tools"
        ) if a.provider == "beta"]
        if beta_attempts:
            beta_attempt = beta_attempts[0]
            router.report_failure(beta_attempt, error_type="client_error", http_status=422)
            router.report_failure(beta_attempt, error_type="client_error", http_status=422)
            router.report_failure(beta_attempt, error_type="client_error", http_status=422)

        snap = router.snapshot()
        self.assertGreaterEqual(snap["compatibility_circuits"]["active"], 1)

        # Clear only alpha
        removed = router.clear_compatibility_circuits(provider="alpha")
        self.assertGreaterEqual(removed, 1)

        snap = router.snapshot()
        # Beta circuits should still exist if they were created
        beta_circuits = [e for e in snap["compatibility_circuits"]["entries"] if e["provider"] == "beta"]
        alpha_circuits = [e for e in snap["compatibility_circuits"]["entries"] if e["provider"] == "alpha"]
        self.assertEqual(len(alpha_circuits), 0)

    def test_clear_compatibility_circuits_all(self):
        """clear_compatibility_circuits with no args clears all circuits."""
        router = UpstreamRouter(base_config())
        failed = next(router.iter_attempts(
            "any-model", False, "req-1", compatibility_profile="tools"
        ))
        router.report_failure(failed, error_type="client_error", http_status=422)
        router.report_failure(failed, error_type="client_error", http_status=422)
        router.report_failure(failed, error_type="client_error", http_status=422)

        snap = router.snapshot()
        self.assertGreater(snap["compatibility_circuits"]["active"], 0)

        removed = router.clear_compatibility_circuits()
        self.assertGreaterEqual(removed, 1)

        snap = router.snapshot()
        self.assertEqual(snap["compatibility_circuits"]["active"], 0)

    def test_expired_compatibility_circuits_are_removed_from_memory(self):
        router = UpstreamRouter(base_config())
        failed = next(router.iter_attempts(
            "any-model", False, "req-expired", compatibility_profile="tools"
        ))
        router.report_failure(failed, error_type="provider_compat", http_status=400)
        for state in router._compatibility_state.values():
            state.cooldown_until = 0

        router.snapshot()

        self.assertEqual(router._compatibility_state, {})

    def test_attempt_reuses_one_key_fingerprint_and_skips_trace_metadata_without_trace(self):
        router = UpstreamRouter(base_config())
        from router import _key_fingerprint as real_fingerprint

        with patch("router._key_fingerprint", wraps=real_fingerprint) as fingerprint_spy, \
             patch("router._hash_key_short", side_effect=AssertionError("unused trace key id")), \
             patch("router._mask_key", side_effect=AssertionError("unused trace key mask")):
            attempt = next(router.iter_attempts("any-model", False, "req-fingerprint"))

        self.assertTrue(attempt.key_fingerprint)
        self.assertEqual(fingerprint_spy.call_count, 1)

    def test_snapshot_reuses_short_lived_result_and_invalidates_on_state_change(self):
        router = UpstreamRouter(base_config())
        with patch("router._hash_key_short", side_effect=AssertionError("hash inside snapshot")), \
             patch("router._mask_key", side_effect=AssertionError("mask inside snapshot")), \
             patch("router.resolve_proxy_url", side_effect=AssertionError("proxy resolution inside snapshot")):
            first = router.snapshot()
        second = router.snapshot()
        self.assertIs(first, second)

        router.update_provider_priority("alpha", 99)
        third = router.snapshot()

        self.assertIsNot(second, third)
        self.assertEqual(third["providers"]["alpha"]["priority"], 99)

    def test_model_support_and_provider_candidates_are_cached_per_model_version(self):
        router = UpstreamRouter(base_config())
        import model_registry

        with patch.object(
            model_registry,
            "provider_supports_model",
            wraps=model_registry.provider_supports_model,
        ) as support_spy, patch.object(
            model_registry,
            "resolve_provider_model_candidates",
            wraps=model_registry.resolve_provider_model_candidates,
        ) as candidates_spy:
            list(router.iter_attempts("cache-model", False, "req-cache-1"))
            first_support_calls = support_spy.call_count
            first_candidate_calls = candidates_spy.call_count
            list(router.iter_attempts("cache-model", False, "req-cache-2"))

        self.assertGreater(first_support_calls, 0)
        self.assertGreater(first_candidate_calls, 0)
        self.assertEqual(support_spy.call_count, first_support_calls)
        self.assertEqual(candidates_spy.call_count, first_candidate_calls)

    def test_heterogeneous_four_key_groups_normalize_weights_and_clean_stale_scores(self):
        import model_registry

        cfg = base_config()
        cfg["routing"]["default_provider_pool"] = ["alpha"]
        cfg["providers"]["beta"]["enabled"] = False
        keys = ["key-1", "key-2", "key-3", "key-4"]
        fps = [key_fingerprint(k) for k in keys]
        cfg["providers"]["alpha"]["keys"] = keys
        cfg["providers"]["alpha"]["group_mode"] = "weighted"
        cfg["providers"]["alpha"]["key_groups"] = [
            {"id": "g1", "name": "K1", "weight": 25, "priority": 1, "key_ids": [fps[0][:10]]},
            {"id": "g2", "name": "K2", "weight": 25, "priority": 2, "key_ids": [fps[1][:10]]},
            {"id": "g3", "name": "K3", "weight": 25, "priority": 3, "key_ids": [fps[2][:10]]},
            {"id": "g4", "name": "K4", "weight": 25, "priority": 4, "key_ids": [fps[3][:10]]},
        ]
        cfg["models"]["provider_model_capabilities"] = {
            "alpha": {
                "status": "ok",
                "models": ["m-all", "m-k3k4"],
                "canonical_map": {"m-all": "m-all", "m-k3k4": "m-k3k4"},
            }
        }
        cfg["models"]["provider_key_model_capabilities"] = {
            "alpha": {
                fps[0]: {"status": "ok", "models": ["m-all"], "canonical_map": {"m-all": "m-all"}},
                fps[1]: {"status": "ok", "models": ["m-all"], "canonical_map": {"m-all": "m-all"}},
                fps[2]: {"status": "ok", "models": ["m-all", "m-k3k4"], "canonical_map": {"m-all": "m-all", "m-k3k4": "m-k3k4"}},
                fps[3]: {"status": "ok", "models": ["m-all", "m-k3k4"], "canonical_map": {"m-all": "m-all", "m-k3k4": "m-k3k4"}},
            }
        }
        model_registry.clear_cache()
        router = UpstreamRouter(cfg)

        # m-all across 4 groups at 25/25/25/25 -> 25 each in 100 requests.
        first_all = [next(router.iter_attempts("m-all", False, f"req-all-{i}")).key_index for i in range(100)]
        self.assertEqual([first_all.count(i) for i in range(4)], [25, 25, 25, 25])

        # m-k3k4 only on k3 (idx 2) and k4 (idx 3) -> normalized 50/50 split!
        first_k3k4 = [next(router.iter_attempts("m-k3k4", False, f"req-k3k4-{i}")).key_index for i in range(100)]
        self.assertEqual([first_k3k4.count(i) for i in range(4)], [0, 0, 50, 50])

        # Disable key 2 momentarily, route m-all so stale g3 score is dropped, then re-enable.
        router.set_key_enabled("alpha", 2, False)
        for i in range(6):
            next(router.iter_attempts("m-all", False, f"req-cd-{i}"))
        self.assertNotIn("g3", router._group_scores.get(("alpha", "m-all"), {}))
        router.set_key_enabled("alpha", 2, True)
        recovered = [next(router.iter_attempts("m-all", False, f"req-rec-{i}")).key_index for i in range(40)]
        self.assertEqual([recovered.count(i) for i in range(4)], [10, 10, 10, 10])

    def test_group_batch_suffix_routing_dynamic_discovery_and_hide_default(self):
        import model_registry

        cfg = base_config()
        cfg["routing"]["default_provider_pool"] = ["alpha"]
        cfg["providers"]["beta"]["enabled"] = False
        keys = ["k1-basic", "k2-fast"]
        fps = [key_fingerprint(k) for k in keys]
        cfg["providers"]["alpha"]["keys"] = keys
        cfg["providers"]["alpha"]["key_groups"] = [
            {"id": "basic", "name": "Basic", "priority": 1, "key_ids": [fps[0][:10]]},
            {
                "id": "fast",
                "name": "Fast",
                "priority": 2,
                "key_ids": [fps[1][:10]],
                "alias_suffix": "-fast",
                "hide_default": True,
                "static_models": ["fast-only"],
            },
        ]
        cfg["models"]["provider_model_capabilities"] = {
            "alpha": {"status": "ok", "models": ["raw-m"], "canonical_map": {"m1": "raw-m"}}
        }
        cfg["models"]["provider_key_model_capabilities"] = {
            "alpha": {
                fps[0]: {"status": "ok", "models": ["raw-m"], "canonical_map": {"m1": "raw-m"}},
                fps[1]: {"status": "ok", "models": ["raw-m"], "canonical_map": {"m1": "raw-m"}},
            }
        }
        model_registry.clear_cache()
        router = UpstreamRouter(cfg)

        # fast has hide_default=True -> default "m1" only tries basic (key 0), while "m1-fast" tries fast (key 1).
        self.assertEqual([a.key_index for a in router.iter_attempts("m1", False, "r1")], [0])
        fast_attempts = list(router.iter_attempts("m1-fast", False, "r2"))
        self.assertEqual([(a.key_index, a.provider_model) for a in fast_attempts], [(1, "raw-m")])

        # Scoped static model on fast with hide_default=True -> default "fast-only" hidden, "fast-only-fast" routes to key 1.
        self.assertEqual(list(router.iter_attempts("fast-only", False, "r-stat-def")), [])
        self.assertEqual(
            [(a.key_index, a.provider_model) for a in router.iter_attempts("fast-only-fast", False, "r-stat-fast")],
            [(1, "fast-only")],
        )

        # Newly discovered model after startup becomes routable via -fast on bump_models_version().
        cfg["models"]["provider_model_capabilities"]["alpha"]["models"].append("raw-m2")
        cfg["models"]["provider_model_capabilities"]["alpha"]["canonical_map"]["m2"] = "raw-m2"
        cfg["models"]["provider_key_model_capabilities"]["alpha"][fps[1]]["models"].append("raw-m2")
        model_registry.bump_models_version()
        m2_fast = list(router.iter_attempts("m2-fast", False, "r3"))
        self.assertEqual([(a.key_index, a.provider_model) for a in m2_fast], [(1, "raw-m2")])

        # Disabling raw-m in fast's disabled_models blocks m1-fast while keeping m1 on basic.
        cfg["providers"]["alpha"]["key_groups"][1]["disabled_models"] = ["raw-m"]
        model_registry.bump_models_version()
        self.assertEqual(list(router.iter_attempts("m1-fast", False, "r4")), [])
        trace = RoutingTrace()
        attempts = list(router.iter_attempts("m1", False, "r5", routing_trace=trace))
        self.assertEqual([a.key_index for a in attempts], [0])
        selected = [ev for ev in trace.snapshot() if ev.get("code") == "selected"]
        self.assertEqual(len(selected), 1)
        self.assertEqual(selected[0].get("key_group"), "Basic")
        self.assertEqual(selected[0].get("key_group_id"), "basic")


class GoogleAttemptUrlTests(unittest.TestCase):
    def test_plain_model_ids_unchanged(self):
        url = _google_attempt_url("https://g.example/v1beta", "gemini-2.0-flash", False)
        self.assertEqual(url, "https://g.example/v1beta/models/gemini-2.0-flash:generateContent")
        self.assertEqual(
            _google_attempt_url("https://g.example/v1beta", "tunedModels/my-tune", False),
            "https://g.example/v1beta/models/tunedModels/my-tune:generateContent",
        )

    def test_models_prefix_stripped(self):
        url = _google_attempt_url("https://g.example/v1beta", "models/gemini-2.0-flash", True)
        self.assertEqual(
            url,
            "https://g.example/v1beta/models/gemini-2.0-flash:streamGenerateContent?alt=sse",
        )

    def test_hostile_slug_cannot_inject_query_or_fragment(self):
        # The slug is client-influenced via unknown-model passthrough; '?', '#'
        # and friends must be percent-encoded, never allowed to reshape the URL.
        url = _google_attempt_url("https://g.example/v1beta", 'evil?alt=json#frag', False)
        self.assertEqual(url, "https://g.example/v1beta/models/evil%3Falt%3Djson%23frag:generateContent")
        self.assertNotIn("?alt=json", url)


if __name__ == "__main__":
    unittest.main()
