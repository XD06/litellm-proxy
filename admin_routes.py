import collections
import hmac
import json
import re
import threading
import time
import traceback
import urllib.parse
from typing import Optional

# Process-level cache for the model-pricing batch endpoint. Keyed on the raw
# "models" query string; value is {"ts", "payload"}. See the endpoint handler
# for why this is critical (unknown-model fuzzy resolves were 8-16s per poll).
_MODEL_PRICING_CACHE: dict = {}
# Lock to prevent thundering-herd: when the cache expires, multiple concurrent
# dashboard poll threads would all miss, all build the fast_lookup index, and
# all write the cache simultaneously.  The lock ensures only one thread does
# the work; others wait and reuse the result.
_MODEL_PRICING_LOCK = threading.Lock()

# Brute-force throttle for admin auth: compare_digest hides key contents but
# does not rate-limit guessing. After _ADMIN_AUTH_FAIL_LIMIT failed attempts
# from one source IP within the window, further attempts from that IP are
# refused for _ADMIN_AUTH_BLOCK_S without even reaching the key comparison.
# ponytail: in-process OrderedDicts capped at 1024 IPs, oldest evicted; move
# to a shared store only if a multi-process deployment appears.
_ADMIN_AUTH_FAIL_LIMIT = 15
_ADMIN_AUTH_FAIL_WINDOW_S = 60.0
_ADMIN_AUTH_BLOCK_S = 60.0
_ADMIN_AUTH_TRACKED_IPS = 1024
_admin_auth_failures: "collections.OrderedDict[str, collections.deque]" = collections.OrderedDict()
_admin_auth_blocks: "collections.OrderedDict[str, float]" = collections.OrderedDict()
_admin_auth_lock = threading.Lock()


def _test_proxy_connectivity(proxy_url: str, target_url: str = "", timeout_s: float = 4.0) -> dict:
    from proxy_utils import normalize_proxy_url, is_socks_proxy

    proxy = normalize_proxy_url(str(proxy_url or "").strip())
    if not proxy:
        return {"ok": False, "error": "proxy is required"}
    target = str(target_url or "").strip() or "https://www.gstatic.com/generate_204"
    if not target.startswith(("http://", "https://")):
        return {"ok": False, "error": "target must be http or https"}
    timeout_s = max(1.0, min(10.0, float(timeout_s or 4.0)))
    started = time.perf_counter()
    resp = None
    try:
        import urllib3

        if is_socks_proxy(proxy):
            # SOCKS proxies require PySocks.  urllib3.contrib.socks provides
            # SOCKSProxyManager which has the same API as ProxyManager.
            try:
                from urllib3.contrib.socks import SOCKSProxyManager
            except ImportError:
                return {
                    "ok": False,
                    "error": "SOCKS proxy support requires PySocks (pip install pysocks)",
                    "elapsed_ms": round((time.perf_counter() - started) * 1000),
                    "proxy": proxy,
                    "target": target,
                }
            manager = SOCKSProxyManager(proxy, timeout=urllib3.Timeout(connect=timeout_s, read=timeout_s), retries=False)
        else:
            manager = urllib3.ProxyManager(proxy, timeout=urllib3.Timeout(connect=timeout_s, read=timeout_s), retries=False)
        resp = manager.request("GET", target, preload_content=False)
        status = int(getattr(resp, "status", 0) or 0)
        elapsed_ms = round((time.perf_counter() - started) * 1000)
        return {
            "ok": 200 <= status < 400,
            "status": status,
            "elapsed_ms": elapsed_ms,
            "proxy": proxy,
            "target": target,
        }
    except Exception as exc:
        return {
            "ok": False,
            "error": str(exc) or exc.__class__.__name__,
            "elapsed_ms": round((time.perf_counter() - started) * 1000),
            "proxy": proxy,
            "target": target,
        }
    finally:
        try:
            if resp is not None:
                resp.release_conn()
        except Exception:
            pass

class AdminRoutesMixin:
    def _admin_auth_blocked(self) -> bool:
        peer = self._auth_peer_ip()
        if not peer:
            return False
        now = time.monotonic()
        with _admin_auth_lock:
            until = _admin_auth_blocks.get(peer)
            if until and until > now:
                return True
            if until:
                _admin_auth_blocks.pop(peer, None)
            return False

    def _admin_auth_record_failure(self) -> None:
        peer = self._auth_peer_ip()
        if not peer:
            return
        now = time.monotonic()
        with _admin_auth_lock:
            window = _admin_auth_failures.setdefault(peer, collections.deque())
            _admin_auth_failures.move_to_end(peer)
            window.append(now)
            while window and window[0] <= now - _ADMIN_AUTH_FAIL_WINDOW_S:
                window.popleft()
            if len(window) >= _ADMIN_AUTH_FAIL_LIMIT:
                _admin_auth_blocks[peer] = now + _ADMIN_AUTH_BLOCK_S
                window.clear()
            while len(_admin_auth_failures) > _ADMIN_AUTH_TRACKED_IPS:
                _admin_auth_failures.popitem(last=False)
            while len(_admin_auth_blocks) > _ADMIN_AUTH_TRACKED_IPS:
                _admin_auth_blocks.popitem(last=False)

    def _admin_auth_reset(self) -> None:
        peer = self._auth_peer_ip()
        if not peer:
            return
        with _admin_auth_lock:
            _admin_auth_failures.pop(peer, None)
            _admin_auth_blocks.pop(peer, None)

    def _auth_peer_ip(self) -> str:
        try:
            if isinstance(getattr(self, "client_address", None), tuple) and self.client_address:
                return str(self.client_address[0])
        except Exception:
            pass
        return ""

    def _admin_authorized(self) -> bool:
        import sse2json as sse
        _admin_key = sse._admin_key
        _allow_query_admin_key = sse._allow_query_admin_key
        if self._admin_auth_blocked():
            return False
        expected = _admin_key()
        if not expected:
            return False
        supplied = self.headers.get("X-Admin-Key") or ""
        auth = self.headers.get("Authorization") or ""
        if auth.lower().startswith("bearer "):
            supplied = auth.split(" ", 1)[1].strip()
        if not supplied and _allow_query_admin_key():
            try:
                from urllib.parse import parse_qs, urlparse

                qs = parse_qs(urlparse(self.path).query or "")
                supplied = (qs.get("admin_key") or [""])[0]
            except Exception:
                supplied = ""
        if not supplied:
            self._admin_auth_record_failure()
            return False
        try:
            authorized = hmac.compare_digest(str(supplied), expected)
        except TypeError:
            # compare_digest only accepts ASCII str; a non-ASCII supplied key
            # can never equal an ASCII admin key, and a non-ASCII admin key
            # could never have been used against this endpoint anyway.
            authorized = False
        if authorized:
            self._admin_auth_reset()
        else:
            self._admin_auth_record_failure()
        return authorized

    def _audit_admin_event(
        self,
        action: str,
        *,
        target: str = "",
        detail: Optional[dict] = None,
        status: str = "success",
        error: str = "",
    ) -> None:
        import sse2json as sse
        AUDIT = sse.AUDIT
        try:
            source_ip = ""
            if isinstance(getattr(self, "client_address", None), tuple) and self.client_address:
                source_ip = str(self.client_address[0])
            AUDIT.record(
                action,
                target=target,
                status=status,
                detail=detail or {},
                error=error,
                source_ip=source_ip,
                path=str(getattr(self, "path", "") or ""),
            )
        except Exception:
            pass

    def _resp_admin(self, endpoint: str):
        import sse2json as sse
        CONFIG_MANAGER = sse.CONFIG_MANAGER
        OBSERVABILITY = sse.OBSERVABILITY
        AUDIT = sse.AUDIT
        CONVERSION_DIAGNOSTICS = sse.CONVERSION_DIAGNOSTICS
        ROUTER = sse.ROUTER
        CONFIG = sse.CONFIG
        scheduler_policy = sse.scheduler_policy
        model_registry = sse.model_registry
        load_base_config = sse.load_base_config
        _refresh_models_after_config_change = sse._refresh_models_after_config_change
        _apply_runtime_config = sse._apply_runtime_config
        _clear_diagnostic_log = sse._clear_diagnostic_log
        fetch_provider_models = sse.fetch_provider_models
        probe_provider_key = sse.probe_provider_key
        fetch_upstream_models = sse.fetch_upstream_models
        _model_capabilities_snapshot = sse._model_capabilities_snapshot
        _save_router_state = sse._save_router_state
        ConfigValidationError = sse.ConfigValidationError
        _request_filter_payload = sse._request_filter_payload

        if not self._admin_authorized():
            return self._resp_json({"error": {"message": "admin auth required"}}, 403)
        if endpoint == "status":
            history_dropped = 0
            try:
                history_dropped = int(OBSERVABILITY._history.dropped_count())
            except Exception:
                pass
            # Include zero-config and provider-preset info so the dashboard
            # can render its guided onboarding experience.
            from config_loader import PROVIDER_ENV_PRESETS, ZERO_CONFIG_ACTIVE
            return self._resp_json(
                {
                    "status": "ok",
                    "metrics": OBSERVABILITY.snapshot_lite(),
                    "router": ROUTER.snapshot(),
                    "policy": scheduler_policy.policy_snapshot(CONFIG),
                    "history_dropped": history_dropped,
                    "models_version": model_registry.models_version(),
                    "zero_config": bool(ZERO_CONFIG_ACTIVE),
                    "provider_presets": [
                        {
                            "env_var": env_var,
                            "name": preset["name"],
                            "base_url": preset["base_url"],
                            "formats": list(preset.get("formats", {}).keys()),
                            "priority": preset.get("priority", 0),
                        }
                        for env_var, preset in PROVIDER_ENV_PRESETS.items()
                    ],
                }
            )
        if endpoint == "router/snapshot":
            # Runtime provider/key availability only. Keep this separate from
            # /status so the dashboard can refresh mutable router state on its
            # short polling cadence without re-fetching static admin metadata.
            return self._resp_json(ROUTER.snapshot())
        if endpoint == "metrics":
            # Lightweight poll payload: counters + failure_summary + active,
            # without the heavy recent_requests array. Use metrics/full when
            # the raw recent request ring is needed (requests view, export).
            #
            # models_version is a monotonic counter bumped whenever
            # provider_model_capabilities change. The frontend compares it
            # against its last-seen value to decide whether to re-fetch
            # /-/admin/models/capabilities without pulling that heavier
            # payload on every 5-second poll.
            payload = OBSERVABILITY.snapshot_lite()
            payload["models_version"] = model_registry.models_version()
            # Include real-time idle-health-checker state so the frontend can
            # show the current probe cadence tier and when the next probe is
            # expected — not just the tier from the last probe event.
            try:
                import time as _time
                from sse2json import _idle_tier_info, _idle_probe_schedule
                _last_fin = OBSERVABILITY.last_request_finished_at()
                _now = _time.time()
                _tier, _interval = _idle_tier_info(_last_fin, _now, CONFIG)
                # Use the idle checker's *actual* scheduled interval (stored
                # when the loop computed it) instead of recomputing a fresh
                # random value on every poll.  This makes the frontend's
                # "cadence" display a stable countdown that decreases over
                # time, rather than jumping randomly every 5 seconds.
                _sched_interval = _idle_probe_schedule.get("interval_s", 0.0)
                _sched_at = _idle_probe_schedule.get("computed_at", 0.0)
                if _sched_interval > 0 and _sched_at > 0:
                    _elapsed = _now - _sched_at
                    _remaining = max(0, _sched_interval - _elapsed)
                    _next_probe = int(_remaining)
                else:
                    _next_probe = int(_interval)
                payload["idle_state"] = {
                    "tier": _tier,
                    "next_probe_in_s": _next_probe,
                    "last_request_finished_at": _last_fin,
                    "idle_seconds": int(_now - _last_fin) if _last_fin > 0 else -1,
                }
            except Exception:
                pass
            # Include patrol health checker schedule state so the dashboard
            # can show last/next run times and a "run now" button.
            try:
                from sse2json import _patrol_schedule_snapshot
                payload["patrol_state"] = _patrol_schedule_snapshot()
            except Exception:
                pass
            return self._resp_json(payload)
        if endpoint == "metrics/full":
            return self._resp_json(OBSERVABILITY.snapshot())
        if endpoint == "provider-activity":
            # Default: aggregate stats only (no per-event list). The events
            # list is only needed by the provider drawer's recent-activity
            # panel, so it is fetched on demand per provider via
            # provider-activity/{name} instead of on every 5s poll.
            params = self._query_params()
            include_events = str(params.get("include_events", "")).lower() in ("1", "true", "yes")
            limit = int(params.get("limit", 60) or 60)
            act_key = (
                "admin_provider_activity",
                id(OBSERVABILITY),
                getattr(OBSERVABILITY, "_provider_activity_version", 0),
                getattr(OBSERVABILITY, "_probe_version", 0),
                limit,
                include_events,
            )
            return self._resp_json_cached(
                act_key,
                lambda: {
                    "providers": OBSERVABILITY.provider_activity_summary(
                        limit=limit,
                        include_events=include_events,
                    )
                },
                etag=True,
            )
        if endpoint.startswith("provider-activity/"):
            # Single-provider recent activity with the full event list, for the
            # provider drawer. Bounded to one provider so the payload stays
            # small even when many providers have activity.
            name = endpoint.split("/", 1)[1]
            params = self._query_params()
            entry = OBSERVABILITY.provider_activity_for(
                name, limit=int(params.get("limit", 60) or 60)
            )
            return self._resp_json({"provider": name, "activity": entry})
        if endpoint == "health/scores":
            # Per-provider health scores (0–100) combining success rate,
            # latency, key availability, and cooldown state. Used by the
            # dashboard's failover health overview widget.
            router_snap = ROUTER.snapshot()
            scores = OBSERVABILITY.provider_health_scores(router_snapshot=router_snap)
            # Feed scores back to the router for auto routing mode.
            ROUTER.update_health_scores(scores)
            return self._resp_json(scores)
        if endpoint == "routing":
            return self._resp_json(
                {
                    "router": ROUTER.snapshot(),
                    "policy": scheduler_policy.policy_snapshot(CONFIG),
                },
                etag=True,
            )
        if endpoint == "models/capabilities":
            caps_map = (CONFIG.get("models") or {}).get("provider_model_capabilities") or {}
            key_caps_map = (CONFIG.get("models") or {}).get("provider_key_model_capabilities") or {}
            caps_key = (
                "admin_models_caps",
                id(CONFIG),
                model_registry.models_version(),
                model_registry.get_config_version(),
                tuple((str(k), id(v)) for k, v in caps_map.items()) if isinstance(caps_map, dict) else (),
                tuple((str(k), id(v)) for k, v in key_caps_map.items()) if isinstance(key_caps_map, dict) else (),
            )
            return self._resp_json_cached(caps_key, _model_capabilities_snapshot, etag=True)
        if endpoint == "models/discovery-status":
            return self._resp_json(sse._discovery_status())
        if endpoint == "config":
            cfg_key = (
                "admin_config",
                id(CONFIG_MANAGER),
                id(CONFIG_MANAGER.config),
                getattr(CONFIG_MANAGER, "_revision", 0),
                getattr(CONFIG_MANAGER, "_revision_epoch_ms", 0),
            )
            return self._resp_json_cached(cfg_key, CONFIG_MANAGER.snapshot, etag=True)
        if endpoint == "config/overlay":
            ov_key = (
                "admin_overlay",
                id(CONFIG_MANAGER),
                id(CONFIG_MANAGER.overlay),
                getattr(CONFIG_MANAGER, "_revision", 0),
                getattr(CONFIG_MANAGER, "_revision_epoch_ms", 0),
            )
            return self._resp_json_cached(ov_key, CONFIG_MANAGER.overlay_snapshot, etag=True)
        if endpoint == "audit":
            params = self._query_params()
            return self._resp_json(AUDIT.list(limit=params.get("limit", 50)), etag=True)
        if endpoint == "client-keys":
            CLIENT_KEYS = sse.CLIENT_KEYS
            return self._resp_json(CLIENT_KEYS.list_keys())
        if endpoint == "client-keys/catalog":
            # Read-only provider/model tree for the client-key scope picker.
            # Same snapshot as GET /v1/models, but never filtered by a key.
            return self._resp_json(
                model_registry.client_key_model_catalog(CONFIG, ROUTER)
            )
        if endpoint == "conversion-diagnostics":
            return self._resp_json(CONVERSION_DIAGNOSTICS.status())
        if endpoint == "conversion-diagnostics/records":
            try:
                limit = int(self._query_params().get("limit", 20) or 20)
            except (TypeError, ValueError):
                limit = 20
            return self._resp_json({"items": CONVERSION_DIAGNOSTICS.tail(limit=limit)})
        if endpoint == "conversion-diagnostics/export":
            payload = CONVERSION_DIAGNOSTICS.export_bytes()
            filename = time.strftime("conversion-errors-%Y%m%d-%H%M%S.jsonl", time.gmtime())
            return self._resp_bytes(
                payload,
                content_type="application/x-ndjson; charset=utf-8",
                extra_headers={"Content-Disposition": f'attachment; filename="{filename}"'},
            )
        if endpoint == "requests":
            filters = self._query_params()
            limit = filters.pop("limit", 50)
            offset = filters.pop("offset", 0)
            return self._resp_json(OBSERVABILITY.list_requests(filters=filters, limit=limit, offset=offset))
        if endpoint == "models/usage":
            params = self._query_params()
            try:
                return self._resp_json(
                    OBSERVABILITY.model_usage(
                        range_name=params.get("range", "7d"),
                        query=params.get("query", ""),
                        sort=params.get("sort", "calls"),
                        order=params.get("order", "desc"),
                        limit=params.get("limit", 50),
                        offset=params.get("offset", 0),
                        start=params.get("start"),
                        end=params.get("end"),
                        provider=params.get("provider", ""),
                        client_format=params.get("client_format", ""),
                    )
                )
            except ValueError as exc:
                return self._resp_json({"error": {"message": str(exc)}}, 400)
        if endpoint == "usage-statistics/summary":
            params = self._query_params()
            try:
                return self._resp_json(
                    OBSERVABILITY.usage_statistics_summary(
                        range_name=params.get("range", "7d"),
                        start=params.get("start"),
                        end=params.get("end"),
                        filters=params,
                    )
                )
            except ValueError as exc:
                return self._resp_json({"error": {"message": str(exc)}}, 400)
        if endpoint == "usage-statistics/timeseries":
            params = self._query_params()
            try:
                return self._resp_json(
                    OBSERVABILITY.usage_statistics_timeseries(
                        range_name=params.get("range", "7d"),
                        start=params.get("start"),
                        end=params.get("end"),
                        filters=params,
                        resolution=params.get("resolution", "auto"),
                        metric=params.get("metric", "tokens"),
                    )
                )
            except ValueError as exc:
                return self._resp_json({"error": {"message": str(exc)}}, 400)
        if endpoint == "usage-statistics/breakdown":
            params = self._query_params()
            try:
                return self._resp_json(
                    OBSERVABILITY.usage_statistics_breakdown(
                        range_name=params.get("range", "7d"),
                        start=params.get("start"),
                        end=params.get("end"),
                        filters=params,
                        group_by=params.get("group_by", "model"),
                        sort=params.get("sort", "requests"),
                        order=params.get("order", "desc"),
                        limit=params.get("limit", 20),
                        offset=params.get("offset", 0),
                    )
                )
            except ValueError as exc:
                return self._resp_json({"error": {"message": str(exc)}}, 400)
        if endpoint == "usage-statistics/dimensions":
            return self._resp_json(OBSERVABILITY.usage_statistics_dimensions())
        if endpoint.startswith("models/usage/"):
            params = self._query_params()
            client_model = urllib.parse.unquote(endpoint.split("models/usage/", 1)[1])
            try:
                detail = OBSERVABILITY.model_usage_detail(
                    client_model,
                    range_name=params.get("range", "7d"),
                    start=params.get("start"),
                    end=params.get("end"),
                    provider=params.get("provider", ""),
                    client_format=params.get("client_format", ""),
                )
            except ValueError as exc:
                return self._resp_json({"error": {"message": str(exc)}}, 400)
            if detail is None:
                return self._resp_json({"error": {"message": f"unknown model usage: {client_model}"}}, 404)
            try:
                support = detail.get("current_support") or []
                names = [str(entry.get("provider") or "") for entry in support]
                overview = ROUTER.model_routing_overview(client_model, names)
                per_provider = overview.pop("providers", {}) or {}
                detail["routing_overview"] = overview
                for entry in support:
                    info = per_provider.get(str(entry.get("provider") or ""))
                    if isinstance(info, dict):
                        entry.update(info)
                support.sort(
                    key=lambda entry: (
                        0 if entry.get("available") else 1,
                        -int(entry.get("effective_priority", 0) or 0),
                        entry.get("route_order") if entry.get("route_order") is not None else 1 << 30,
                        str(entry.get("provider") or ""),
                    )
                )
                # Live dry-run of the router: the exact candidate order a request
                # arriving right now would try (rotation state is not consumed).
                path = ROUTER.preview_model_routing(client_model)
                for step in path:
                    info = per_provider.get(str(step.get("provider") or ""))
                    if isinstance(info, dict):
                        step["effective_priority"] = info.get("effective_priority")
                        step["priority_source"] = info.get("priority_source")
                        step["auto_adjusted"] = info.get("auto_adjusted")
                        step["available_key_count"] = info.get("available_key_count")
                        step["key_count"] = info.get("key_count")
                detail["routing_path"] = path
            except Exception:
                pass
            return self._resp_json(detail)
        if endpoint.startswith("requests/"):
            request_id = endpoint.split("/", 1)[1]
            detail = OBSERVABILITY.get_request(request_id)
            if detail is None:
                return self._resp_json({"error": {"message": f"unknown request: {request_id}"}}, 404)
            return self._resp_json(detail)
        if endpoint == "metrics/timeseries":
            params = self._query_params()
            return self._resp_json(
                OBSERVABILITY.timeseries(
                    bucket_s=params.get("bucket_s", 60),
                    buckets=params.get("buckets", 30),
                )
            )
        if endpoint == "model-pricing":
            # Batch read-only pricing lookup from the local AA cache. NEVER
            # triggers a network fetch (unlike model-summary/{slug}), so it is
            # safe to call from the dashboard on every status poll. Models not
            # in the cache simply return no pricing.
            params = self._query_params()
            requested = str(params.get("models") or "").strip()
            # Process-level TTL cache keyed on the sorted candidate set. The
            # dashboard polls this every ~5s with a nearly-identical model list,
            # and resolving unknown models via the fuzzy AA index is O(n) each
            # (~80ms * 100+ unknowns = 8-16s per call). Caching the resolved
            # payload for a short window keeps the poll cheap and stops these
            # expensive calls from saturating the worker pool under tab switches.
            import time as _time
            cache_ttl = 30
            now = _time.time()
            cache_key = requested
            cached_entry = _MODEL_PRICING_CACHE.get(cache_key)
            if cached_entry and (now - cached_entry["ts"]) < cache_ttl:
                return self._resp_json(cached_entry["payload"])
            # Acquire lock to prevent thundering-herd: multiple concurrent
            # poll threads all miss the cache and would each build the
            # fast_lookup index (~80ms) + resolve candidates independently.
            # With the lock, only one thread does the work; others wait,
            # then double-check the cache before proceeding.
            with _MODEL_PRICING_LOCK:
                cached_entry = _MODEL_PRICING_CACHE.get(cache_key)
                if cached_entry and (_time.time() - cached_entry["ts"]) < cache_ttl:
                    return self._resp_json(cached_entry["payload"])
                try:
                    from artificial_analysis_api import aa
                    # Ensure the in-memory slug index is populated from the local
                    # model_index.json. Without this, _index.resolve() always
                    # returns None because resolve() does not lazy-load. This is a
                    # pure local file read, no network.
                    try:
                        aa._index.load_local()
                    except Exception:
                        pass
                    pricing_by_model = {}
                    # Build the candidate model set: either the caller-supplied
                    # comma-separated list, or every slug that has a cached file.
                    # Cap the candidate count so a single dashboard poll cannot
                    # trigger hundreds of O(n) fuzzy resolves for unknown models.
                    MAX_PRICING_CANDIDATES = 80
                    if requested:
                        candidates = [m.strip() for m in requested.split(",") if m.strip()][:MAX_PRICING_CANDIDATES]
                        truncated = len([m for m in requested.split(",") if m.strip()]) > MAX_PRICING_CANDIDATES
                    else:
                        candidates = []
                        try:
                            for slug in (aa._cache.list_slugs() if hasattr(aa._cache, "list_slugs") else []):
                                candidates.append(slug)
                        except Exception:
                            pass
                        truncated = False

                    # Build a fast reverse-lookup index ONCE instead of calling
                    # _index.resolve() per candidate (which rebuilds name_to_slug
                    # and runs O(n) fuzzy matching every time). For 200 candidates
                    # this cuts the endpoint from ~6s to a few ms.
                    models_map = getattr(aa._index, "_models", {}) or {}
                    try:
                        cached_slugs = list(aa._cache.list_slugs()) if hasattr(aa._cache, "list_slugs") else []
                    except Exception:
                        cached_slugs = []
                    fast_lookup = {}  # normalized_key -> slug
                    for slug, short_name in models_map.items():
                        raw_keys = (slug, slug.lower(), short_name, short_name.lower() if short_name else "")
                        normalized_keys = tuple(
                            re.sub(r"[^a-z0-9]+", "-", str(key).lower()).strip("-")
                            for key in raw_keys if key
                        )
                        for k in (*raw_keys, *normalized_keys):
                            if k and k not in fast_lookup:
                                fast_lookup[k] = slug
                    # Cached summaries are independently durable from the AA
                    # index. Include their slugs so a newly cached model is
                    # immediately visible even while the index refresh lags.
                    for slug in cached_slugs:
                        raw_keys = (slug, str(slug).lower())
                        normalized_keys = tuple(
                            re.sub(r"[^a-z0-9]+", "-", str(key).lower()).strip("-")
                            for key in raw_keys if key
                        )
                        for k in (*raw_keys, *normalized_keys):
                            if k and k not in fast_lookup:
                                fast_lookup[k] = slug

                    def fast_resolve(query):
                        q = (query or "").strip().lower()
                        if not q:
                            return None
                        if q in fast_lookup:
                            return fast_lookup[q]
                        # Try last path segment (e.g. "Pro/Qwen/Qwen3-32B" -> "Qwen3-32B").
                        last = re.split(r"[/\s]+", q)[-1]
                        if last != q and last in fast_lookup:
                            return fast_lookup[last]
                        # Normalized form of the full query (separators -> dash).
                        norm = re.sub(r"[^a-z0-9]+", "-", q).strip("-")
                        if norm and norm in fast_lookup:
                            return fast_lookup[norm]
                        # Normalized form of the last segment alone (e.g.
                        # "Pro/deepseek-ai/DeepSeek-V3.2" -> last="DeepSeek-V3.2"
                        # -> norm="deepseek-v3-2").
                        last_norm = re.sub(r"[^a-z0-9]+", "-", last).strip("-")
                        if last_norm and last_norm != norm and last_norm in fast_lookup:
                            return fast_lookup[last_norm]
                        # 确定性分级映射兜底（别名/单家族默认/子串唯一，如
                        # qwen-3.8-flash -> qwen3-8-flash-next、Qwen3-32B ->
                        # qwen3-32b-instruct），与 model-summary 同一管线。
                        # 注意：这里故意只用确定性级，不含 SequenceMatcher
                        # 近似级——价格错配比缺价格危害大，且慢路径会让每次
                        # 轮询退化回秒级。近似查询请走 model-summary（带标记）。
                        try:
                            from artificial_analysis_api.index import (
                                resolve_deterministic as _aa_resolve_det,
                            )
                            _pool = dict(models_map)
                            for _s in cached_slugs:
                                _pool.setdefault(_s, "")
                            _slug, _kind = _aa_resolve_det(_pool, query)
                            if _slug:
                                return _slug
                        except Exception:
                            pass
                        return None

                    for model in candidates:
                        try:
                            slug = fast_resolve(model)
                            if not slug:
                                pricing_by_model[model] = {"available": False, "reason": "unresolved"}
                                continue
                            cached = aa._cache.get(slug)
                            if isinstance(cached, dict) and isinstance(cached.get("pricing"), dict):
                                p = cached["pricing"]
                                entry = {
                                    "available": True,
                                    "slug": slug,
                                    "input": p.get("input"),
                                    "output": p.get("output"),
                                    "cache_hit": p.get("cache_hit"),
                                    "cache_read_per_million": p.get("cache_hit"),
                                    "cache_write_per_million": p.get("cache_write"),
                                    "cache_write_estimated": p.get("cache_write") is None,
                                    "blended_per_million": (cached.get("price_blended") or {}).get("price_per_1m_tokens"),
                                }
                                # Index under BOTH the queried name and the slug, so
                                # the frontend can look up pricing by either the raw
                                # union id (e.g. "Pro/Qwen/Qwen3-32B") or the display
                                # label / slug (e.g. "Qwen3-32B" / "qwen3-32b-instruct").
                                pricing_by_model[model] = entry
                                if slug and slug not in pricing_by_model:
                                    pricing_by_model[slug] = entry
                            else:
                                pricing_by_model[model] = {"available": False, "reason": "not_cached", "slug": slug}
                        except Exception:
                            pricing_by_model[model] = {"available": False, "reason": "error"}
                    payload = {"pricing": pricing_by_model}
                    if truncated:
                        payload["truncated"] = True
                    # Store in the TTL cache. Bound the cache size to avoid unbounded
                    # growth if many distinct model sets are queried over time.
                    _MODEL_PRICING_CACHE[cache_key] = {"ts": _time.time(), "payload": payload}
                    if len(_MODEL_PRICING_CACHE) > 64:
                        # Evict the oldest entries by timestamp.
                        for k, _v in sorted(_MODEL_PRICING_CACHE.items(), key=lambda kv: kv[1]["ts"])[: len(_MODEL_PRICING_CACHE) - 64]:
                            _MODEL_PRICING_CACHE.pop(k, None)
                    return self._resp_json(payload)
                except Exception as e:
                    return self._resp_json({"error": {"message": str(e)}}, 500)
        if endpoint.startswith("model-summary/"):
            from urllib.parse import unquote
            model_slug = unquote(endpoint.split("/", 1)[1])
            params = self._query_params()
            refresh = params.get("refresh") == "true"
            proxy = params.get("proxy")
            try:
                from artificial_analysis_api import aa
                result = aa.get(model_slug, proxy=proxy, refresh=refresh)
                return self._resp_json(result)
            except Exception as e:
                import traceback
                traceback.print_exc()
                return self._resp_json({"error": str(e)}, 500)
        return self._resp_json({"error": {"message": f"unknown admin endpoint: {endpoint}"}}, 404)

    def _query_params(self) -> dict:
        try:
            from urllib.parse import parse_qs, urlparse

            qs = parse_qs(urlparse(self.path).query or "")
            return {
                str(k): str((v or [""])[0])
                for k, v in qs.items()
                if str(k).lower() != "admin_key"
            }
        except Exception:
            return {}

    def _resp_admin_mutation(self, endpoint: str):
        import sse2json as sse
        CONFIG_MANAGER = sse.CONFIG_MANAGER
        OBSERVABILITY = sse.OBSERVABILITY
        AUDIT = sse.AUDIT
        CONVERSION_DIAGNOSTICS = sse.CONVERSION_DIAGNOSTICS
        ROUTER = sse.ROUTER
        CONFIG = sse.CONFIG
        scheduler_policy = sse.scheduler_policy
        model_registry = sse.model_registry
        load_base_config = sse.load_base_config
        _refresh_models_after_config_change = sse._refresh_models_after_config_change
        _apply_runtime_config = sse._apply_runtime_config
        _clear_diagnostic_log = sse._clear_diagnostic_log
        fetch_provider_models = sse.fetch_provider_models
        probe_provider_key = sse.probe_provider_key
        fetch_upstream_models = sse.fetch_upstream_models
        _model_capabilities_snapshot = sse._model_capabilities_snapshot
        _save_router_state = sse._save_router_state
        ConfigValidationError = sse.ConfigValidationError
        _request_filter_payload = sse._request_filter_payload

        if not self._admin_authorized():
            return self._resp_json({"error": {"message": "admin auth required"}}, 403)

        from urllib.parse import unquote
        parts = [unquote(p) for p in str(endpoint or "").strip("/").split("/") if p]
        body = None

        CLIENT_KEYS = sse.CLIENT_KEYS
        from client_key_store import ClientKeyError, parse_quota_tokens

        if parts == ["client-keys"]:
            body = self._read_json_body()
            if isinstance(body, tuple):
                return self._resp_json(body[0], body[1])
            try:
                raw_quota = (body or {}).get("quota_tokens")
                if raw_quota is None:
                    raw_quota = (body or {}).get("quota")
                record, full_key = CLIENT_KEYS.create_key(
                    name=(body or {}).get("name") or "",
                    quota_tokens=parse_quota_tokens(raw_quota),
                    rpm=int((body or {}).get("rpm") or 0),
                    models=(body or {}).get("models", "*"),
                    expires=(body or {}).get("expires"),
                )
            except (ClientKeyError, TypeError, ValueError) as e:
                return self._resp_json({"error": {"message": str(e)}}, 400)
            self._audit_admin_event(
                "client_key_created",
                target=str(record.get("name") or record.get("id")),
                detail={"id": record.get("id"), "quota_tokens": record.get("quota_tokens"), "rpm": record.get("rpm")},
            )
            # The full key is returned exactly once; only its hash is stored.
            return self._resp_json({"action": "client_key_created", "key": record, "full_key": full_key})

        if len(parts) == 3 and parts[0] == "client-keys" and parts[2] in ("delete", "reset-usage"):
            try:
                key_id = int(parts[1])
            except (TypeError, ValueError):
                return self._resp_json({"error": {"message": f"invalid key id: {parts[1]}"}}, 400)
            try:
                if parts[2] == "delete":
                    result = CLIENT_KEYS.delete_key(key_id)
                    self._audit_admin_event("client_key_deleted", target=str(key_id), detail={})
                else:
                    result = CLIENT_KEYS.reset_usage(key_id)
                    self._audit_admin_event("client_key_usage_reset", target=str(key_id), detail={})
            except ClientKeyError as e:
                return self._resp_json({"error": {"message": str(e)}}, e.status)
            return self._resp_json(result)

        if parts == ["proxy", "test"]:
            body = self._read_json_body()
            if isinstance(body, tuple):
                return self._resp_json(body[0], body[1])
            result = _test_proxy_connectivity(
                str((body or {}).get("proxy") or "").strip(),
                target_url=str((body or {}).get("target") or "").strip(),
                timeout_s=float((body or {}).get("timeout_s") or 4.0),
            )
            self._audit_admin_event(
                "proxy_tested",
                target="proxy",
                status="ok" if result.get("ok") else "failed",
                detail={"ok": bool(result.get("ok")), "status": result.get("status"), "elapsed_ms": result.get("elapsed_ms")},
                error=str(result.get("error") or ""),
            )
            return self._resp_json({"action": "proxy_tested", "result": result})

        if parts == ["models", "test"]:
            body = self._read_json_body()
            if isinstance(body, tuple):
                return self._resp_json(body[0], body[1])
            provider = str((body or {}).get("provider") or "").strip()
            model = str((body or {}).get("model") or "").strip()
            raw_key_index = (body or {}).get("key_index")
            try:
                key_index = int(raw_key_index) if raw_key_index is not None else 0
            except (TypeError, ValueError):
                key_index = 0
            if not provider or not model:
                return self._resp_json({"error": {"message": "provider and model are required"}}, 400)
            # Reuses the deduplicated key-probe machinery: minimal real request,
            # 15s budget, sanitized errors, observability records kept out of
            # the client request history noise via endpoint="key_test".
            result = probe_provider_key(provider, key_index, model=model)
            self._audit_admin_event(
                "model_tested",
                target=f"{provider}/{model}",
                status="ok" if result.get("ok") else "failed",
                detail={
                    "ok": bool(result.get("ok")),
                    "format": result.get("format"),
                    "upstream_model": result.get("upstream_model"),
                    "latency_ms": result.get("latency_ms"),
                    "http_status": result.get("http_status"),
                    "error_type": result.get("error_type"),
                },
                error=str(result.get("error") or ""),
            )
            return self._resp_json({"action": "model_tested", "provider": provider, "model": model, "result": result})

        if parts == ["requests", "clear"]:
            body = self._read_json_body()
            if isinstance(body, tuple):
                return self._resp_json(body[0], body[1])
            confirm = str((body or {}).get("confirm") or "").strip()
            if confirm != "clear_request_history":
                self._audit_admin_event(
                    "request_history_clear_failed",
                    target="requests",
                    status="failed",
                    error="confirmation required",
                )
                return self._resp_json({"error": {"message": "confirm must be clear_request_history"}}, 400)
            result = OBSERVABILITY.clear_history()
            if bool((body or {}).get("include_diagnostics", True)):
                result["diagnostics"] = _clear_diagnostic_log()
            self._audit_admin_event(
                "request_history_cleared",
                target="requests",
                detail={
                    "history_requests_deleted": (result.get("history") or {}).get("requests_deleted", 0),
                    "diagnostics_cleared": bool((result.get("diagnostics") or {}).get("cleared")),
                },
            )
            return self._resp_json({"action": "request_history_cleared", **result})

        if parts == ["conversion-diagnostics", "clear"]:
            body = self._read_json_body()
            if isinstance(body, tuple):
                return self._resp_json(body[0], body[1])
            if str((body or {}).get("confirm") or "").strip() != "clear_conversion_diagnostics":
                return self._resp_json(
                    {"error": {"message": "confirm must be clear_conversion_diagnostics"}},
                    400,
                )
            result = CONVERSION_DIAGNOSTICS.clear()
            self._audit_admin_event(
                "conversion_diagnostics_cleared",
                target="conversion_diagnostics",
                detail=result,
            )
            return self._resp_json({"action": "conversion_diagnostics_cleared", **result})

        if parts == ["usage-statistics", "clear"]:
            body = self._read_json_body()
            if isinstance(body, tuple):
                return self._resp_json(body[0], body[1])
            confirm = str((body or {}).get("confirm") or "").strip()
            if confirm != "clear_usage_statistics":
                self._audit_admin_event(
                    "usage_statistics_clear_failed",
                    target="usage_statistics",
                    status="failed",
                    error="confirmation required",
                )
                return self._resp_json(
                    {"error": {"message": "confirm must be clear_usage_statistics"}},
                    400,
                )
            result = OBSERVABILITY.clear_usage_statistics()
            self._audit_admin_event(
                "usage_statistics_cleared",
                target="usage_statistics",
                detail={
                    "generation": result.get("generation", 0),
                    "statistics_started_at": result.get("statistics_started_at", 0),
                    "rows_deleted": result.get("rows_deleted", 0),
                },
            )
            return self._resp_json({"action": "usage_statistics_cleared", **result})

        if parts == ["requests", "delete"]:
            body = self._read_json_body()
            if isinstance(body, tuple):
                return self._resp_json(body[0], body[1])
            confirm = str((body or {}).get("confirm") or "").strip()
            if confirm != "delete_request_records":
                self._audit_admin_event(
                    "request_records_delete_failed",
                    target="requests",
                    status="failed",
                    error="confirmation required",
                )
                return self._resp_json({"error": {"message": "confirm must be delete_request_records"}}, 400)
            request_ids = (body or {}).get("request_ids")
            if not isinstance(request_ids, list):
                return self._resp_json({"error": {"message": "request_ids must be a list"}}, 400)
            result = OBSERVABILITY.delete_requests(request_ids)
            self._audit_admin_event(
                "request_records_deleted",
                target="requests",
                detail={
                    "requested": len(request_ids),
                    "history_requests_deleted": (result.get("history") or {}).get("requests_deleted", 0),
                    "memory_recent_deleted": (result.get("memory") or {}).get("recent_requests_deleted", 0),
                },
            )
            return self._resp_json({"action": "request_records_deleted", **result})

        if parts == ["requests", "delete-matching"]:
            body = self._read_json_body()
            if isinstance(body, tuple):
                return self._resp_json(body[0], body[1])
            confirm = str((body or {}).get("confirm") or "").strip()
            if confirm != "delete_matching_request_records":
                self._audit_admin_event(
                    "request_matching_delete_failed",
                    target="requests",
                    status="failed",
                    error="confirmation required",
                )
                return self._resp_json({"error": {"message": "confirm must be delete_matching_request_records"}}, 400)
            filters = _request_filter_payload((body or {}).get("filters") or {})
            if not filters:
                return self._resp_json({"error": {"message": "at least one filter is required"}}, 400)
            result = OBSERVABILITY.delete_matching_requests(filters)
            history_error = (result.get("history") or {}).get("error")
            if history_error:
                return self._resp_json({"error": {"message": str(history_error)}}, 400)
            self._audit_admin_event(
                "request_matching_records_deleted",
                target="requests",
                detail={
                    "filters": filters,
                    "history_requests_deleted": (result.get("history") or {}).get("requests_deleted", 0),
                    "memory_recent_deleted": (result.get("memory") or {}).get("recent_requests_deleted", 0),
                },
            )
            return self._resp_json({"action": "request_matching_records_deleted", "filters": filters, **result})

        if parts == ["models", "routes", "delete"]:
            body = self._read_json_body()
            if isinstance(body, tuple):
                return self._resp_json(body[0], body[1])
            try:
                model = str((body or {}).get("model") or "").strip()
                CONFIG_MANAGER.delete_model_route(model)
                _apply_runtime_config(CONFIG_MANAGER.config, defer_state_save=True)
                self._audit_admin_event("model_route_deleted", target=model, detail={"model": model})
                return self._resp_json({"action": "model_route_deleted", "model": model, "config": CONFIG_MANAGER.snapshot()})
            except ConfigValidationError as e:
                self._audit_admin_event(
                    "model_route_delete_failed",
                    target=str((body or {}).get("model") or ""),
                    status="failed",
                    detail=body or {},
                    error=str(e),
                )
                return self._resp_json({"error": {"message": str(e)}}, 400)

        if parts == ["models", "pricing", "delete"]:
            body = self._read_json_body()
            if isinstance(body, tuple):
                return self._resp_json(body[0], body[1])
            try:
                model = str((body or {}).get("model") or "").strip()
                CONFIG_MANAGER.delete_model_pricing_override(model)
                _apply_runtime_config(CONFIG_MANAGER.config, defer_state_save=True)
                # Historical rows priced by the removed override must follow
                # the new best-known price instead of keeping it forever.
                recalc = OBSERVABILITY.recalculate_model_costs(OBSERVABILITY.model_keys_matching(model))
                self._audit_admin_event(
                    "model_pricing_override_deleted",
                    target=model,
                    detail={"model": model, "recalculated_attempts": recalc.get("attempts_updated", 0)},
                )
                return self._resp_json({"action": "model_pricing_override_deleted", "model": model, "recalculated": recalc, "config": CONFIG_MANAGER.snapshot()})
            except ConfigValidationError as e:
                return self._resp_json({"error": {"message": str(e)}}, 400)

        if parts == ["models", "refresh"]:
            model_registry.clear_cache()
            if sse.MODEL_DISCOVERY_QUEUE is not None:
                # Mark all enabled providers as pending for immediate UI
                # feedback, then enqueue background discovery.  This returns
                # instantly instead of blocking the admin thread for 8+ seconds.
                for pname in sse._enabled_provider_names():
                    try:
                        sse._mark_provider_models_pending(pname)
                    except Exception:
                        pass
                sse.MODEL_DISCOVERY_QUEUE.enqueue_all(force=True)
            else:
                # Fallback: legacy synchronous fetch if queue not running yet.
                fetch_upstream_models()
                _save_router_state()
            self._audit_admin_event("models_refreshed", target="models")
            return self._resp_json({"action": "models_refreshed", "models": _model_capabilities_snapshot()})

        if parts == ["config", "reload"]:
            try:
                CONFIG_MANAGER.reload(load_base_config(apply_env=False))
                _apply_runtime_config(CONFIG_MANAGER.config, defer_state_save=True)
                self._audit_admin_event("config_reloaded", target="config")
                return self._resp_json({"action": "config_reloaded", "config": CONFIG_MANAGER.snapshot()})
            except ConfigValidationError as e:
                self._audit_admin_event("config_reload_failed", target="config", status="failed", error=str(e))
                return self._resp_json({"error": {"message": str(e)}}, 400)

        if parts == ["config", "health-monitor"]:
            body = self._read_json_body()
            if isinstance(body, tuple):
                return self._resp_json(body[0], body[1])
            try:
                CONFIG_MANAGER.update_health_monitor(body or {})
                _apply_runtime_config(CONFIG_MANAGER.config, defer_state_save=True)
                self._audit_admin_event("health_monitor_updated", target="health_monitor", detail=body or {})
                return self._resp_json({"action": "health_monitor_updated", "config": CONFIG_MANAGER.snapshot()})
            except ConfigValidationError as e:
                return self._resp_json({"error": {"message": str(e)}}, 400)

        if parts == ["health", "patrol", "trigger"]:
            try:
                from sse2json import _trigger_patrol_now
                result = _trigger_patrol_now()
                self._audit_admin_event("patrol_triggered", target="health/patrol")
                return self._resp_json({"action": "patrol_triggered", "patrol_state": result})
            except Exception as e:
                return self._resp_json({"error": {"message": str(e)}}, 500)

        if parts == ["config", "overlay", "validate"]:
            body = self._read_json_body()
            if isinstance(body, tuple):
                return self._resp_json(body[0], body[1])
            try:
                overlay = (body or {}).get("overlay")
                preview = CONFIG_MANAGER.preview_overlay(overlay if overlay is not None else None)
                self._audit_admin_event("config_overlay_validated", target="config/overlay", detail={"has_overlay": preview.get("has_overlay")})
                return self._resp_json({"action": "config_overlay_validated", "preview": preview})
            except ConfigValidationError as e:
                self._audit_admin_event("config_overlay_validate_failed", target="config/overlay", status="failed", error=str(e))
                return self._resp_json({"error": {"message": str(e)}}, 400)

        if parts == ["config", "overlay", "clear"]:
            body = self._read_json_body()
            if isinstance(body, tuple):
                return self._resp_json(body[0], body[1])
            confirm = str((body or {}).get("confirm") or "").strip()
            if confirm != "clear_runtime_overlay":
                self._audit_admin_event("config_overlay_clear_failed", target="config/overlay", status="failed", error="confirmation required")
                return self._resp_json({"error": {"message": "confirm must be clear_runtime_overlay"}}, 400)
            result = CONFIG_MANAGER.clear_overlay()
            _apply_runtime_config(CONFIG_MANAGER.config, defer_state_save=True)
            self._audit_admin_event("config_overlay_cleared", target="config/overlay", detail={"backup_path": result.get("backup_path") or ""})
            return self._resp_json(
                {
                    "action": "config_overlay_cleared",
                    "backup_path": result.get("backup_path") or "",
                    "config": CONFIG_MANAGER.snapshot(),
                }
            )

        if parts == ["config", "overlay", "compact"]:
            try:
                result = CONFIG_MANAGER.compact_overlay()
                _apply_runtime_config(CONFIG_MANAGER.config, defer_state_save=True)
                self._audit_admin_event("config_overlay_compacted", target="config/overlay")
                return self._resp_json(
                    {
                        "action": "config_overlay_compacted",
                        "config": CONFIG_MANAGER.snapshot(),
                    }
                )
            except ConfigValidationError as e:
                self._audit_admin_event("config_overlay_compact_failed", target="config/overlay", status="failed", error=str(e))
                return self._resp_json({"error": {"message": str(e)}}, 400)

        if parts == ["compatibility", "clear"]:
            removed = ROUTER.clear_compatibility_circuits()
            _save_router_state()
            self._audit_admin_event(
                "compatibility_circuits_cleared",
                target="all",
                detail={"removed": removed},
            )
            return self._resp_json(
                {
                    "action": "compatibility_circuits_cleared",
                    "removed": removed,
                    "router": ROUTER.snapshot(),
                }
            )

        if parts == ["models", "infer-mapping"]:
            body = self._read_json_body()
            if isinstance(body, tuple):
                return self._resp_json(body[0], body[1])
            model = str((body or {}).get("model") or "").strip()
            if not model:
                return self._resp_json({"error": {"message": "model is required"}}, 400)
            auto_apply = bool((body or {}).get("auto_apply", False))
            matches = model_registry.find_providers_for_model(CONFIG, model)
            if auto_apply and matches:
                for entry in matches:
                    provider = entry["provider"]
                    raw_model = entry["raw_model"]
                    CONFIG_MANAGER.update_provider_model_mapping(
                        provider,
                        model=model,
                        raw_model=raw_model,
                        old_model="",
                    )
                model_registry.bump_models_version()
                _apply_runtime_config(CONFIG_MANAGER.config, defer_state_save=True)
                self._audit_admin_event(
                    "model_mapping_auto_inferred",
                    target=model,
                    detail={"matches": matches, "auto_applied": True},
                )
                return self._resp_json({
                    "action": "model_mapping_inferred",
                    "model": model,
                    "matches": matches,
                    "auto_applied": True,
                    "config": CONFIG_MANAGER.snapshot(),
                })
            self._audit_admin_event(
                "model_mapping_inferred",
                target=model,
                detail={"matches": matches, "auto_applied": False},
            )
            return self._resp_json({
                "action": "model_mapping_inferred",
                "model": model,
                "matches": matches,
                "auto_applied": False,
            })

        if parts == ["providers"]:
            body = self._read_json_body()
            if isinstance(body, tuple):
                return self._resp_json(body[0], body[1])
            try:
                provider = str((body or {}).get("name") or "").strip()
                provider_cfg = {k: v for k, v in (body or {}).items() if k != "name"}
                CONFIG_MANAGER.add_provider(provider, provider_cfg)
                _apply_runtime_config(CONFIG_MANAGER.config, defer_state_save=True)
                _refresh_models_after_config_change(provider, force=True)
                self._audit_admin_event("provider_added", target=provider, detail=provider_cfg)
                return self._resp_json({"action": "provider_added", "provider": provider, "config": CONFIG_MANAGER.snapshot()})
            except ConfigValidationError as e:
                self._audit_admin_event(
                    "provider_add_failed",
                    target=str((body or {}).get("name") or ""),
                    status="failed",
                    error=str(e),
                )
                return self._resp_json({"error": {"message": str(e)}}, 400)

        if len(parts) >= 3 and parts[0] == "providers":
            provider = parts[1]
            if len(parts) == 4 and parts[2] == "models" and parts[3] == "refresh":
                if provider not in (CONFIG.get("providers") or {}):
                    return self._resp_json({"error": {"message": f"unknown provider: {provider}"}}, 404)
                # Async refresh: mark pending + enqueue to discovery queue.
                # Returns instantly with current (pending) capabilities instead
                # of blocking the admin thread for 6-12 seconds on upstream I/O.
                _refresh_models_after_config_change(provider, force=True)
                self._audit_admin_event("provider_models_refreshed", target=f"{provider}/models")
                return self._resp_json(
                    {
                        "action": "provider_models_refreshed",
                        "provider": provider,
                        "models": _model_capabilities_snapshot(),
                    }
                )

            if len(parts) == 3 and parts[2] == "keys":
                body = self._read_json_body()
                if isinstance(body, tuple):
                    return self._resp_json(body[0], body[1])
                try:
                    CONFIG_MANAGER.add_key(provider, (body or {}).get("key") or "", (body or {}).get("proxy") or "", (body or {}).get("group_id"))
                    _apply_runtime_config(CONFIG_MANAGER.config, defer_state_save=True)
                    _refresh_models_after_config_change(provider, force=True)
                    self._audit_admin_event("key_added", target=f"{provider}/keys", detail={"key": (body or {}).get("key") or "", "proxy": (body or {}).get("proxy") or ""})
                    return self._resp_json({"action": "key_added", "provider": provider, "config": CONFIG_MANAGER.snapshot()})
                except ConfigValidationError as e:
                    self._audit_admin_event("key_add_failed", target=f"{provider}/keys", status="failed", error=str(e))
                    return self._resp_json({"error": {"message": str(e)}}, 400)

            if len(parts) == 3 and parts[2] == "delete":
                body = self._read_json_body()
                if isinstance(body, tuple):
                    return self._resp_json(body[0], body[1])
                confirm = str((body or {}).get("confirm") or "").strip()
                if confirm != "delete_provider":
                    self._audit_admin_event(
                        "provider_delete_failed",
                        target=provider,
                        status="failed",
                        error="confirmation required",
                    )
                    return self._resp_json({"error": {"message": "confirm must be delete_provider"}}, 400)
                try:
                    CONFIG_MANAGER.delete_provider(provider)
                    _apply_runtime_config(CONFIG_MANAGER.config, defer_state_save=True)
                    _refresh_models_after_config_change()
                    self._audit_admin_event("provider_deleted", target=provider)
                    return self._resp_json({"action": "provider_deleted", "provider": provider, "config": CONFIG_MANAGER.snapshot()})
                except ConfigValidationError as e:
                    self._audit_admin_event("provider_delete_failed", target=provider, status="failed", error=str(e))
                    return self._resp_json({"error": {"message": str(e)}}, 400)

            if len(parts) == 3 and parts[2] in ("enable", "disable"):
                enabled = parts[2] == "enable"
                if not ROUTER.set_provider_enabled(provider, enabled):
                    return self._resp_json({"error": {"message": f"unknown provider: {provider}"}}, 404)
                model_registry.bump_models_version()
                _save_router_state()
                self._audit_admin_event("provider_enabled" if enabled else "provider_disabled", target=provider)
                return self._resp_json(
                    {
                        "action": "provider_enabled" if enabled else "provider_disabled",
                        "provider": provider,
                        "router": ROUTER.snapshot(),
                    }
                )

            if len(parts) == 4 and parts[2] == "cooldown" and parts[3] == "clear":
                if not ROUTER.clear_provider_cooldown(provider):
                    return self._resp_json({"error": {"message": f"unknown provider: {provider}"}}, 404)
                _save_router_state()
                self._audit_admin_event("provider_cooldown_cleared", target=provider)
                return self._resp_json(
                    {
                        "action": "provider_cooldown_cleared",
                        "provider": provider,
                        "router": ROUTER.snapshot(),
                    }
                )

            if len(parts) == 4 and parts[2] == "compatibility" and parts[3] == "clear":
                removed = ROUTER.clear_compatibility_circuits(provider=provider)
                _save_router_state()
                self._audit_admin_event(
                    "compatibility_circuits_cleared",
                    target=provider,
                    detail={"removed": removed},
                )
                return self._resp_json(
                    {
                        "action": "compatibility_circuits_cleared",
                        "provider": provider,
                        "removed": removed,
                        "router": ROUTER.snapshot(),
                    }
                )

            if len(parts) >= 5 and parts[2] == "keys":
                try:
                    key_index = int(parts[3])
                except Exception:
                    return self._resp_json({"error": {"message": f"invalid key index: {parts[3]}"}}, 400)

                if len(parts) == 5 and parts[4] in ("enable", "disable"):
                    enabled = parts[4] == "enable"
                    if not ROUTER.set_key_enabled(provider, key_index, enabled):
                        return self._resp_json(
                            {"error": {"message": f"unknown key: {provider}/{key_index}"}},
                            404,
                        )
                    model_registry.bump_models_version()
                    _save_router_state()
                    self._audit_admin_event(
                        "key_enabled" if enabled else "key_disabled",
                        target=f"{provider}/keys/{key_index}",
                    )
                    return self._resp_json(
                        {
                            "action": "key_enabled" if enabled else "key_disabled",
                            "provider": provider,
                            "key_index": key_index,
                            "router": ROUTER.snapshot(),
                        }
                    )

                if len(parts) == 5 and parts[4] == "delete":
                    body = self._read_json_body()
                    if isinstance(body, tuple):
                        return self._resp_json(body[0], body[1])
                    confirm = str((body or {}).get("confirm") or "").strip()
                    if confirm != "delete_key":
                        self._audit_admin_event(
                            "key_delete_failed",
                            target=f"{provider}/keys/{key_index}",
                            status="failed",
                            error="confirmation required",
                        )
                        return self._resp_json({"error": {"message": "confirm must be delete_key"}}, 400)
                    try:
                        CONFIG_MANAGER.delete_key(provider, key_index)
                        _apply_runtime_config(CONFIG_MANAGER.config, defer_state_save=True)
                        _refresh_models_after_config_change(provider, force=True)
                        self._audit_admin_event("key_deleted", target=f"{provider}/keys/{key_index}")
                        return self._resp_json(
                            {
                                "action": "key_deleted",
                                "provider": provider,
                                "key_index": key_index,
                                "config": CONFIG_MANAGER.snapshot(),
                            }
                        )
                    except ConfigValidationError as e:
                        self._audit_admin_event(
                            "key_delete_failed",
                            target=f"{provider}/keys/{key_index}",
                            status="failed",
                            error=str(e),
                        )
                        return self._resp_json({"error": {"message": str(e)}}, 400)

                if len(parts) == 6 and parts[4] == "state" and parts[5] == "clear":
                    if not ROUTER.clear_key_state(provider, key_index):
                        return self._resp_json(
                            {"error": {"message": f"unknown key: {provider}/{key_index}"}},
                            404,
                        )
                    _save_router_state()
                    self._audit_admin_event("key_state_cleared", target=f"{provider}/keys/{key_index}")
                    return self._resp_json(
                        {
                            "action": "key_state_cleared",
                            "provider": provider,
                            "key_index": key_index,
                            "router": ROUTER.snapshot(),
                        }
                    )

                if len(parts) == 5 and parts[4] == "test":
                    body = self._read_json_body()
                    if isinstance(body, tuple):
                        return self._resp_json(body[0], body[1])
                    probe_model = str((body or {}).get("model") or "").strip()
                    result = probe_provider_key(provider, key_index, model=probe_model)
                    self._audit_admin_event(
                        "key_probed",
                        target=f"{provider}/keys/{key_index}",
                        status="ok" if result.get("ok") else "failed",
                        detail={
                            "ok": bool(result.get("ok")),
                            "format": result.get("format"),
                            "model": result.get("model"),
                            "requested_model": probe_model,
                            "error_type": result.get("error_type"),
                        },
                    )
                    return self._resp_json(
                        {
                            "action": "key_probed",
                            "provider": provider,
                            "key_index": key_index,
                            "result": result,
                        }
                    )

        return self._resp_json({"error": {"message": f"unknown admin endpoint: {endpoint}"}}, 404)

    def _resp_admin_patch(self, endpoint: str):
        import sse2json as sse
        CONFIG_MANAGER = sse.CONFIG_MANAGER
        OBSERVABILITY = sse.OBSERVABILITY
        AUDIT = sse.AUDIT
        ROUTER = sse.ROUTER
        CONFIG = sse.CONFIG
        scheduler_policy = sse.scheduler_policy
        model_registry = sse.model_registry
        load_base_config = sse.load_base_config
        _refresh_models_after_config_change = sse._refresh_models_after_config_change
        _apply_runtime_config = sse._apply_runtime_config
        _clear_diagnostic_log = sse._clear_diagnostic_log
        fetch_provider_models = sse.fetch_provider_models
        probe_provider_key = sse.probe_provider_key
        fetch_upstream_models = sse.fetch_upstream_models
        _model_capabilities_snapshot = sse._model_capabilities_snapshot
        _save_router_state = sse._save_router_state
        ConfigValidationError = sse.ConfigValidationError
        _request_filter_payload = sse._request_filter_payload

        if not self._admin_authorized():
            return self._resp_json({"error": {"message": "admin auth required"}}, 403)

        from urllib.parse import unquote
        parts = [unquote(p) for p in str(endpoint or "").strip("/").split("/") if p]
        body = self._read_json_body()
        if isinstance(body, tuple):
            return self._resp_json(body[0], body[1])

        CLIENT_KEYS = sse.CLIENT_KEYS
        from client_key_store import ClientKeyError

        try:
            if len(parts) == 2 and parts[0] == "client-keys":
                try:
                    key_id = int(parts[1])
                except (TypeError, ValueError):
                    return self._resp_json({"error": {"message": f"invalid key id: {parts[1]}"}}, 400)
                try:
                    record = CLIENT_KEYS.update_key(key_id, body or {})
                except ClientKeyError as e:
                    return self._resp_json({"error": {"message": str(e)}}, e.status)
                self._audit_admin_event(
                    "client_key_updated",
                    target=str(key_id),
                    detail={k: v for k, v in (body or {}).items() if k != "full_key"},
                )
                return self._resp_json({"action": "client_key_updated", "key": record})

            if parts == ["routing"]:
                CONFIG_MANAGER.update_routing(body or {})
                _apply_runtime_config(CONFIG_MANAGER.config, defer_state_save=True)
                self._audit_admin_event("routing_updated", target="routing", detail=body or {})
                return self._resp_json({"action": "routing_updated", "config": CONFIG_MANAGER.snapshot()})

            if parts == ["retry"]:
                CONFIG_MANAGER.update_retry(body or {})
                _apply_runtime_config(CONFIG_MANAGER.config, defer_state_save=True)
                self._audit_admin_event("retry_updated", target="retry", detail=body or {})
                return self._resp_json({"action": "retry_updated", "config": CONFIG_MANAGER.snapshot()})

            if parts == ["retry", "failure-policies"]:
                CONFIG_MANAGER.update_failure_policy(body or {})
                _apply_runtime_config(CONFIG_MANAGER.config, defer_state_save=True)
                error_type = str((body or {}).get("error_type") or "").strip()
                self._audit_admin_event("failure_policy_updated", target=error_type, detail=body or {})
                return self._resp_json({"action": "failure_policy_updated", "error_type": error_type, "config": CONFIG_MANAGER.snapshot()})

            if parts == ["models", "routes"]:
                CONFIG_MANAGER.update_model_route(body or {})
                _apply_runtime_config(CONFIG_MANAGER.config, defer_state_save=True)
                model = str((body or {}).get("model") or "").strip()
                self._audit_admin_event("model_route_updated", target=model, detail=body or {})
                return self._resp_json({"action": "model_route_updated", "model": model, "config": CONFIG_MANAGER.snapshot()})

            if parts == ["models", "pricing"]:
                CONFIG_MANAGER.update_model_pricing_override(body or {})
                _apply_runtime_config(CONFIG_MANAGER.config, defer_state_save=True)
                model = str((body or {}).get("model") or "").strip()
                # Reprice history for every provider model this override now
                # covers (previously pending/unpriced rows included).
                recalc = OBSERVABILITY.recalculate_model_costs(OBSERVABILITY.model_keys_matching(model))
                self._audit_admin_event(
                    "model_pricing_override_updated",
                    target=model,
                    detail={**(body or {}), "recalculated_attempts": recalc.get("attempts_updated", 0)},
                )
                return self._resp_json({"action": "model_pricing_override_updated", "model": model, "recalculated": recalc, "config": CONFIG_MANAGER.snapshot()})

            if len(parts) == 5 and parts[0] == "providers" and parts[2] == "models" and parts[4] == "variants":
                provider = parts[1]
                model = parts[3]
                variants = (body or {}).get("variants")
                CONFIG_MANAGER.update_provider_model_variants(
                    provider,
                    model=model,
                    variants=variants,
                )
                model_registry.bump_models_version()
                _apply_runtime_config(CONFIG_MANAGER.config, defer_state_save=True)
                self._audit_admin_event(
                    "provider_model_variants_updated",
                    target=f"{provider}/models/{model}",
                    detail={"model": model, "variant_count": len(variants or [])},
                )
                return self._resp_json(
                    {
                        "action": "provider_model_variants_updated",
                        "provider": provider,
                        "model": model,
                        "variants": variants or [],
                        "config": CONFIG_MANAGER.snapshot(),
                    }
                )

            if len(parts) == 4 and parts[0] == "providers" and parts[2] == "models" and parts[3] == "disabled":
                provider = parts[1]
                models = (body or {}).get("models") or {}
                CONFIG_MANAGER.update_provider_models_disabled(provider, models)
                model_registry.bump_models_version()
                _apply_runtime_config(CONFIG_MANAGER.config, defer_state_save=True)
                self._audit_admin_event("provider_models_disabled_updated", target=f"{provider}/models", detail={"models": models})
                return self._resp_json({"action": "provider_models_disabled_updated", "provider": provider, "config": CONFIG_MANAGER.snapshot()})

            if len(parts) == 5 and parts[0] == "providers" and parts[2] == "models" and parts[4] == "disabled":
                provider = parts[1]
                model = parts[3]
                disabled = bool((body or {}).get("disabled"))
                CONFIG_MANAGER.update_provider_model_disabled(provider, model, disabled)
                model_registry.bump_models_version()
                _apply_runtime_config(CONFIG_MANAGER.config, defer_state_save=True)
                self._audit_admin_event(
                    "provider_model_disabled_updated",
                    target=f"{provider}/models/{model}",
                    detail={"model": model, "disabled": disabled},
                )
                return self._resp_json(
                    {
                        "action": "provider_model_disabled_updated",
                        "provider": provider,
                        "model": model,
                        "disabled": disabled,
                        "config": CONFIG_MANAGER.snapshot(),
                    }
                )

            if len(parts) == 3 and parts[0] == "providers" and parts[2] == "key-groups":
                provider = parts[1]
                CONFIG_MANAGER.update_key_groups(
                    provider,
                    body.get("key_groups"),
                    body.get("group_mode"),
                    body.get("revision"),
                    hide_all_defaults=body.get("hide_all_defaults"),
                )
                model_registry.bump_models_version()
                _apply_runtime_config(CONFIG_MANAGER.config, defer_state_save=True)
                self._audit_admin_event("key_groups_updated", target=provider)
                return self._resp_json({"action": "key_groups_updated", "config": CONFIG_MANAGER.snapshot()})

            if len(parts) == 3 and parts[0] == "providers" and parts[2] == "static-models":
                provider = parts[1]
                CONFIG_MANAGER.update_provider_static_models_scoped(
                    provider,
                    provider_static_models=body.get("provider_static_models"),
                    group_static_models=body.get("group_static_models"),
                    revision=body.get("revision"),
                )
                model_registry.bump_models_version()
                _apply_runtime_config(CONFIG_MANAGER.config, defer_state_save=True)
                self._audit_admin_event("provider_static_models_updated", target=provider)
                return self._resp_json(
                    {
                        "action": "provider_static_models_updated",
                        "provider": provider,
                        "config": CONFIG_MANAGER.snapshot(),
                    }
                )

            if len(parts) == 4 and parts[0] == "providers" and parts[2] == "models" and parts[3] == "map":
                provider = parts[1]
                model = str((body or {}).get("model") or "").strip()
                raw_model = str((body or {}).get("raw_model") or "").strip()
                old_model = str((body or {}).get("old_model") or "").strip()
                CONFIG_MANAGER.update_provider_model_mapping(
                    provider,
                    model=model,
                    raw_model=raw_model,
                    old_model=old_model,
                    group_aliases=body.get("group_aliases"),
                    group_disabled=body.get("group_disabled"),
                    hide_default=body.get("hide_default"),
                    revision=body.get("revision"),
                    aliases_only=body.get("aliases_only") is True,
                )
                model_registry.bump_models_version()
                _apply_runtime_config(CONFIG_MANAGER.config, defer_state_save=True)
                mapping_warning = str(getattr(CONFIG_MANAGER, "last_model_mapping_warning", "") or "")
                self._audit_admin_event(
                    "provider_model_mapping_updated",
                    target=f"{provider}/models/{model or old_model}",
                    detail={
                        "model": model,
                        "raw_model": raw_model,
                        "old_model": old_model,
                        **({"warning": mapping_warning} if mapping_warning else {}),
                    },
                )
                return self._resp_json(
                    {
                        "action": "provider_model_mapping_updated",
                        "provider": provider,
                        "model": model,
                        "raw_model": raw_model,
                        "old_model": old_model,
                        **({"warning": mapping_warning} if mapping_warning else {}),
                        "config": CONFIG_MANAGER.snapshot(),
                    }
                )

            if parts == ["proxy"]:
                CONFIG_MANAGER.update_global_proxy(body or {})
                _apply_runtime_config(CONFIG_MANAGER.config, defer_state_save=True)
                self._audit_admin_event("global_proxy_updated", target="proxy", detail=body or {})
                return self._resp_json({"action": "global_proxy_updated", "config": CONFIG_MANAGER.snapshot()})

            if parts == ["server", "admin-key"]:
                # Authenticated with the CURRENT key; the new one takes effect
                # on the next request. The key value itself is never echoed in
                # the response, the audit trail, or the config snapshot
                # (_server_view masks it as "***").
                try:
                    CONFIG_MANAGER.update_admin_key((body or {}).get("admin_key"))
                except ConfigValidationError as e:
                    return self._resp_json({"error": {"message": str(e)}}, 400)
                _apply_runtime_config(CONFIG_MANAGER.config, defer_state_save=True)
                self._audit_admin_event("admin_key_updated", target="server/admin_key", detail={})
                return self._resp_json({"action": "admin_key_updated", "config": CONFIG_MANAGER.snapshot()})

            # --- Hot-reload endpoints (lightweight, no full config rebuild) ---
            if len(parts) == 3 and parts[0] == "providers" and parts[2] == "priority":
                provider = parts[1]
                if provider not in (CONFIG.get("providers") or {}):
                    return self._resp_json({"error": {"message": f"unknown provider: {provider}"}}, 404)
                payload = body or {}
                if "top_priority" in payload:
                    enabled = bool(payload.get("top_priority"))
                    info = ROUTER.set_provider_top_priority(provider, enabled)
                    self._audit_admin_event(
                        "provider_top_priority_updated",
                        target=f"{provider}/priority",
                        detail={"top_priority": enabled, "priority": info["priority"], "rank": info["top_priority_rank"]},
                    )
                    return self._resp_json({
                        "action": "provider_top_priority_updated",
                        "provider": provider,
                        "top_priority": info["top_priority"],
                        "top_priority_rank": info["top_priority_rank"],
                        "priority": info["priority"],
                        "configured_priority": info["configured_priority"],
                        "hot_reload": True,
                        "router": ROUTER.snapshot(),
                    })
                if payload.get("reset") or ("priority" in payload and payload.get("priority") is None):
                    ROUTER.clear_runtime_overrides(provider)
                    snap = ROUTER.snapshot()
                    p_snap = (snap.get("providers") or {}).get(provider) or {}
                    restored = int(p_snap.get("priority", 0) or 0)
                    self._audit_admin_event("provider_priority_hot_reset", target=f"{provider}/priority", detail={"priority": restored})
                    return self._resp_json({
                        "action": "provider_priority_reset",
                        "provider": provider,
                        "priority": restored,
                        "hot_reload": True,
                        "router": snap,
                    })
                priority = int(payload.get("priority", 0))
                ROUTER.update_provider_priority(provider, priority)
                self._audit_admin_event("provider_priority_hot_updated", target=f"{provider}/priority", detail={"priority": priority})
                return self._resp_json({
                    "action": "provider_priority_updated",
                    "provider": provider,
                    "priority": priority,
                    "hot_reload": True,
                    "router": ROUTER.snapshot(),
                })

            if len(parts) == 3 and parts[0] == "providers" and parts[2] == "weight":
                provider = parts[1]
                if provider not in (CONFIG.get("providers") or {}):
                    return self._resp_json({"error": {"message": f"unknown provider: {provider}"}}, 404)
                weight = max(1, int((body or {}).get("weight", 1)))
                ROUTER.update_provider_weight(provider, weight)
                self._audit_admin_event("provider_weight_hot_updated", target=f"{provider}/weight", detail={"weight": weight})
                return self._resp_json({"action": "provider_weight_updated", "provider": provider, "weight": weight, "hot_reload": True})

            if len(parts) == 2 and parts[0] == "providers":
                provider = parts[1]
                before_discovery = sse._provider_model_refresh_signature(CONFIG, provider)
                CONFIG_MANAGER.update_provider(provider, body or {})
                _apply_runtime_config(CONFIG_MANAGER.config, defer_state_save=True)
                after_discovery = sse._provider_model_refresh_signature(sse.CONFIG, provider)
                _refresh_models_after_config_change(
                    provider,
                    force=before_discovery != after_discovery,
                )
                self._audit_admin_event("provider_updated", target=provider, detail=body or {})
                return self._resp_json({"action": "provider_updated", "provider": provider, "config": CONFIG_MANAGER.snapshot()})

            if len(parts) == 4 and parts[0] == "providers" and parts[2] == "keys":
                provider = parts[1]
                try:
                    key_index = int(parts[3])
                except Exception:
                    return self._resp_json({"error": {"message": f"invalid key index: {parts[3]}"}}, 400)
                before_discovery = sse._provider_model_refresh_signature(CONFIG, provider)
                CONFIG_MANAGER.update_key(provider, key_index, body or {})
                _apply_runtime_config(CONFIG_MANAGER.config, defer_state_save=True)
                after_discovery = sse._provider_model_refresh_signature(sse.CONFIG, provider)
                _refresh_models_after_config_change(
                    provider,
                    force=before_discovery != after_discovery,
                )
                self._audit_admin_event("key_updated", target=f"{provider}/keys/{key_index}", detail=body or {})
                return self._resp_json(
                    {
                        "action": "key_updated",
                        "provider": provider,
                        "key_index": key_index,
                        "config": CONFIG_MANAGER.snapshot(),
                    }
                )

            if len(parts) == 4 and parts[0] == "providers" and parts[2] == "formats":
                provider = parts[1]
                fmt = parts[3]
                CONFIG_MANAGER.update_format(provider, fmt, body or {})
                _apply_runtime_config(CONFIG_MANAGER.config, defer_state_save=True)
                _refresh_models_after_config_change(provider, force=False)
                self._audit_admin_event("format_updated", target=f"{provider}/formats/{fmt}", detail=body or {})
                return self._resp_json(
                    {
                        "action": "format_updated",
                        "provider": provider,
                        "format": fmt,
                        "config": CONFIG_MANAGER.snapshot(),
                    }
                )
        except ConfigValidationError as e:
            self._audit_admin_event(
                "admin_patch_failed",
                target="/".join(parts),
                status="failed",
                detail=body or {},
                error=str(e),
            )
            return self._resp_json({"error": {"message": str(e)}}, 400)
        except Exception as e:
            import traceback
            traceback.print_exc()
            self._audit_admin_event(
                "admin_patch_error",
                target="/".join(parts),
                status="failed",
                detail=body or {},
                error=str(e),
            )
            return self._resp_json({"error": {"message": f"Internal Server Error: {str(e)}"}}, 500)

        return self._resp_json({"error": {"message": f"unknown admin endpoint: {endpoint}"}}, 404)

