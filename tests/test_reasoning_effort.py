import unittest

import sse2json
from config_manager import ConfigValidationError, RuntimeConfigManager


class ClientReasoningEffortExtraction(unittest.TestCase):
    def test_chat_reasoning_effort_string(self):
        self.assertEqual(
            sse2json._client_reasoning_effort({"reasoning_effort": "low"}, sse2json.CHAT),
            "low",
        )

    def test_chat_reasoning_dict_effort(self):
        req = {"reasoning": {"effort": "High"}}
        self.assertEqual(sse2json._client_reasoning_effort(req, sse2json.CHAT), "high")

    def test_chat_reasoning_disabled(self):
        req = {"reasoning": {"enabled": False}}
        self.assertEqual(sse2json._client_reasoning_effort(req, sse2json.CHAT), "off")

    def test_chat_absent(self):
        self.assertEqual(sse2json._client_reasoning_effort({}, sse2json.CHAT), "")

    def test_responses_effort(self):
        self.assertEqual(
            sse2json._client_reasoning_effort({"reasoning": {"effort": "medium"}}, sse2json.RESPONSES),
            "medium",
        )
        self.assertEqual(
            sse2json._client_reasoning_effort({"reasoning": "high"}, sse2json.RESPONSES),
            "high",
        )

    def test_anthropic_budget(self):
        req = {"thinking": {"type": "enabled", "budget_tokens": 8192}}
        self.assertEqual(
            sse2json._client_reasoning_effort(req, sse2json.ANTHROPIC),
            "budget:8192",
        )

    def test_anthropic_disabled(self):
        req = {"thinking": {"type": "disabled"}}
        self.assertEqual(sse2json._client_reasoning_effort(req, sse2json.ANTHROPIC), "off")


def _config_with_route(effort):
    return {
        "models": {
            "routes": {
                "test-model": {"providers": [{"name": "p1"}], "reasoning_effort": effort},
            },
        },
    }


class ReasoningEffortOverride(unittest.TestCase):
    def test_chat_override_replaces_client_value(self):
        payload = {"reasoning_effort": "low", "reasoning": {"effort": "low"}}
        adaptation = sse2json._apply_reasoning_effort_override(
            payload, sse2json.CHAT, "test-model", _config_with_route("high")
        )
        self.assertEqual(payload.get("reasoning_effort"), "high")
        self.assertNotIn("reasoning", payload)
        self.assertEqual(adaptation["action"], "override")
        self.assertEqual(adaptation["from"], "low")
        self.assertEqual(adaptation["to"], "high")

    def test_chat_off_strips_all_reasoning_keys(self):
        payload = {"reasoning_effort": "low", "enable_thinking": True}
        adaptation = sse2json._apply_reasoning_effort_override(
            payload, sse2json.CHAT, "test-model", _config_with_route("off")
        )
        self.assertNotIn("reasoning_effort", payload)
        self.assertNotIn("enable_thinking", payload)
        self.assertEqual(adaptation["to"], "off")

    def test_responses_override(self):
        payload = {"reasoning": {"effort": "low"}}
        sse2json._apply_reasoning_effort_override(
            payload, sse2json.RESPONSES, "test-model", _config_with_route("medium")
        )
        self.assertEqual(payload.get("reasoning"), {"effort": "medium"})

    def test_anthropic_override_sets_budget(self):
        payload = {"max_tokens": 8192}
        adaptation = sse2json._apply_reasoning_effort_override(
            payload, sse2json.ANTHROPIC, "test-model", _config_with_route("high")
        )
        thinking = payload.get("thinking")
        self.assertEqual(thinking.get("type"), "enabled")
        # high = 20000 but must clamp below max_tokens
        self.assertLess(thinking.get("budget_tokens"), 8192)
        self.assertEqual(adaptation["to"], "high")

    def test_anthropic_off_removes_thinking(self):
        payload = {"thinking": {"type": "enabled", "budget_tokens": 4096}}
        sse2json._apply_reasoning_effort_override(
            payload, sse2json.ANTHROPIC, "test-model", _config_with_route("off")
        )
        self.assertNotIn("thinking", payload)

    def test_no_override_follows_client(self):
        payload = {"reasoning_effort": "low"}
        adaptation = sse2json._apply_reasoning_effort_override(
            payload, sse2json.CHAT, "test-model", _config_with_route("")
        )
        self.assertIsNone(adaptation)
        self.assertEqual(payload.get("reasoning_effort"), "low")

    def test_no_route_entry(self):
        payload = {"reasoning_effort": "low"}
        adaptation = sse2json._apply_reasoning_effort_override(
            payload, sse2json.CHAT, "other-model", _config_with_route("high")
        )
        self.assertIsNone(adaptation)
        self.assertEqual(payload.get("reasoning_effort"), "low")


class ModelRouteReasoningEffortValidation(unittest.TestCase):
    def _manager(self):
        import tempfile, os

        base = {
            "server": {"admin_key": "k"},
            "routing": {"default_provider_pool": ["alpha"]},
            "retry": {"retryable_status": [429], "key_fatal_status": [401]},
            "models": {},
            "providers": {"alpha": {"base_url": "https://a.test", "keys": ["sk-a"], "priority": 10}},
        }
        with tempfile.TemporaryDirectory() as tmp:
            overlay = os.path.join(tmp, "runtime.json")
            yield RuntimeConfigManager(base, overlay_path=overlay)

    def test_reasoning_effort_accepted_and_stored(self):
        for mgr in self._manager():
            mgr.update_model_route(
                {"model": "m1", "providers": ["alpha"], "reasoning_effort": "high"}
            )
            route = mgr.config["models"]["routes"]["m1"]
            self.assertEqual(route["reasoning_effort"], "high")

    def test_reasoning_effort_invalid_rejected(self):
        for mgr in self._manager():
            with self.assertRaises(ConfigValidationError):
                mgr.update_model_route(
                    {"model": "m1", "providers": ["alpha"], "reasoning_effort": "extreme"}
                )

    def test_reasoning_effort_absent_preserves_existing(self):
        for mgr in self._manager():
            mgr.update_model_route(
                {"model": "m1", "providers": ["alpha"], "reasoning_effort": "low"}
            )
            mgr.update_model_route({"model": "m1", "providers": ["alpha"]})
            route = mgr.config["models"]["routes"]["m1"]
            self.assertEqual(route.get("reasoning_effort"), "low")

    def test_reasoning_effort_empty_clears(self):
        for mgr in self._manager():
            mgr.update_model_route(
                {"model": "m1", "providers": ["alpha"], "reasoning_effort": "low"}
            )
            mgr.update_model_route(
                {"model": "m1", "providers": ["alpha"], "reasoning_effort": ""}
            )
            route = mgr.config["models"]["routes"]["m1"]
            # Cleared via tombstone: either absent or explicitly None.
            self.assertFalse(route.get("reasoning_effort"))


class EmptyOutputFallbackFlag(unittest.TestCase):
    def test_default_enabled(self):
        self.assertTrue(sse2json._empty_output_fallback_enabled({}))

    def test_explicitly_disabled(self):
        cfg = {"routing": {"empty_visible_output_fallback": False}}
        self.assertFalse(sse2json._empty_output_fallback_enabled(cfg))


class ReasoningConversionAndCompatRetryTests(unittest.TestCase):
    def test_chat_to_anthropic_drops_conflicting_sampling_and_effort_config(self):
        from conversion_core import prepare_request

        result = prepare_request(
            "chat_completions",
            "anthropic_messages",
            {
                "model": "claude-sonnet-4-5",
                "messages": [{"role": "user", "content": "hi"}],
                "max_tokens": 8192,
                "temperature": 0.7,
                "top_p": 0.8,
                "reasoning_effort": "high",
            },
            resolve_model=lambda m: m,
        )
        payload = result.payload
        self.assertEqual(payload["thinking"], {"type": "enabled", "budget_tokens": 8191})
        self.assertNotIn("temperature", payload)
        self.assertNotIn("top_p", payload)
        self.assertNotIn("output_config", payload)

    def test_chat_and_responses_drop_disabled_effort_tokens(self):
        from conversion_core import prepare_request

        chat_off = prepare_request(
            "responses",
            "chat_completions",
            {"model": "gpt-5", "input": "hi", "reasoning": {"effort": "off"}},
            resolve_model=lambda m: m,
        ).payload
        self.assertNotIn("reasoning_effort", chat_off)

        resp_off = prepare_request(
            "chat_completions",
            "responses",
            {"model": "gpt-5", "messages": [{"role": "user", "content": "hi"}], "reasoning_effort": "none"},
            resolve_model=lambda m: m,
        ).payload
        self.assertNotIn("reasoning", resp_off)

        anth_off = prepare_request(
            "chat_completions",
            "anthropic_messages",
            {"model": "claude-sonnet-4-5", "messages": [{"role": "user", "content": "hi"}], "reasoning_effort": "off"},
            resolve_model=lambda m: m,
        ).payload
        self.assertNotIn("thinking", anth_off)

        anth_disabled = prepare_request(
            "chat_completions",
            "anthropic_messages",
            {"model": "claude-sonnet-4-5", "messages": [{"role": "user", "content": "hi"}], "reasoning": {"enabled": False}},
            resolve_model=lambda m: m,
        ).payload
        self.assertEqual(anth_disabled.get("thinking"), {"type": "disabled"})

    def test_anthropic_override_strips_conflicting_temperature_and_top_k(self):
        payload = {"max_tokens": 8192, "temperature": 0.5, "top_k": 40}
        sse2json._apply_reasoning_effort_override(
            payload, sse2json.ANTHROPIC, "test-model", _config_with_route("high")
        )
        self.assertIn("thinking", payload)
        self.assertNotIn("temperature", payload)
        self.assertNotIn("top_k", payload)

    def test_alternate_reasoning_payload_all_tiers(self):
        from parameter_compatibility import alternate_reasoning_payload

        # Tier 1: Anthropic thinking + temperature conflict keeps thinking
        res1 = alternate_reasoning_payload(
            {"model": "claude", "thinking": {"type": "enabled", "budget_tokens": 4096}, "temperature": 0.7},
            upstream_format="anthropic_messages",
            status=400,
            error_body='{"error":{"message":"temperature may only be set to 1 when thinking is enabled"}}',
        )
        self.assertIsNotNone(res1)
        self.assertEqual(res1[1], "thinking_sampling_strip_retry")
        self.assertIn("thinking", res1[0])
        self.assertNotIn("temperature", res1[0])

        # Tier 2: Anthropic output_config.effort rejected keeps thinking
        res2 = alternate_reasoning_payload(
            {"model": "claude", "thinking": {"type": "enabled", "budget_tokens": 4096}, "output_config": {"effort": "high"}},
            upstream_format="anthropic_messages",
            status=400,
            error_body='{"error":{"message":"output_config: Extra inputs are not permitted"}}',
        )
        self.assertIsNotNone(res2)
        self.assertEqual(res2[1], "output_config_strip_retry")
        self.assertIn("thinking", res2[0])
        self.assertNotIn("output_config", res2[0])

        # Tier 3: Invalid enum value downgrades xhigh -> high before stripping
        res3 = alternate_reasoning_payload(
            {"model": "o3", "reasoning_effort": "xhigh"},
            upstream_format="chat_completions",
            status=400,
            error_body='{"error":{"message":"Invalid value for reasoning_effort: expected one of low, medium, high"}}',
        )
        self.assertIsNotNone(res3)
        self.assertEqual(res3[1], "reasoning_effort_downgrade_retry")
        self.assertEqual(res3[0]["reasoning_effort"], "high")

        # Tier 4: Model does not support reasoning_effort -> strips cleanly
        res4 = alternate_reasoning_payload(
            {"model": "gpt-4o", "reasoning_effort": "high"},
            upstream_format="chat_completions",
            status=400,
            error_body='{"error":{"message":"Unrecognized request argument supplied: reasoning_effort"}}',
        )
        self.assertIsNotNone(res4)
        self.assertEqual(res4[1], "reasoning_field_strip_retry")
        self.assertNotIn("reasoning_effort", res4[0])

        # Tier 4 for Google thinkingConfig
        res_g = alternate_reasoning_payload(
            {"generationConfig": {"temperature": 0.7, "thinkingConfig": {"thinkingBudget": 8192}}},
            upstream_format="google_generate",
            status=400,
            error_body='{"error":{"message":"Thinking is not supported by this model (thinkingConfig invalid)"}}',
        )
        self.assertIsNotNone(res_g)
        self.assertEqual(res_g[1], "reasoning_field_strip_retry")
        self.assertNotIn("thinkingConfig", res_g[0]["generationConfig"])
        self.assertEqual(res_g[0]["generationConfig"]["temperature"], 0.7)

        # Unrelated 400 returns None (no false positives)
        res_none = alternate_reasoning_payload(
            {"model": "gpt-4o", "reasoning_effort": "high"},
            upstream_format="chat_completions",
            status=400,
            error_body='{"error":{"message":"model gpt-4o not found"}}',
        )
        self.assertIsNone(res_none)

    def test_request_json_compat_retry_progressive_downgrade_then_strip(self):
        import io
        from unittest.mock import patch
        from urllib.error import HTTPError
        from router import Attempt

        attempt = Attempt(
            request_id="req-compat-1",
            attempt_no=1,
            provider="alpha",
            key_index=0,
            key="sk-test",
            url="https://alpha.example/v1/chat/completions",
            headers={"Authorization": "Bearer sk-test"},
            provider_model="gpt-4o",
            upstream_format="chat_completions",
            canonical_model="gpt-4o",
        )
        seen_payloads = []

        def fake_request(_attempt, req_payload, **_kwargs):
            seen_payloads.append(dict(req_payload))
            if req_payload.get("reasoning_effort") == "xhigh":
                raise HTTPError(
                    attempt.url,
                    400,
                    "Bad Request",
                    {},
                    io.BytesIO(b'{"error":{"message":"Invalid value for reasoning_effort: expected one of low, medium, high"}}'),
                )
            if "reasoning_effort" in req_payload:
                raise HTTPError(
                    attempt.url,
                    400,
                    "Bad Request",
                    {},
                    io.BytesIO(b'{"error":{"message":"This model does not support reasoning_effort"}}'),
                )
            return {"id": "ok", "choices": []}, 12.0

        payload = {"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}], "reasoning_effort": "xhigh"}
        with patch.object(sse2json, "_request_json_once_with_timing", side_effect=fake_request):
            data = sse2json._request_json_with_compat_retry("req-compat-1", attempt, payload)

        self.assertEqual(data["id"], "ok")
        self.assertEqual(len(seen_payloads), 3)
        self.assertEqual(seen_payloads[0].get("reasoning_effort"), "xhigh")
        self.assertEqual(seen_payloads[1].get("reasoning_effort"), "high")
        self.assertNotIn("reasoning_effort", seen_payloads[2])
        self.assertNotIn("reasoning_effort", payload)


if __name__ == "__main__":
    unittest.main()
